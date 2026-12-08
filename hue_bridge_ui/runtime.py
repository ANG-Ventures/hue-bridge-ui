"""Runtime: wires config → clients → cache → poll/SSE threads → web app, and serves it
on exactly one listener: loopback TCP `127.0.0.1:8791` or a unix socket (tests).

    python -m hue_bridge_ui serve [--offline DIR]
    python -m hue_bridge_ui pin add|rm|ls [BRIDGE/GROUP]   (Hue Bridge UI preference, never a bridge write)
    python -m hue_bridge_ui setup [IP[:PORT]]              (first run: pair by link button, write keys + env; `hue_bridge_ui.setup`)

`--offline DIR` serves the tokenised fixture dumps under DIR (one sub-directory
per bridge holding `v1_full.json`) with no network, no SSE and no poll.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import threading
import time
from collections import deque
from collections.abc import Mapping, Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from hue_bridge_ui.bridge import scenestates
from hue_bridge_ui.bridge.cache import V1_CLASSES, BridgeMeta, ResourceCache
from hue_bridge_ui.bridge.client import DEFAULT_CA, ReadOnlyBridgeClient, RedactingFilter, keyfile_from_env
from hue_bridge_ui.bridge.poll import ApiVersionError, Poller, check_apiversion
from hue_bridge_ui.core.bridges import BridgeSpec, pin_for
from hue_bridge_ui.bridge.sse import STALL_AFTER_S, SSEConsumer, SSEState
from hue_bridge_ui.config import ConfigError, Settings, load
from hue_bridge_ui.prefs import PinStore
from hue_bridge_ui.web.events import Broadcaster, light_frame
from hue_bridge_ui.appname import devicetype, is_ours
from hue_bridge_ui.config import owner

__all__ = ["Runtime", "bind_listener", "build_app", "main", "serve"]

log = logging.getLogger("hue_bridge_ui")
OUR_WHITELIST_NAME = devicetype("web")  # what setup registers; read back through `is_ours` (appname)


def sched_keyfiles_from_env(bridge_id: str, env: Mapping[str, str]) -> tuple[Path, ...]:
    """`HUE_BRIDGE_UI_SCHED_KEYFILES_<BRIDGEID>`: the bridge's `hue_bridge_ui#sched` key files, comma-separated, CURRENT
    generation first. Unset = no sched key: clock triggers compile to SCHEDULE_KEY_MISSING."""
    v = env.get(f"HUE_BRIDGE_UI_SCHED_KEYFILES_{bridge_id.upper()}", "")
    return tuple(Path(x.strip()) for x in v.split(",") if x.strip())


class ServiceObligations:
    """`hue_bridge_ui.control.effects.HostObligations` over the host service (runtime may import it; control may not)."""

    def __init__(self, engines: Mapping[str, Any]) -> None:
        from hue_bridge_ui.stream.service import Obligations
        self._seam = Obligations(engines)

    def pending(self, eng: Any) -> list[dict[str, Any]]:
        from hue_bridge_ui.stream.service import restore_obligations
        return restore_obligations(eng)

    def events(self, eng: Any) -> list[Mapping[str, Any]]:
        from hue_bridge_ui.stream.service import obligation_events
        return obligation_events(eng)

    def restore(self, oid: str, principal: str) -> dict[str, Any]:
        return self._seam.restore(oid, principal)

    def ack(self, oid: str, principal: str, why: str) -> None:
        self._seam.ack(oid, principal, why)


class Runtime:
    """Owns the cache and the per-bridge readers; implements `web.app.StateView`."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.cache = ResourceCache(settings.db_path)
        self.prefs = PinStore(settings.db_path)
        self.started_at = time.time()
        self.alerts: deque[dict[str, Any]] = deque(maxlen=50)
        self.pollers: dict[str, Poller] = {}
        self.sse: dict[str, SSEConsumer] = {}
        self.clients: dict[str, ReadOnlyBridgeClient] = {}
        self._our_tokens: dict[str, frozenset[str]] = {}
        self._lock = threading.Lock()
        self.events = Broadcaster()
        self.writers: dict[str, Any] = {}  # bridge id -> BridgeWriter (only HUE_BRIDGE_UI_WRITABLE_BRIDGES)
        self.effects: dict[str, Any] = {}  # bridge id -> (V2Writer, StreamEngine) (effects bridges)
        self.effects_unavailable: dict[str, str] = {}  # bridge id -> why effects were skipped at open
        self._effects_control: Any = None
        self._sequence_service: Any = None
        self.refused: dict[str, str] = {}  # bridge id -> why it serves nothing (`apiversion`)
        self.writers_deferred: set[str] = set()  # writable bridges unreachable at start: no writer yet
        self._closed = False
        self._sched_stop = threading.Event()
        self._sched_thread: threading.Thread | None = None
        self._import_thread: threading.Thread | None = None
        self.pairing: Any = None  # add-on mode: the page's pairing job (`pairing_job`)
        self.restart_requested = False  # a bridge was paired: `main` re-execs into the live house
        self._server: Any = None

    # ------------------------------------------------------------------ lifecycle
    def __enter__(self) -> Runtime:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self, *, stop_effects: bool = True) -> None:
        """Stop the readers and close every handle this runtime opened: the writers' journals and
        receipt dbs, the bridge clients, the pin store and the cache (each a SQLite connection).
        Idempotent. `stop_effects=False`: acknowledgement-only commands close resources without
        stopping or restoring any op (their engines never reconciled; no bridge write)."""
        if self._closed:
            return
        self._closed = True
        for p in self.pollers.values():
            p.stop()
        for s in self.sse.values():
            s.stop()
        self.events.close()
        self._sched_stop.set()
        if self._sched_thread is not None:
            self._sched_thread.join(timeout=5)
        if self._import_thread is not None:
            self._import_thread.join(timeout=5)
        if stop_effects:
            self.stop_effects("system:sigterm")
        for v2, eng in self.effects.values():
            eng.stop_retry_supervisor()
            v2.close()
        if self._effects_control is not None:
            self._effects_control.close()
        for w in self.writers.values():
            w.close()
        for c in self.clients.values():
            c.close()
        self.prefs.close()
        self.cache.close()

    def request_restart(self) -> None:
        """After a pairing: stop serving, then `main` re-execs the same command (the live house with the new bridge)."""
        self.restart_requested = True
        if self._server is not None:
            self._server.should_exit = True

    def pairing_job(self) -> Any:
        """The Pair page's job, add-on mode only (HUE_BRIDGE_UI_INGRESS=1 with HUE_BRIDGE_UI_HOME): None elsewhere."""
        from hue_bridge_ui.config import addon
        if self.pairing is None and addon(self.settings.env):
            from hue_bridge_ui.pairing import PairingJob
            self.pairing = PairingJob(Path(self.settings.env["HUE_BRIDGE_UI_HOME"]),
                                      ca=self.settings.ca_path or DEFAULT_CA, restart=self.request_restart,
                                      boot=self.started_at)
        return self.pairing

    # ------------------------------------------------------------------ alerts
    def alert(self, kind: str, bridge_id: str, detail: str) -> None:
        rec = {"at": time.time(), "kind": kind, "bridge_id": bridge_id, "detail": detail}
        with self._lock:
            self.alerts.append(rec)
        log.error("ALERT %s", json.dumps(rec))

    # ------------------------------------------------------------------ startup
    def start_offline(self, root: Path) -> None:
        for d in sorted(p for p in root.iterdir() if (p / "v1_full.json").is_file()):
            dump = json.loads((d / "v1_full.json").read_text(encoding="utf-8"))
            cfg = dump["config"]
            bid = str(cfg["bridgeid"]).upper()
            check_apiversion(bid, cfg.get("apiversion"), self.settings.api_pin)
            self.cache.rebuild(bid, dump, classes=V1_CLASSES)
            m = self.cache.meta[bid]
            m.ip, m.reachable = d.name, True
            m.last_poll_at = m.last_poll_ok_at = time.time()
            m.capabilities = None  # live-only
            self.cache.save_meta(bid)
            ls_file = d / "v1_scene_lightstates.json"  # tokenised `{scene id: lightstates}`, when the dump has one
            if ls_file.is_file():
                scenestates.seed(self.cache, bid, json.loads(ls_file.read_text(encoding="utf-8")))
            v2_file = d / "v2_all.json"  # tokenised CLIP v2 dump: scene actions + palettes, when the dump has one
            if v2_file.is_file():
                v2 = json.loads(v2_file.read_text(encoding="utf-8"))
                v2 = v2.get("data", []) if isinstance(v2, dict) else v2
                scenestates.seed_actions(self.cache, bid, v2)  # no bridge to read light-states from: the v2 actions
                scenestates.seed_palettes(self.cache, bid, v2)
            self._our_tokens[bid] = frozenset(
                tok for tok, e in (cfg.get("whitelist") or {}).items()
                if isinstance(e, Mapping) and is_ours(str(e.get("name") or ""), "web", self.settings.live_env()))

    def ca_for(self, spec: BridgeSpec) -> Path:
        """The CA pinned for THIS bridge entry, chosen by its kind: a `#engine` entry
        uses `HUE_BRIDGE_UI_CA_<BRIDGEID>` (required) and never the Hue roots; a Hue entry the configured CA."""
        if spec.kind == "engine":
            v = self.settings.env.get(f"HUE_BRIDGE_UI_CA_{spec.bridge_id}")
            if not v:
                raise ConfigError(f"HUE_BRIDGE_UI_BRIDGES {spec.bridge_id}#engine needs HUE_BRIDGE_UI_CA_{spec.bridge_id}")
            return Path(v)
        return self.settings.ca_path or DEFAULT_CA

    def start_live(self, *, threads: bool = True) -> None:
        self.cache.load_persisted()
        salt = self.settings.salt()
        writable = self._writable_ids()
        for spec in self.settings.bridges:
            host, _, port = spec.ip.partition(":")
            # connect=False: the first read is `retry_startup`'s, so a bridge that cannot be reached (it got a new
            # address) is shown unreachable and retried by its poller, and the other bridges start
            client = ReadOnlyBridgeClient(host, spec.bridge_id,
                                          keyfile_from_env(spec.bridge_id, self.settings.env),
                                          ca_path=self.ca_for(spec), port=int(port or 443), salt=salt,
                                          alert=self.alert, connect=False)
            pin, exact = pin_for(spec.kind, self.settings.api_pin)
            poller = Poller(client, self.cache, pin=pin, interval=self.settings.poll_s, alert=self.alert,
                            exact=exact)
            try:
                poller.pending = not poller.retry_startup()
            except ApiVersionError as e:
                # per bridge: this one serves nothing, the others start
                self._refuse(spec.bridge_id, e)
                client.close()
                continue
            if poller.pending and spec.bridge_id in writable:
                # decided here, before any poll thread runs: `open_writers` skips it, `_bridge_up` restarts
                self.writers_deferred.add(spec.bridge_id)
            self.clients[spec.bridge_id] = client
            self._our_tokens[spec.bridge_id] = frozenset({client.our_token})
            self.pollers[spec.bridge_id] = poller
            if self.settings.sse and not poller.pending:
                self.sse[spec.bridge_id] = SSEConsumer(client, self.on_event, self._on_resync,
                                                       alert=self.alert)
        if threads:
            for s in list(self.sse.values()):
                s.start()
        # only now: a recovery (`_bridge_up`) never runs while the initial event streams are being created or started
        for p in self.pollers.values():
            p.on_up, p.on_refused = self._bridge_up, self._refuse
        if threads:
            for p in self.pollers.values():
                p.start()

    def _writable_ids(self) -> frozenset[str]:
        """`HUE_BRIDGE_UI_WRITABLE_BRIDGES` resolved; a malformed value is `open_writers`' refusal, so empty here."""
        from hue_bridge_ui.writer.allowlist import writable_ids
        try:
            return writable_ids(self.settings.env, [s.bridge_id for s in self.settings.bridges])
        except ValueError:
            return frozenset()

    def _refuse(self, bridge_id: str, e: ApiVersionError) -> None:
        """An incompatible API version, at start or on a pending bridge's late retry: it serves nothing."""
        self.refused[bridge_id] = "apiversion"
        self.cache.forget(bridge_id)
        m = self.cache.meta.setdefault(bridge_id, BridgeMeta(bridge_id))
        m.reachable, m.last_error = False, "refused(apiversion)"
        self.cache.save_meta(bridge_id)
        self.alert("refused_apiversion", bridge_id, str(e))

    def _bridge_up(self, bridge_id: str) -> None:
        """A bridge unreachable at start answered (its poller's `retry_startup`). A writable bridge with no writer
        (`open_writers` skipped it): restart into the live house, as a pairing does, so its writer opens with crash
        recovery like the others. A read-only bridge only gets its event stream."""
        if self._closed:
            return
        if bridge_id in self._writable_ids() and bridge_id not in self.writers:
            log.warning("%s answers now; restarting to open its writer", bridge_id)
            self.request_restart()
        elif self.settings.sse and bridge_id not in self.sse:
            s = self.sse[bridge_id] = SSEConsumer(self.clients[bridge_id], self.on_event, self._on_resync,
                                                  alert=self.alert)
            s.start()

    def on_event(self, bridge_id: str, event: Mapping[str, Any]) -> int:
        """Fold one CLIP v2 event into the cache, then fan the touched lights out to browsers
        (`/api/events`) as the cache now has them: the UI re-lights from this, not from a click."""
        n = self.cache.apply_event(bridge_id, event)
        if n:
            frames = []
            for item in event.get("data") or []:
                id_v1 = str(item.get("id_v1") or "") if isinstance(item, Mapping) else ""
                if item.get("type") == "light" and id_v1.startswith("/lights/"):
                    lid = id_v1.rsplit("/", 1)[1]
                    body = self.cache.get(bridge_id, "lights", lid)
                    if body is not None:
                        frames.append(light_frame(bridge_id, lid, body))
            self.events.publish(frames)
        return n

    def open_writers(self, *, reconcile_effects: bool = True) -> None:
        """One `BridgeWriter` per writable bridge (`HUE_BRIDGE_UI_WRITABLE_BRIDGES`; unset = every configured
        bridge, `none` = no writer, no write route; a listed id not in `HUE_BRIDGE_UI_BRIDGES` refuses startup). Each has
        its own journal + receipts db under `HUE_BRIDGE_UI_JOURNAL_DIR`."""
        from hue_bridge_ui.stream.service import stream_endpoints
        from hue_bridge_ui.writer.allowlist import Allowlist
        from hue_bridge_ui.writer.writer import BridgeWriter, import_bridges

        try:
            import_bridges(self.settings.env)  # a malformed import fence refuses startup, never runs open
            stream_endpoints(self.settings.env)  # a malformed streaming endpoint refuses startup too
            configured = [s.bridge_id for s in self.settings.bridges]
            Allowlist.check_known(self.settings.env, configured)  # an unknown or malformed id refuses startup
            allow = Allowlist.from_env(self.settings.env, configured)
        except ValueError as e:
            raise ConfigError(str(e)) from None
        if not allow.writable:
            return
        jroot = self.settings.journal_dir
        for spec in self.settings.bridges:
            if spec.bridge_id not in allow.writable or spec.bridge_id in self.refused:
                continue
            if spec.bridge_id in self.writers_deferred:  # unreachable at start: no crash recovery against it now
                log.warning("writes on %s wait until it answers", spec.bridge_id)  # (`_bridge_up` restarts)
                continue
            ca = self.ca_for(spec)
            host, _, port = spec.ip.partition(":")
            self.writers[spec.bridge_id] = BridgeWriter.open(
                host, spec.bridge_id, keyfile_from_env(spec.bridge_id, self.settings.env),
                journal=jroot / spec.bridge_id / "journal.jsonl", db=jroot / spec.bridge_id / "receipts.db",
                allowlist=allow, ca_path=ca, port=int(port or 443), salt=self.settings.salt(), alert=self.alert,
                sched_keys=sched_keyfiles_from_env(spec.bridge_id, self.settings.env))
            log.warning("writes ENABLED on %s (HUE_BRIDGE_UI_WRITABLE_BRIDGES)", spec.bridge_id)
            if spec.kind == "engine":  # the built-in engine serves no /auth/v1 or entertainment stream: v1 writer only
                continue
            from hue_bridge_ui.bridge.client import BridgeError
            from hue_bridge_ui.stream.service import disabled_bridge_debt, open_engine
            try:
                fx = open_engine(self.writers[spec.bridge_id], jroot / spec.bridge_id,
                                 jroot / spec.bridge_id / "receipts.db", self.settings.env, alert=self.alert,
                                 reconcile_at_open=reconcile_effects)
            except BridgeError as e:
                # effects on by DEFAULT must not take the v1 controls down for every bridge. Skip them
                # here only when this bridge's host journal holds no effect debt (nothing to recover, so no
                # interlock to keep); a listed bridge or one with an open op / failed restore still refuses startup.
                one = SimpleNamespace(bridges=[spec], journal_dir=jroot)
                if "HUE_BRIDGE_UI_EFFECTS_BRIDGES" in self.settings.env or disabled_bridge_debt(one, set()):
                    raise
                self.effects_unavailable[spec.bridge_id] = str(e)
                self.alert("effects_unavailable", spec.bridge_id, str(e))
                log.warning("effects on %s unavailable (%s); writes stay on, effects off", spec.bridge_id, e)
                continue
            if fx is not None:
                self.effects[spec.bridge_id] = fx
                if reconcile_effects:
                    fx[1].start_retry_supervisor()
                log.warning("host-streamed effects ENABLED on %s", spec.bridge_id)

    def stop_effects(self, principal: str) -> None:
        """Every running host op: stop frames, stop PUT, restore (SIGTERM, shutdown)."""
        for bid, (_, eng) in self.effects.items():
            try:
                eng.stop_all(principal)
            except Exception as e:  # noqa: BLE001  one bridge's failure must not keep the others running
                log.error("effects stop on %s failed: %s", bid, type(e).__name__)

    def check_schedules(self) -> int:
        """ on every writer that holds a `hue_bridge_ui#sched` key: `schedule_key_stale`,
        `schedule_key_missing`, `missed_fire`, each alerted by the backend. A check that
        cannot run is itself an alert (`schedule_check_failed`), never silence. Returns the alert count."""
        from hue_bridge_ui.backend.hue_v1_rules import HueV1RulesBackend

        live = {b: w for b, w in self.writers.items() if getattr(w, "sched_token", "")}
        if not live:
            return 0
        be = HueV1RulesBackend(live, alert=self.alert)
        n = 0
        for b in live:
            try:
                n += len(be.check_schedules(b))
            except Exception as e:  # observation path: fail loud, keep checking the other bridges
                self.alert("schedule_check_failed", b, type(e).__name__)
        return n

    def start_schedule_checks(self) -> None:
        """One daemon thread running `check_schedules()` every poll interval; stopped by `close()`."""
        if self._sched_thread is not None or not (self.effects or any(
                getattr(w, "sched_token", "") for w in self.writers.values())):
            return

        def run() -> None:
            while not self._sched_stop.wait(self.settings.poll_s):
                self.check_schedules()
                self.reconcile_sequences()
        self._sched_thread = threading.Thread(target=run, name="schedule-checks", daemon=True)
        self._sched_thread.start()

    def check_imports(self) -> int:
        """ on every writer holding an adoption: `adopted_drift`, `switch_unbound`, each
        alerted by `importer.flow.check_imports`. A check that cannot run alerts `import_check_failed`. Returns the
        alert count. Reads only: never adopts, releases or retires."""
        from hue_bridge_ui.backend.hue_v1_rules import HueV1RulesBackend
        from hue_bridge_ui.importer.flow import check_imports

        live = {b: w for b, w in self.writers.items() if hasattr(w, "store") and w.store.adopted_rows()}
        if not live:
            return 0
        be = HueV1RulesBackend(live, alert=self.alert)
        n = 0
        for b in live:
            try:
                n += len(check_imports(be, b, self.alert))
            except Exception as e:  # observation path: fail loud, keep checking the other bridges
                self.alert("import_check_failed", b, type(e).__name__)
        return n

    def start_import_checks(self) -> None:
        """One daemon thread running `check_imports()` every poll interval (a no-op tick while nothing is adopted);
        stopped by `close()`. Started only when a writer exists."""
        if self._import_thread is not None or not self.writers:
            return

        def run() -> None:
            while not self._sched_stop.wait(self.settings.poll_s):
                self.check_imports()
        self._import_thread = threading.Thread(target=run, name="import-checks", daemon=True)
        self._import_thread.start()

    def reconcile_sequences(self) -> None:
        """One reconcile pass per bridge: a helper-read outage on one bridge alerts for that bridge and never
        stops the others' deferred restores."""
        if self._sequence_service is None:
            return
        for b in list(self._sequence_service.engines):
            try:
                self._sequence_service.reconcile(bridges=[b])
            except Exception as e:
                self.alert("sequence_reconcile_failed", b, type(e).__name__)

    def control(self) -> Any:
        if not self.writers:
            return None
        from hue_bridge_ui.control import DirectControl
        return DirectControl(self.writers, principal=owner())

    def effects_engine(self) -> Any:
        """Effects UI adapter; absent only when no writable effects bridge is configured."""
        if not self.effects:
            return None
        if self._effects_control is None:
            from hue_bridge_ui.backend.hue_v1_rules import HueV1RulesBackend
            from hue_bridge_ui.control.effects import EffectsControl
            from hue_bridge_ui.control.sequence import SequenceService
            engines = {bid: eng for bid, (_, eng) in self.effects.items()}
            self._sequence_service = SequenceService(HueV1RulesBackend(self.writers, alert=self.alert), engines)
            self.reconcile_sequences()
            self._effects_control = EffectsControl(engines, self.settings.journal_dir / "effects-ui.db",
                                                   ServiceObligations(engines), sequences=self._sequence_service)
        return self._effects_control

    def obligations(self) -> Any:
        """the in-server restore / ack seam for closed effects' open restore obligations (None when no
        bridge streams effects)."""
        if not self.effects:
            return None
        from hue_bridge_ui.stream.service import Obligations
        return Obligations({bid: eng for bid, (_, eng) in self.effects.items()})

    def cleanup(self) -> Any:
        """the foreign-delete door over the writable bridges (dry runs always; deletes only
        where `HUE_BRIDGE_UI_FOREIGN_DELETE_BRIDGES` also names the bridge, re-read per execute). Stored lists live
        under `HUE_BRIDGE_UI_JOURNAL_DIR/cleanup`."""
        if not self.writers:
            return None
        from hue_bridge_ui.cleanup import Door, Fences
        from hue_bridge_ui.backend.hue_v1_rules import HueV1RulesBackend
        from hue_bridge_ui.importer.flow import kept_addresses
        try:
            return Door(self.writers, lambda b: str(self.bridge_meta(b).get("name") or b),
                        self.settings.journal_dir / "cleanup",
                        fences=Fences(self.settings.live_env,
                                      frozenset(s.bridge_id for s in self.settings.bridges)),
                        kept=kept_addresses(HueV1RulesBackend(self.writers, alert=self.alert)))
        except Exception as e:  # noqa: BLE001 - cleanup must never take the app down
            # fail CLOSED for cleanup only: no door means no cleanup routes; every other route stays up, LOUDLY
            self.alert("cleanup_disabled", "", f"{type(e).__name__}: {e}")
            return None

    def programs(self) -> Any:
        """The programmer seam. Always present (offline previews compile against the cache);
        installs go through `HueV1RulesBackend` on the writable bridges only, and stay refused while
        `INSTALL_GATE_OPEN` is False."""
        from hue_bridge_ui.backend.hue_v1_rules import HueV1RulesBackend
        from hue_bridge_ui.backend.hue_v1_rules.compiler import compile_automation
        from hue_bridge_ui.backend.own_engine import OwnEngineBackend
        from hue_bridge_ui.control.automation import INSTALL_GATE_OPEN, ProgramControl

        engines = frozenset(b.bridge_id for b in self.settings.bridges if b.kind == "engine")
        backend: HueV1RulesBackend | None = None
        if self.writers:
            # `kind=engine` gets OwnEngineBackend; its profile check applies to the engine ids only
            backend = OwnEngineBackend(self.writers, alert=self.alert, engine_bridges=engines) if engines & \
                set(self.writers) else HueV1RulesBackend(self.writers, alert=self.alert)
        writable = frozenset(b for b, w in self.writers.items() if b in w.allowlist.writable)
        return ProgramControl(self, compile_fn=compile_automation, backend=backend,
                              install_enabled=INSTALL_GATE_OPEN, writable=writable)

    def refresh(self, bridge_id: str, *, lights: bool = False) -> None:
        """After a structural write (a scene made / edited, a device renamed): re-read that bridge now. `lights`: a
        light's own settings changed (name, power-on); the poll leaves lights to the event stream, which carries
        only their state, so this re-reads the whole bridge once."""
        p = self.pollers.get(bridge_id)
        if p is not None:
            try:
                p.poll_once(full=lights)
            except Exception as e:  # display freshness only; the receipt is already journaled
                log.warning("refresh %s failed: %s", bridge_id, e)

    def _on_resync(self, bridge_id: str, reason: str) -> None:
        log.warning("resync %s: %s", bridge_id, reason)
        p = self.pollers.get(bridge_id)
        if p is not None:
            p.request_resync(bridge_id, reason)

    # ------------------------------------------------------------------ StateView
    def bridge_ids(self) -> list[str]:
        return self.cache.bridge_ids()

    def items(self, bridge_id: str, cls: str) -> list[tuple[str, dict[str, Any]]]:
        return self.cache.items(bridge_id, cls)

    def bridge_meta(self, bridge_id: str) -> Mapping[str, Any]:
        return self.cache.meta.get(bridge_id, BridgeMeta(bridge_id)).as_dict()

    def our_key_tokens(self, bridge_id: str) -> frozenset[str]:
        return self._our_tokens.get(bridge_id, frozenset())

    def _sse_state(self, bid: str) -> dict[str, Any]:
        if self.settings.offline is not None:
            return {"state": SSEState.offline.value}
        if not self.settings.sse:
            return {"state": SSEState.disabled.value}
        c = self.sse.get(bid)
        return c.health.as_json(time.monotonic()) if c else {"state": SSEState.disconnected.value}

    def health(self) -> dict[str, Any]:
        now = time.time()
        bridges = {}
        ok = True
        for bid in self.bridge_ids():
            m = self.cache.meta.get(bid, BridgeMeta(bid))
            sse = self._sse_state(bid)
            healthy_sse = sse["state"] in ("connected", "offline", "disabled") or (
                # a reconnect / idle re-proof in progress is not an outage until it outlasts the bound
                sse["state"] in ("connecting", "disconnected")
                and (sse.get("keepalive_age_s") or 1e9) < 2 * STALL_AFTER_S)
            if not m.reachable or not healthy_sse:
                ok = False
            bridges[bid] = {
                "name": m.name, "reachable": m.reachable, "sse": sse,
                **({"refused": self.refused[bid]} if bid in self.refused else {}),
                "last_poll_age_s": None if m.last_poll_at is None else round(now - m.last_poll_at, 3),
                "last_poll_ok_age_s": None if m.last_poll_ok_at is None else round(now - m.last_poll_ok_at, 3),
                "poll_failures": m.poll_failures, "apiversion": m.apiversion,
                "cache_age_s": self.cache.age_s(bid), "last_error": m.last_error,
            }
        with self._lock:
            alerts = list(self.alerts)[-10:]
        mode = "offline" if self.settings.offline is not None else "live"
        effects_open = {bid: len(v2.store.open_ops(bid)) for bid, (v2, _) in self.effects.items()}
        return {"ok": ok and bool(bridges), "mode": mode, "uptime_s": round(now - self.started_at, 1),
                "started_at": self.started_at,
                "bridges": bridges, "recent_alerts": alerts, "effects_open": effects_open}

    def state(self) -> dict[str, Any]:
        """Light state snapshot for the liveness harness (`via` / `creationtime` / `received_at`)."""
        out: dict[str, Any] = {}
        for bid in self.bridge_ids():
            lights = {}
            for lid, body in self.cache.items(bid, "lights"):
                s = body.get("state") or {}
                meta = body.get("_hue_bridge_ui") or {}
                lights[lid] = {"on": s.get("on"), "bri": s.get("bri"), "brightness_pct": s.get("brightness_pct"),
                               "via": meta.get("via", "poll"), "event_id": meta.get("event_id"),
                               "creationtime": meta.get("creationtime"), "received_at": meta.get("received_at")}
            out[bid] = {"lights": lights, "sse": self._sse_state(bid)["state"]}
        return {"generated_at": time.time(), "bridges": out}


def build_app(rt: Runtime) -> Any:
    from hue_bridge_ui.web.app import create_app

    s = rt.settings
    # add-on mode has no Caddy and reads no secret file: the door is the Supervisor peer check, and `secret` is an
    # unused random value create_app never compares against
    secret = os.urandom(32) if s.ingress else s.secret()
    return create_app(rt, secret=secret, principals=s.principals, allowed_hosts=s.allowed_hosts,
                      ingress=owner(s.env) if s.ingress else None,
                      pins=rt.prefs.pins, pin=rt.prefs.set, control=rt.control(), events=None if s.offline is not None else rt.events,
                      refresh=rt.refresh, programs=rt.programs(), effects=rt.effects_engine(),
                      obligations=rt.obligations(), cleanup=rt.cleanup(), offline=s.offline is not None,
                      pairing=rt.pairing_job(), first_run=not s.bridges and s.offline is None)


def bind_listener(rt: Runtime) -> Any:
    """Bind the ONE configured listener and return the socket.

    `unix:` binds AF_UNIX ourselves (uvicorn's `uds=` chmods it 0666; we want 0660 in a 0750
    dir). TCP binds loopback only; `config.parse_listen` already refused anything else
    except 0.0.0.0 inside the container netns, where compose publishes on 127.0.0.1 only."""
    import socket

    ln = rt.settings.listen
    if ln.unix is not None:
        sock = ln.unix
        sock.parent.mkdir(parents=True, exist_ok=True)
        if sock.exists() or sock.is_symlink():
            sock.unlink()
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        old = os.umask(0o117)
        try:
            s.bind(str(sock))
        finally:
            os.umask(old)
        os.chmod(sock, 0o660)
        return s
    fam = socket.AF_INET6 if ":" in ln.host else socket.AF_INET
    s = socket.socket(fam, socket.SOCK_STREAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind((ln.host, ln.port))
    return s


def serve(rt: Runtime) -> None:
    import uvicorn

    app = build_app(rt)
    s = bind_listener(rt)
    log.info("listening on %s", rt.settings.listen)
    # fd only: uvicorn binds nothing itself when given an inherited fd.
    # an open /api/events stream would hold a graceful shutdown forever: bound it
    config = uvicorn.Config(app, fd=s.fileno(), log_level="info", proxy_headers=False,
                            server_header=False, date_header=False, timeout_graceful_shutdown=3)
    server = uvicorn.Server(config)
    rt._server = server  # a finished pairing stops it (`request_restart`)
    if rt.restart_requested:  # asked for before the server existed (a bridge answered during start-up)
        server.should_exit = True
    try:
        server.run()
    finally:
        rt.stop_effects("system:sigterm")  # uvicorn returns on SIGTERM/SIGINT: every host op stops + restores
        rt.events.close()
        s.close()


def _logging() -> None:
    h = logging.StreamHandler()
    h.addFilter(RedactingFilter())
    h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    root = logging.getLogger()
    root.handlers[:] = [h]
    root.setLevel(logging.INFO)


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="hue_bridge_ui")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sp = sub.add_parser("serve", help="serve the read-only UI on HUE_BRIDGE_UI_LISTEN (loopback TCP or unix socket)")
    sp.add_argument("--offline", type=Path, default=None, help="serve tokenised fixture dumps from DIR")
    pp = sub.add_parser("pin", help="pin / unpin a room or zone on Home (stored in HUE_BRIDGE_UI_DB, not on a bridge)")
    pp.add_argument("op", choices=("add", "rm", "ls"))
    pp.add_argument("ref", nargs="?", default="", help="BRIDGEID/GROUPID")
    sub.add_parser("effects", help="effects stop --all (deploy/rollback): stop every effect, restore, check nothing is left running",
                   add_help=False)
    sub.add_parser("setup", help="first run: pair a bridge by its link button, write keys, secret and env file",
                   add_help=False)
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["effects"]:
        _logging()
        from hue_bridge_ui.stream.service import effects_main
        return effects_main(argv[1:])
    if argv[:1] == ["setup"]:
        from hue_bridge_ui.setup import main as setup_main
        return setup_main(argv[1:])
    args = ap.parse_args(argv)
    if args.cmd == "pin":
        return _pin(args.op, args.ref)
    _logging()
    env0 = dict(os.environ)  # before `load` folds settings.json in: a re-exec must read the file afresh
    rt: Runtime | None = None
    try:
        settings = load(offline=args.offline)
        with Runtime(settings) as rt:
            if settings.offline is not None:
                rt.start_offline(settings.offline)
            else:
                rt.start_live()
                rt.open_writers()
                rt.start_schedule_checks()
                rt.start_import_checks()
            serve(rt)
    except (ApiVersionError, ConfigError) as e:
        log.critical("refusing to start: %s", e)
        return 2
    if rt is not None and rt.restart_requested:
        _reexec(argv, env0)
    return 0


def _reexec(argv: Sequence[str], env: Mapping[str, str]) -> None:
    """Replace this process with the same `serve` (the add-on's pairing). Re-exec, not exit-and-loop: the app stays
    the process the Supervisor's SIGTERM reaches (run.sh `exec`s it), keeps run.sh's dropped privileges, and its
    sockets do not survive the exec (Python opens them non-inheritable)."""
    log.warning("bridge paired: restarting into the live house")
    sys.stdout.flush()
    sys.stderr.flush()
    os.execve(sys.executable, [sys.executable, "-m", "hue_bridge_ui", *argv], dict(env))


def _pin(op: str, ref: str) -> int:
    from hue_bridge_ui.config import Settings as _S
    from hue_bridge_ui.config import read_settings_file
    try:  # the DB `serve` uses: the environment's when set, else settings.json's (HUE_BRIDGE_UI_HOME), else the default
        filed = read_settings_file(os.environ)
    except ConfigError as e:
        print(f"refused: {e}", file=sys.stderr)
        return 2
    name = "HUE_BRIDGE_UI_DB"
    db = Path((os.environ[name] if name in os.environ else filed.get(name)) or _S.db_path)
    store = PinStore(db)
    try:
        if op == "ls":
            for b, g in store.pins():
                print(f"{b}/{g}")
            return 0
        bid, sep, gid = ref.partition("/")
        if not sep or not bid or not gid:
            print("usage: hue_bridge_ui pin add|rm BRIDGEID/GROUPID", file=sys.stderr)
            return 2
        if op == "add":
            store.add(bid, gid)
        elif not store.remove(bid, gid):
            print(f"{ref}: not pinned", file=sys.stderr)
            return 1
        return 0
    finally:
        store.close()


if __name__ == "__main__":
    sys.exit(main())
