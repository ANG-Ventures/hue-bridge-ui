"""The host-streamed effects engine: start, run, supervise, stop, reconcile.

`StreamEngine` drives ONE bridge. It is the only code that streams (it alone constructs a
transport, through the injected factory whose production value builds `DtlsStream`).

    start(spec, lights, principal)   slot_verdict, confinement, pre-images -> effect_intent,
                                     PUT {action: start}, handshake, frames (25 Hz)
    stop(op_id, principal)           stop frames, PUT {action: stop}, RestoreHandle restore + readback,
                                     effect_closed(stopped)
    reconcile()                      startup: every op not closed -> stop PUT if ours is running,
                                     restore under staleness, close interrupted|recovered
    stop_all(principal)              every live op (SIGTERM, `hue_bridge_ui effects stop --all`)

Supervision: every `supervise_s` the configuration list is re-read and judged by
`slot_verdict(running=True)`; `start_ok` (the bridge dropped ours, nobody else active) is the reconnect
path. A failed datagram send is NOT (a blackhole shorter than T_bridge ends with 0 reconnects): the
frame is dropped and counted, and only the bridge marking ours inactive starts a reconnect: up to 3 attempts at +1/+2/+4 s, each re-running `slot_verdict` first, each
handshake bounded by 3 s; 5 reconnects per op; 3 within 10 min alerts `effect_flapping`;
exhausted -> `failed` + restore + `effect_failed`. `busy`/`preempted` -> `preempted`: no
reconnect, no restore, info notification. Frame watchdog: fewer than 20 frames/s over 5 s alerts
`effect_degraded`.

INVARIANT (re-read before act): immediately before any restore PUT, stop/start PUT, GC DELETE, or a
`verified: ok` record, the live object is re-read and judged by `slot.act_refusal` (holder ours, GC victim inactive,
light reachable:true), with `lifecycle.observe` (our lights not taken) and `slot.restore_is_safe` (staleness) on the same
fresh reads. A run whose sends failed until the bridge went inactive is deferred + fail closed even with 0 reconnects.
Refusal is fail closed: a `failed`/`unknown_owner` obligation, never a write.

Crash boundaries for the kill -9 tests are named calls of `self._boundary(name)`, a no-op in
the product; only a test build injects a hook (nothing in this package reads a kill variable).
"""

from __future__ import annotations

import json
import logging
import os
import secrets
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

from hue_bridge_ui.bridge.client import read_failure
from hue_bridge_ui.core.address import Address
from hue_bridge_ui.core.receipts import OpKind
from hue_bridge_ui.core.sequence import helper_running, installed_helpers
from hue_bridge_ui.model.effects import Candle, PaletteCycle, Residency, Target, effect_from_json, effect_to_json
from hue_bridge_ui.stream.journal import CLOSE_REASONS, LIVE_STATES, RESTORE_FAILED, HostKind, restore_terminal
from hue_bridge_ui.stream.lifecycle import Action, Obs, decide, observe
from hue_bridge_ui.stream.packet import encode
from hue_bridge_ui.stream.render import frame, is_effect_frame
from hue_bridge_ui.stream.slot import Slot, act_refusal, restore_is_safe, slot_verdict
from hue_bridge_ui.stream.transport import HANDSHAKE_TIMEOUT_S, Transport, TransportError, failure_cause
from hue_bridge_ui.writer.errors import Code, WriteFailed, WriteRefused
from hue_bridge_ui.writer.restore import mint
from hue_bridge_ui.writer.v2 import CFG, V2Writer
from hue_bridge_ui.writer.writer import Op, Plan, _gamut_of, bridge_read, light_signature, restore_state, signature_matches

__all__ = ["BOUNDARIES", "OpRun", "StreamEngine"]

log = logging.getLogger("hue_bridge_ui.stream")

FRAME_HZ = 25.0
CHECKPOINT_S = 10.0  # a running op's liveness, outside the hash-chained journal (a previous release replays that)
CHECKPOINT_FILE = "fx-checkpoint.json"
SEED_MIN, SEED_MAX = -(2**63), 2**63 - 1  # render._unit packs the seed as ">q"
RECONNECT_DELAYS = (1.0, 2.0, 4.0)  #
RECONNECT_BUDGET = 5
FLAP_COUNT, FLAP_WINDOW_S = 3, 600.0
WATCHDOG_S, WATCHDOG_FPS = 5.0, 20.0
RESTORE_SETTLE_S, RESTORE_RETRY_S = 0.4, 2.0  # readback within 5 s, one retry at +2 s
STOP_CONFIRM_S, STOP_CONFIRM_STEP_S = 3.0, 0.25  # a failed stop PUT waits this long for inactive
MAX_OURS_CONFIGS = 4  #
UNREADABLE_PAGE_N, UNREADABLE_PAGE_S = 3, 60.0  # cell 2: page once after 3 consecutive unreadable reads over >= 60 s
CONFIG_NAME = "Hue Bridge UI fx"
BOUNDARIES = ("after_intent", "start_sent", "after_start_ack", "running", "after_stop_put", "restore_1")

AlertFn = Callable[[str, str, str], None]


class CleanupDeferred(Exception):
    """Cleanup must not go on yet (nothing written past this point); the shared cleanup exit queues the op."""


class _TakenOver(Exception):
    """The restore's own pre-write check saw another app on our lights: close `preempted`."""


@dataclass
class OpRun:
    op_id: str
    config_id: str
    config_tag: str | None
    spec: Candle | PaletteCycle
    seed: int
    lights: tuple[str, ...]
    channels: dict[int, str]  # channel id -> light
    gamuts: dict[str, list[list[float]]]
    pre: dict[str, dict[str, Any]]
    state: str = "intent"
    transport: Transport | None = None
    stop_evt: threading.Event = field(default_factory=threading.Event)
    thread: threading.Thread | None = None
    frames_sent: int = 0
    send_errors: int = 0
    last_successful_send_at: float | None = None
    reconnects: int = 0
    cleanup_disconnected: bool = False
    reconnect_times: deque[float] = field(default_factory=deque)
    last_frame: dict[str, tuple[float, float, float]] = field(default_factory=dict)
    lock: threading.RLock = field(default_factory=threading.RLock)
    outcome: str | None = None  # why the loop ended on its own: failed | preempted
    holder: str | None = None  # label from the observation that actually saw preemption
    seen_obs: Obs | None = None  # the lifecycle observation from the read that ended the loop
    stopped_at: float | None = None
    # cold path: seconds since start() was entered, per stage (in memory and logged, never journaled)
    timings: dict[str, Any] = field(default_factory=lambda: {"entry_wall": 0.0, "stages": {}})


class StreamEngine:
    def __init__(self, v2: V2Writer, *, app_id: str, transport_factory: Callable[[], Transport] | None,
                 alert: AlertFn | None = None, notify: AlertFn | None = None,
                 now: Callable[[], float] = time.time, mono: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep, frame_hz: float = FRAME_HZ,
                 supervise_s: float = 2.0, reconnect_delays: Sequence[float] = RECONNECT_DELAYS,
                 handshake_s: float = HANDSHAKE_TIMEOUT_S, restore_settle_s: float = RESTORE_SETTLE_S,
                 restore_retry_s: float = RESTORE_RETRY_S, boundary: Callable[[str], None] | None = None,
                 stop_confirm_s: float = STOP_CONFIRM_S) -> None:
        self.v2 = v2
        self.w = v2.w
        self.bridge_id = v2.bridge_id
        self.app_id = app_id
        self._factory = transport_factory
        # the callbacks are only ever invoked through `_notify`, which swallows and logs their failure
        self._on_alert: AlertFn = alert or (lambda k, b, d: None)
        self._on_notice: AlertFn = notify or (lambda k, b, d: log.info("NOTICE %s %s %s", k, b, d))
        self._now, self._mono, self._sleep = now, mono, sleep
        self._period = 1.0 / frame_hz
        self._supervise_s = supervise_s
        self._delays = tuple(reconnect_delays)
        self._handshake_s = handshake_s
        self._settle, self._retry = restore_settle_s, restore_retry_s
        self._stop_confirm_s = stop_confirm_s
        self._boundary = boundary or (lambda name: None)
        self._runs: dict[str, OpRun] = {}
        self._lock = threading.RLock()
        self.restore_failures: list[tuple[str, str]] = []  # (op_id, light) this process failed to restore
        # cell 2: op -> monotonic times of its consecutive unreadable reads; the op is open and nothing was written
        self.retrying: dict[str, list[float]] = {}
        self._retry_ctx: dict[str, tuple[str, str]] = {}  # live op -> (close reason, principal) for its retry
        self._retry_paged: set[str] = set()
        self._legacy_ck_logged = False
        self._observed_holder: str | None = None
        self._retry_thread: threading.Thread | None = None
        self.stop_stages: dict[str, dict[str, Any]] = {}  # op -> stage timings of its latest cleanup
        self._retry_exit = threading.Event()
        self._stream_ended: set[str] = set()  # open ops whose stream is confirmed stopped
        # every BridgeWriter write refuses lights driven by a live op on this bridge
        self.w.driven_lights = self.driven_lights

    def driven_lights(self) -> frozenset[str]:
        """ interlock: lights of every LIVE op, plus every open op whose stream this process has not confirmed
        stopped (the bridge may still own the stream and commit its last frame over a manual write).
        In memory only, so after a restart every open op holds its lights until the reconciler confirms it."""
        held = {str(lid) for op in self.v2.store.open_ops(self.bridge_id) if op["op_id"] not in self._stream_ended
                for lid in op["lights"]}
        return self.v2.store.live_lights(self.bridge_id) | frozenset(held)

    # ------------------------------------------------------------------ notifications
    def _notify(self, kind: str, detail: str, *, notice: bool = False) -> None:
        """The ONE invocation of the alert/notice callbacks. A raising backend is swallowed and
        logged (`notify_failed`, never the host-ops journal: build 1 must still read it); lifecycle code never
        calls a callback directly, so a delivery failure can never skip `_end_on_own`/`_finish` or a restore."""
        try:
            if notice:
                self._on_notice(kind, self.bridge_id, detail)
            else:
                self._on_alert(kind, self.bridge_id, detail)
        except Exception as e:  # noqa: BLE001  delivery failure is logged, never propagated
            log.warning("notify_failed %s %s: %s", "notice" if notice else "alert", kind, type(e).__name__)

    # ------------------------------------------------------------------ journal
    def _log(self, kind: HostKind, payload: Mapping[str, Any]) -> None:
        self.v2._log(kind, {**payload, "at": round(self._now(), 3)})

    def _state(self, run: OpRun | str, state: str, **extra: Any) -> None:
        op_id = run if isinstance(run, str) else run.op_id
        self._log(HostKind.effect_state, {"op_id": op_id, "state": state, **extra})
        if not isinstance(run, str):
            run.state = state

    # ------------------------------------------------------------------ reads
    def _configs(self) -> list[dict[str, Any]]:
        return [dict(c) for c in bridge_read(lambda: self.w.reader.get_v2("entertainment_configuration"))]

    def _light(self, lid: str) -> dict[str, Any]:
        body = bridge_read(lambda: self.w.reader.get_class(f"lights/{lid}"))
        return dict(body) if isinstance(body, Mapping) else {}

    def _ent_by_light(self) -> dict[str, str]:
        """v1 light id -> its entertainment service rid (one per stream-capable light)."""
        return {str(e["id_v1"]).rsplit("/", 1)[1]: str(e["id"])
                for e in bridge_read(lambda: self.w.reader.get_v2("entertainment"))
                if str(e.get("id_v1", "")).startswith("/lights/")}

    def channel_map(self, cfg: Mapping[str, Any], ent: Mapping[str, str]) -> dict[int, str]:
        """channel id -> v1 light, from the configuration's own channels (each one entertainment service)."""
        by_rid = {v: k for k, v in ent.items()}
        out: dict[int, str] = {}
        for ch in cfg.get("channels") or []:
            members = ch.get("members") or []
            rids = {str((m.get("service") or {}).get("rid")) for m in members if isinstance(m, Mapping)}
            unresolved = sorted(r for r in rids if r not in by_rid)
            if unresolved:  # a member we cannot name is never dropped (no pre-image, no restore)
                raise WriteRefused(Code.SHAPE, "channel_member_unresolved",
                                   f"{ch.get('channel_id')}:{','.join(unresolved)}")
            lights = {by_rid[r] for r in rids}
            if len(lights) != 1:
                raise WriteRefused(Code.SHAPE, "channel_not_one_light", str(ch.get("channel_id")))
            out[int(ch["channel_id"])] = lights.pop()
        return out

    def _ours_configs(self, cfgs: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
        return [c for c in cfgs if self.v2.store.lookup(self.bridge_id, CFG, str(c["id"])) is not None]

    # ------------------------------------------------------------------ configuration
    def _ensure_config(self, lights: Sequence[str], ent: Mapping[str, str], principal: str,
                       cfgs: list[dict[str, Any]]) -> tuple[str, str | None, bool]:
        """(id, tag, created): an existing ours configuration of exactly these lights, else a new one."""
        want = set(lights)
        for c in self._ours_configs(cfgs):
            try:
                if set(self.channel_map(c, ent).values()) == want and len(c.get("channels") or []) == len(want):
                    rec = self.v2.store.lookup(self.bridge_id, CFG, str(c["id"]))
                    tag = next((o.tag for o in rec.ops if o.addr.id == c["id"]), None) if rec else None
                    return str(c["id"]), tag, False
            except WriteRefused:
                continue
        ours = self._ours_configs(cfgs)
        if len(ours) >= MAX_OURS_CONFIGS:  # the oldest unused (inactive) goes first
            idle = [c for c in ours if c.get("status") != "active"]
            if not idle:
                raise WriteRefused(Code.CAPACITY, "too_many_ours_configs", str(len(ours)))
            victim = min(idle, key=self._receipt_of)
            cid = str(victim["id"])
            self.v2.execute(Plan(self.bridge_id, "fx:cfg:gc", (Op(OpKind.delete, Address(CFG, cid),
                                                                     expect_tag=self._tag_of(victim)),)),
                            principal=principal, confirm=f"delete /clip/v2/resource/entertainment_configuration/{cid}")
        body = {"type": "entertainment_configuration", "metadata": {"name": CONFIG_NAME},
                "configuration_type": "other",
                "locations": {"service_locations": [{"service": {"rid": ent[x], "rtype": "entertainment"},
                                                     "positions": [{"x": 0.0, "y": 0.0, "z": 0.0}]} for x in lights]}}
        op = self.v2.execute(Plan(self.bridge_id, "fx:cfg", (Op(OpKind.create, Address(CFG, "$ref:cfg"), body),)),
                             principal=principal).ops[0]
        return op.addr.id, op.tag, True

    def _receipt_of(self, cfg: Mapping[str, Any]) -> str:
        rec = self.v2.store.lookup(self.bridge_id, CFG, str(cfg["id"]))
        return rec.created_at if rec is not None else ""

    def _tag_of(self, cfg: Mapping[str, Any]) -> str | None:
        from hue_bridge_ui.core.address import Resource
        from hue_bridge_ui.core.tag import tag_of
        return tag_of(Resource(CFG, str(cfg["id"]), dict(cfg)))

    def _action(self, run: OpRun, action: str, principal: str) -> None:
        self.v2.execute(Plan(self.bridge_id, f"fx:{action}", (Op(OpKind.modify, Address(CFG, run.config_id),
                                                                 {"action": action}, expect_tag=run.config_tag),)),
                        principal=principal)

    # ------------------------------------------------------------------ start
    def start(self, spec: Candle | PaletteCycle, lights: Sequence[str], principal: str, *,
              seed: int | None = None) -> str:
        if not isinstance(spec, (Candle, PaletteCycle)):
            raise WriteRefused(Code.SHAPE, "not_a_host_effect", type(spec).__name__)
        if seed is not None and not SEED_MIN <= seed <= SEED_MAX:  # the renderer packs it as a signed 64-bit int
            raise WriteRefused(Code.SHAPE, "seed_out_of_range", str(seed))
        if self._factory is None:  # the bridge's journal is open for recovery only
            raise WriteRefused(Code.SHAPE, "no_streaming_clientkey", self.bridge_id)
        Target(self.bridge_id, tuple(lights)).check(Residency.host)
        self.w.allowlist.check_effects(self.bridge_id)
        t_in, wall_in = self._mono(), self._now()
        marks: dict[str, float] = {}  # stage timings, seconds since entry
        with self._lock:
            busy = self.v2.store.live_lights(self.bridge_id) | {x for r in self._runs.values() for x in r.lights}
            if self.v2.store.open_ops(self.bridge_id) or self._runs:  # one streamed effect per bridge
                raise WriteRefused(Code.SLOT_BUSY, "effect_already_running", ",".join(sorted(busy)))
            from hue_bridge_ui.stream.service import restore_obligations
            pending = sorted({o["light"] for o in restore_obligations(self)} & set(lights), key=int)
            if pending:  # a closed op's open obligation blocks only a new effect on that light
                raise WriteRefused(Code.SLOT_BUSY, "restore_pending", ",".join(pending))
            # every planned light shared_unowned + stream-capable is enforced by the v2 writer on create;
            # here, the light must have an entertainment service at all
            ent = self._ent_by_light()
            missing = [x for x in lights if x not in ent]
            if missing:
                raise WriteRefused(Code.SHAPE, "light_not_streamable", ",".join(missing))
            cfgs = self._configs()
            v = slot_verdict(cfgs, "", self.app_id, running=False)
            if v.slot is not Slot.start_ok:
                raise WriteRefused(Code.SLOT_BUSY, "slot_busy", v.holder or "")
            marks["reads"] = self._mono() - t_in
            cid, tag, created = self._ensure_config(lights, ent, principal, cfgs)
            if created:
                cfgs = self._configs()
            cfg = next((c for c in cfgs if c["id"] == cid), None)
            if cfg is None:
                raise WriteRefused(Code.MISSING, "config_vanished", cid)
            chans = self.channel_map(cfg, ent)
            if sorted(chans.values()) != sorted(lights):  # membership == planned set
                raise WriteRefused(Code.SHAPE, "config_membership_differs", cid)
            v = slot_verdict(cfgs, cid, self.app_id, running=False)
            if v.slot is not Slot.start_ok:
                raise WriteRefused(Code.SLOT_BUSY, "slot_busy", v.holder or "")
            marks["config"] = self._mono() - t_in
            pre: dict[str, dict[str, Any]] = {}
            gamuts: dict[str, list[list[float]]] = {}
            # the pre-images and the interlock going live (`activating`) are one step under the writer's lock: a
            # direct write either lands before the read (and is restored to) or is refused HOST_OP_ACTIVE
            with self.w.lock:
                all_lights = bridge_read(lambda: self.w.reader.get_class("lights"))  # one read for every pre-image
                for lid in lights:
                    body = dict(all_lights.get(lid) or {})
                    pre[lid] = light_signature(body.get("state") or {})
                    g = _gamut_of(body).get("gamut")
                    if g:
                        gamuts[lid] = g
                run = OpRun("op_" + secrets.token_hex(8), cid, tag, spec,
                            secrets.randbits(31) if seed is None else seed, tuple(lights), chans, gamuts, pre)
                marks["pre_images"] = self._mono() - t_in
                run.timings = {"entry_wall": wall_in, "t_in": t_in, "stages": marks, "config_created": created}
                self._log(HostKind.effect_intent, {
                    "op_id": run.op_id, "residency": "host", "bridge_id": self.bridge_id, "lights": list(lights),
                    "spec": effect_to_json(spec), "seed": run.seed, "principal": principal, "pre_images": pre,
                    "channel_map": {lid: ch for ch, lid in chans.items()}, "receipt_id": None,
                    "config_id": cid, "config_tag": tag, "started_at": round(self._now(), 3)})
                self._boundary("after_intent")
                run.lock.acquire()  # not published yet: no cleanup can hold this lock while waiting for writer.lock
                self._runs[run.op_id] = run
                try:
                    self._state(run, "activating")
                except BaseException:
                    run.lock.release()
                    raise
        try:
            self._action(run, "start", principal)
            self._mark(run, "start_ack")
            self._boundary("start_sent")
            self._boundary("after_start_ack")
            self._check_pinned_map(run)  # the acked configuration still maps channels as pinned
            self._mark(run, "map_checked")
            assert self._factory is not None
            run.transport = self._factory()
            run.transport.connect(10.0)
            self._mark(run, "handshake")
            self._state(run, "running")
            run.thread = threading.Thread(target=self._loop, args=(run,), name=f"fx-{run.op_id}", daemon=True)
            run.thread.start()
        except Exception as e:  # a process kill is not an exception here: the reconciler owns it
            log.warning("effect %s start failed: %s", run.op_id, failure_cause(e))
            self._notify("effect_failed", f"{run.op_id}: start failed: {type(e).__name__}")
            self._finish(run, "failed", principal="system:supervisor", put_stop=True)
            if isinstance(e, WriteRefused):
                raise
            raise WriteRefused(Code.SHAPE, "effect_start_failed", type(e).__name__) from None
        finally:
            run.lock.release()
        log.info("effect %s start returning stages %s", run.op_id, self._stages(run))
        return run.op_id

    def _mark(self, run: OpRun, stage: str) -> None:
        run.timings["stages"][stage] = self._mono() - run.timings.get("t_in", self._mono())

    @staticmethod
    def _stages(run: OpRun) -> dict[str, Any]:
        return {"entry_wall": run.timings.get("entry_wall"), "config_created": run.timings.get("config_created"),
                "stages": {k: round(v, 3) for k, v in run.timings.get("stages", {}).items()}}

    # ------------------------------------------------------------------ run loop + supervisor
    def _send_frame(self, run: OpRun, t: float, seq: int) -> None:
        f = frame(run.spec, t, run.seed, run.lights, run.gamuts)
        assert run.transport is not None
        run.transport.send(encode(run.config_id, seq, {ch: f[lid] for ch, lid in run.channels.items()}))
        previous_send_at = run.last_successful_send_at
        run.last_successful_send_at = self._now()
        run.last_frame = f
        run.frames_sent += 1
        if previous_send_at is None or run.last_successful_send_at - previous_send_at >= CHECKPOINT_S:
            self._checkpoint(run)

    def _loop(self, run: OpRun) -> None:
        self._boundary("running")
        t0 = self._mono()
        next_sup = t0 + self._supervise_s
        next_ckpt = t0 + CHECKPOINT_S
        win_t, win_n, degraded = t0, 0, False
        seq = 0
        while not run.stop_evt.is_set():
            now = self._mono()
            try:
                self._send_frame(run, now - t0, seq)
                if seq == 0:
                    self._mark(run, "first_frame")
                    log.info("effect %s start stages %s", run.op_id, self._stages(run))
                seq += 1
                win_n += 1
            except TransportError:
                run.send_errors += 1  # dropped; the bridge decides (T_bridge) whether the stream is gone
            except Exception as e:  # noqa: BLE001  a renderer/encoder fault: never an orphaned running op
                log.warning("effect %s frame failed: %s", run.op_id, type(e).__name__)
                run.outcome = "failed"
                break
            if now - win_t >= WATCHDOG_S:
                if win_n / (now - win_t) < WATCHDOG_FPS and not degraded:
                    degraded = True
                    self._notify("effect_degraded", f"{run.op_id}: {win_n / (now - win_t):.1f} fps")
                win_t, win_n = now, 0
            if now >= next_ckpt:
                next_ckpt = now + CHECKPOINT_S
                self._checkpoint(run)
            if now >= next_sup:
                next_sup = now + self._supervise_s
                verdict = self._judge(run)
                if verdict in (Slot.busy, Slot.preempted):
                    run.outcome = "preempted"
                    break
                if verdict is Slot.start_ok:
                    try:
                        if not self._reconnect(run):
                            break
                    except Exception as e:  # noqa: BLE001  never a dead worker
                        self._supervisor_fault(run, e)
                        break
            run.stop_evt.wait(max(0.0, self._period - (self._mono() - now)))
        if run.outcome is not None and not run.stop_evt.is_set():
            self._end_on_own(run)

    def _supervisor_fault(self, run: OpRun, e: BaseException) -> None:
        """A supervision step raised (e.g. journaling `reconnecting`): queue the op for the retry supervisor first,
        then end the loop through the shared cleanup path. Its replay-before-write handles a record that was appended
        but not projected."""
        log.warning("effect %s supervision failed: %s", run.op_id, type(e).__name__)
        self.retrying.setdefault(run.op_id, [])
        self._retry_ctx[run.op_id] = ("failed", "system:supervisor")
        run.outcome = "failed"

    def _checkpoint(self, run: OpRun) -> None:
        """When this op last streamed (window starts there after a crash, not at its last state change).
        Atomic rewrite; a failure is logged and the op keeps streaming."""
        path = self.v2.journal.path.parent / CHECKPOINT_FILE
        tmp = path.with_name(path.name + ".tmp")
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"op_id": run.op_id, "at": round(self._now(), 3),
                           "last_successful_send_at": run.last_successful_send_at}, f)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
        except OSError as e:
            log.warning("effect %s checkpoint failed: %s", run.op_id, type(e).__name__)

    def _checkpointed(self) -> tuple[str, float] | None:
        try:
            d = json.loads((self.v2.journal.path.parent / CHECKPOINT_FILE).read_text(encoding="utf-8"))
            if "last_successful_send_at" not in d:  # a pre-upgrade checkpoint wrote `at` only
                if not self._legacy_ck_logged:
                    self._legacy_ck_logged = True
                    log.info("legacy checkpoint: reading `at` as last_successful_send_at")
                return str(d["op_id"]), float(d["at"])
            return str(d["op_id"]), float(d["last_successful_send_at"])
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def _judge(self, run: OpRun) -> Slot | None:
        try:
            return self._slot_and_obs(run)
        except Exception as e:  # a failed read is not a verdict: keep streaming, judge next time
            log.warning("effect %s supervisor read failed: %s", run.op_id, read_failure(e))
            return None

    def _slot_and_obs(self, run: OpRun) -> Slot:
        """ONE configuration read: the supervisor's slot verdict and, when it ends the loop, the lifecycle observation
        `decide` will judge (the op ends on the read that saw the takeover, not on a later re-read)."""
        cfgs = self._configs()
        verdict = slot_verdict(cfgs, run.config_id, self.app_id, running=True)
        v = verdict.slot
        if verdict.holder is not None:
            run.holder = verdict.holder
        if v in (Slot.busy, Slot.preempted):
            try:
                ent: dict[str, str] | None = self._ent_by_light()
            except Exception:  # noqa: BLE001  observe() judges what the configuration read alone proves
                ent = None
            run.seen_obs = observe(cfgs, run.config_id, self.app_id, run.lights, ent)
        return v

    def _reconnect(self, run: OpRun) -> bool:
        """True: streaming again. False: the loop must end (`run.outcome` says why)."""
        if run.reconnects >= RECONNECT_BUDGET:
            run.outcome = "failed"
            return False
        with run.lock:
            if run.stop_evt.is_set() or run.state != "running":
                return False
            self._state(run, "reconnecting", reconnects=run.reconnects + 1)
        run.reconnects += 1
        now = self._mono()
        run.reconnect_times.append(now)
        while run.reconnect_times and now - run.reconnect_times[0] > FLAP_WINDOW_S:
            run.reconnect_times.popleft()
        if len(run.reconnect_times) >= FLAP_COUNT:
            self._notify("effect_flapping", f"{run.op_id}: {len(run.reconnect_times)} in 10 min")
        with run.lock:
            if run.transport is not None:
                run.transport.close()
                run.transport = None
        for delay in self._delays:
            if run.stop_evt.wait(delay):
                return False  # SIGTERM / stop cancels pending reconnects
            try:
                v = self._slot_and_obs(run)
            except Exception:  # noqa: BLE001  unreadable bridge: this attempt failed
                continue
            if v in (Slot.busy, Slot.preempted):
                run.outcome = "preempted"
                return False
            committing_running = False
            try:
                with run.lock:  # activation and stop/_finish are serialized; a stop that won the race wins
                    if run.stop_evt.is_set() or run.state != "reconnecting":
                        return False
                    if v is Slot.start_ok:
                        self._action(run, "start", "system:supervisor")
                    try:  # re-validation on EVERY attempt, ours_running too
                        self._check_pinned_map(run)
                    except WriteRefused:
                        run.outcome = "failed"
                        return False
                    assert self._factory is not None
                    t = self._factory()
                    t.connect(self._handshake_s)
                    run.transport = t
                    committing_running = True
                    self._state(run, "running")
                    return True
            except Exception as e:  # noqa: BLE001  one failed transport attempt
                if committing_running:
                    raise  # journal failures go to replay-before-cleanup, never another activation
                log.warning("effect %s reconnect failed: %s", run.op_id, type(e).__name__)
                continue
        run.outcome = "failed"
        return False

    def _check_pinned_map(self, run: OpRun) -> None:
        """the configuration's live channel map is the one frames are encoded for (`run.channels`)."""
        cfg = next((c for c in self._configs() if c["id"] == run.config_id), None)
        if cfg is None or self.channel_map(cfg, self._ent_by_light()) != run.channels:
            raise WriteRefused(Code.SHAPE, "config_membership_differs", run.config_id)

    def _observe(self, cid: str | None, lights: Sequence[str]) -> Obs:
        """ONE read for an ending op (lifecycle.observe): the snapshot `decide` judges. A failed read is
        `unreadable`, a cell of the table like any other."""
        self._observed_holder = None
        try:
            cfgs = self._configs()
        except Exception as e:  # noqa: BLE001
            log.warning("configuration read before stop failed: %s", read_failure(e))
            return Obs.unreadable
        try:
            ent: dict[str, str] | None = self._ent_by_light()
        except Exception as e:  # noqa: BLE001  what the configuration read proves still stands
            log.warning("light map read before stop failed: %s", type(e).__name__)
            ent = None
        self._observed_holder = slot_verdict(cfgs, cid or "", self.app_id, running=True).holder
        return observe(cfgs, cid, self.app_id, lights, ent)

    def _note_unreadable(self, op_id: str, ctx: tuple[str, str] | None) -> None:
        """cell 2 `retry`: nothing is written and the op stays open (`retry_unreadable` is logged with its time, not
        journaled: build 1's journal replay must still read this file on rollback). 3 consecutive unreadable reads
        spanning >= 60 s page once."""
        reads = self.retrying.setdefault(op_id, [])
        reads.append(self._mono())
        if ctx is not None:
            self._retry_ctx[op_id] = ctx
        log.warning("effect %s retry_unreadable at %.3f (read %d)", op_id, self._now(), len(reads))
        if (len(reads) >= UNREADABLE_PAGE_N and reads[-1] - reads[0] >= UNREADABLE_PAGE_S
                and op_id not in self._retry_paged):
            self._retry_paged.add(op_id)
            self._notify("effect_retry_unreadable",
                         f"{op_id}: {len(reads)} unreadable reads over {reads[-1] - reads[0]:.0f} s; op left open")

    def start_retry_supervisor(self) -> None:
        """Product lifetime: one idle ticker per engine, stopped before its journal/writer are closed."""
        if self._retry_thread is None:
            self._retry_thread = threading.Thread(target=self._retry_ticker, name="fx-retry", daemon=True)
            self._retry_thread.start()

    def stop_retry_supervisor(self) -> None:
        self._retry_exit.set()
        if self._retry_thread is not None:
            self._retry_thread.join()
            self._retry_thread = None

    def _retry_ticker(self) -> None:
        while not self._retry_exit.wait(self._supervise_s):
            try:
                self.retry_pending()
            except Exception as e:  # noqa: BLE001  a failed retry is retried next tick
                log.warning("effect retry failed: %s", type(e).__name__)

    @contextmanager
    def _cleanup_attempt(self, op_id: str, ctx: tuple[str, str] | None) -> Iterator[None]:
        """One error exit for all cleanup callers. Durable stopping/reconciling stays outstanding;
        enqueue before surfacing the failure so even the first failed read is retried."""
        try:
            yield
        except Exception as e:
            self.retrying.setdefault(op_id, [])
            if ctx is not None:
                self._retry_ctx[op_id] = ctx
            log.warning("effect %s cleanup failed: %s; will retry", op_id, type(e).__name__)
            self._notify("effect_cleanup_failed", f"{op_id}: {type(e).__name__}; will retry")
            raise

    def _clear_retry(self, op_id: str) -> None:
        self.retrying.pop(op_id, None)
        self._retry_ctx.pop(op_id, None)
        self._retry_paged.discard(op_id)

    def retry_pending(self) -> list[str]:
        """cell 2: re-decide every op left open on an unreadable bridge (the supervisor's cadence, and `stop --all`).
        Returns the ops still waiting. Serialized: the ticker and a caller never close the same op twice."""
        with self._lock:
            for op_id in list(self.retrying):
                run = self._runs.get(op_id)
                if run is not None:
                    reason, principal = self._retry_ctx.get(op_id, ("stopped", "system:supervisor"))
                    self._finish(run, reason, principal=principal, put_stop=True)
                else:
                    self.reconcile(only={op_id})
            return list(self.retrying)

    @staticmethod
    def _refused(e: BaseException) -> bool:
        """The v2 writer saw another streamer on our configuration at write time."""
        return isinstance(e, (WriteFailed, WriteRefused)) and "slot_held_by_another_app" in str(
            getattr(e, "reason", "") or e)

    def _close_preempted(self, op: OpRun | str, state: str, lights: Sequence[str],
                         frames_sent: int | None) -> dict[str, str]:
        """lifecycle `preempt`: `preempted` is durable BEFORE anything else (where the journal's table has the
        transition: running/reconnecting), then ONE `effect_closed` carrying every light's
        `preempted_not_restored`. No per-light record and no light write precede it, so a death in between
        leaves either a `preempted` op (closed without restore on restart) or an untouched op (decided again)."""
        op_id = op if isinstance(op, str) else op.op_id
        if state in ("running", "reconnecting"):
            self._state(op, "preempted")
        out = {x: "preempted_not_restored" for x in lights}
        holder = op.holder if isinstance(op, OpRun) and op.holder else self._observed_holder
        self._log(HostKind.effect_closed, {"op_id": op_id, "close_reason": "preempted", "restore": out,
                                            **({"holder": holder} if holder else {}),
                                            **({"frames_sent": frames_sent} if frames_sent is not None else {})})
        self._notify("effect_preempted", op_id, notice=True)
        return out

    def _end_on_own(self, run: OpRun) -> None:
        """The loop ended itself; how the op ends is `decide`'s (a supervisor `preempted` verdict on an unrelated
        configuration is not preemption: our lights are restored and the op closes `failed`)."""
        why, run.outcome = run.outcome, None  # `_preempted` sets it again only if the table says preempt
        detail = "stream_slot_taken_elsewhere" if why == "preempted" else "reconnect_exhausted"  # cell 1
        try:
            self._finish(run, "failed", principal="system:supervisor", put_stop=True,
                         obs=run.seen_obs if why == "preempted" else None, detail=detail)
        except Exception:  # the shared cleanup exit queued it and surfaced the failure
            return
        if run.outcome != "preempted" and run.op_id not in self.retrying:
            self._notify("effect_failed", f"{run.op_id}: {detail}")

    def _preempted(self, run: OpRun) -> dict[str, str]:
        """lifecycle `preempt` for a live run: no stop PUT, no restore write."""
        with run.lock:
            if run.state == "closed":
                return {}
            if run.transport is not None:
                run.transport.close()
                run.transport = None
            out = self._close_preempted(run, run.state, run.lights, run.frames_sent)
            run.state = "closed"
            run.outcome = "preempted"
            self._runs.pop(run.op_id, None)
            self._clear_retry(run.op_id)
        return out

    # ------------------------------------------------------------------ stop
    def stop(self, op_id: str, principal: str, *, reason: str = "stopped") -> dict[str, str]:
        if reason not in CLOSE_REASONS:
            raise ValueError(f"close_reason {reason!r}")
        run = self._runs.get(op_id)
        if run is None:
            raise WriteRefused(Code.MISSING, "no_running_effect", op_id)
        run.stop_evt.set()
        if run.thread is not None and run.thread is not threading.current_thread():
            run.thread.join(timeout=5.0)
        return self._finish(run, reason, principal=principal, put_stop=True)

    def stop_all(self, principal: str, *, reason: str = "stopped") -> list[str]:
        if reason not in CLOSE_REASONS:
            raise ValueError(f"close_reason {reason!r}")
        out = []
        for op_id in list(self._runs):
            try:
                self.stop(op_id, principal, reason=reason)
                out.append(op_id)
            except WriteRefused:
                pass
        return out

    def _finish(self, run: OpRun, reason: str, *, principal: str, put_stop: bool, obs: Obs | None = None,
                detail: str | None = None) -> dict[str, str]:
        """Immediate stop + restore (no staleness predicate: we were streaming until just now). What the op does is
        `lifecycle.decide(state, ONE observation, refused)`; nothing here decides on its own. `obs`: the observation
        already taken by the read that ended the op (the supervisor's); otherwise this reads once."""
        marks = self._stop_marks(run.op_id)
        with run.lock, self._cleanup_attempt(run.op_id, (reason, principal)), self.w.lock:
            marks.stamp("locks_held")
            if run.op_id in self.retrying:
                # Append/fsync can succeed before projection fails. Replay before any bridge IO or new transition.
                with self.w.lock:
                    self.v2.store.roll_forward(self.v2.journal)
                    durable = self.v2.store.op(run.op_id)
                    if durable is not None:
                        run.state = durable["state"]
                if run.state == "closed":
                    self._runs.pop(run.op_id, None)
                    self._clear_retry(run.op_id)
                    return {}
            if run.state == "closed":
                return {}
            run.stop_evt.set()
            # `reconnecting` already stopped streaming; a manual change since then is judged by
            disconnected = run.cleanup_disconnected or run.state == "reconnecting" or run.reconnects > 0
            if obs is None:
                obs = self._observe(run.config_id, run.lights)
            # the bridge already shows ours inactive while we believed we were streaming (sends failed
            # until T_bridge, no reconnect yet). The stream ended at an unknown moment after last_successful_send_at:
            # deferred + fail closed, exactly as a disconnected run, whatever the reconnect counter says.
            inactive_at = self._now() if obs in (Obs.ours_inactive, Obs.foreign_elsewhere) else None
            if run.state == "running" and inactive_at is not None and (
                    run.last_successful_send_at is None or run.last_successful_send_at <= inactive_at):
                disconnected = True
            run.cleanup_disconnected = disconnected
            delayed = disconnected or run.state in ("stopping", "reconciling") or run.op_id in self.retrying
            if run.stopped_at is None:
                run.stopped_at = self._now()
            if run.transport is not None:
                run.transport.close()
                run.transport = None
            self._stream_ended.discard(run.op_id)  # confirmed again by THIS attempt or not at all
            act = decide(run.state, obs)
            if act is Action.retry:  # cell 2: nothing written; the op stays open (the stop check and `stop --all` say so)
                self._note_unreadable(run.op_id, (reason, principal))
                return {}
            if act is Action.preempt:
                return self._preempted(run)
            if act is Action.close:  # never activated: nothing of ours to stop or restore
                self._log(HostKind.effect_closed, {"op_id": run.op_id, "close_reason": "recovered", "restore": {}})
                run.state = "closed"
                self._runs.pop(run.op_id, None)
                self._clear_retry(run.op_id)
                return {}
            if run.state != "stopping":  # the last frame is what a deferred restore may find (staleness)
                self._state(run, "stopping", last_commanded=_commanded(run.last_frame),
                            cleanup_reason=reason, cleanup_principal=principal, cleanup_disconnected=disconnected)
            if act is Action.stop_restore and put_stop:
                try:
                    self._action(run, "stop", principal)  # the v2 writer re-judges the streamer at write time
                    marks.stamp("stop_put_ack")
                except Exception as e:  # noqa: BLE001  the bridge ends the stream itself after T_bridge
                    if self._refused(e) and decide(run.state, obs, refused=True) is Action.preempt:
                        return self._preempted(run)
                    log.warning("effect %s stop PUT failed: %s", run.op_id, type(e).__name__)
                    if decide(run.state, self._confirm_stopped(run.op_id, run.config_id, run.lights)) is Action.preempt:
                        return self._preempted(run)
            self._stream_ended.add(run.op_id)  # stop acked, confirmed inactive, or never ours active (Action.restore)
            self._boundary("after_stop_put")
            try:
                results = self._restore(run.op_id, run.lights, run.pre,
                                        deferred=(run.last_successful_send_at or run.stopped_at,
                                                  _commanded(run.last_frame)) if delayed else None,
                                        principal=principal, effect=run.spec if delayed else None,
                                        config_id=run.config_id, marks=marks, fail_closed=delayed and disconnected)
            except _TakenOver:
                return self._preempted(run)
            self._close_restored(run.op_id, reason, results, {"frames_sent": run.frames_sent,
                                                              "send_errors": run.send_errors,
                                                              **({"detail": detail} if detail else {})}, principal)
            marks.stamp("closed")
            run.state = "closed"
            self._runs.pop(run.op_id, None)
            self._clear_retry(run.op_id)
        return results

    def _stop_marks(self, op_id: str) -> _Marks:
        """ stage timings of the latest cleanup of `op_id` (seconds since it was entered; in memory and logged,
        never journaled), kept for the last 16 ops."""
        m = _Marks(self._mono, self._now())
        self.stop_stages[op_id] = m.doc
        while len(self.stop_stages) > 16:
            self.stop_stages.pop(next(iter(self.stop_stages)))
        return m

    def _close_restored(self, op_id: str, reason: str, results: Mapping[str, str], extra: Mapping[str, Any],
                        principal: str) -> None:
        """The op's last record after a completed restore pass. the restore OBLIGATION is sticky, the
        OP is not. Every light still failed (unacked) gets a durable `restore_obligation` first, then the op closes
        with close_reason `failed` (build 1's value) and `restore_outcome: restore_failed`. A death between the two
        leaves the op open with its failure, and the next cleanup writes the obligation again (idempotent by id)."""
        from hue_bridge_ui.stream.service import append_obligation, durable_restore_failures
        failed = sorted((lid for op, lid in durable_restore_failures(self) if op == op_id), key=int)
        if failed:
            op = self.v2.store.op(op_id) or {}
            pre = op.get("pre_images") or {}
            for lid in failed:
                append_obligation(self, {"event": "opened", "op_id": op_id, "light": lid, "pre_image": pre.get(lid),
                                         "readback": self._last_readback(op_id, lid), "principal": principal,
                                         "outcome": "unknown_owner" if lid in op.get("unknown_owner", ()) else
                                         "failed", "source": "unknown" if lid in op.get("unknown_owner", ()) else
                                         "pre_image"})
        self._log(HostKind.effect_closed, {"op_id": op_id, "close_reason": "failed" if failed else reason,
                                            "restore": dict(results), **extra,
                                            **({"restore_outcome": RESTORE_FAILED, "obligations": failed}
                                               if failed else {})})

    def _last_readback(self, op_id: str, light: str) -> Any:
        rb = None
        for rec in self.v2.journal.records():
            if rec.kind is HostKind.effect_restore and rec.payload.get("op_id") == op_id \
                    and rec.payload.get("light") == light:
                rb = rec.payload.get("readback")
        return rb

    def sequence_activations(self, op_ids: Sequence[str]) -> dict[str, int]:
        activations: dict[str, list[int]] = {oid: [] for oid in op_ids}
        for rec in self.v2.journal.records():
            if rec.kind is HostKind.effect_intent and rec.payload.get("op_id") in activations:
                activations[rec.payload["op_id"]].append(rec.seq)
        if any(len(seqs) != 1 for seqs in activations.values()):
            raise WriteRefused(Code.DIVERGED, "sequence_activation_order", self.bridge_id)
        return {oid: seqs[0] for oid, seqs in activations.items()}

    def sequence_restore_blocked(self, op_id: str, light: str) -> bool:
        """Unwind a light only after every newer snapshot's work/debt is settled, including after reopen."""
        from hue_bridge_ui.stream.service import durable_restore_failures
        pending = {oid for oid, lid in durable_restore_failures(self) if lid == light}
        pending.update(op["op_id"] for op in self.v2.store.open_ops(self.bridge_id)
                       if light in op["lights"] and op.get("restore", {}).get(light) not in ("ok", "skipped_stale"))
        pending.discard(op_id)
        pending = {oid for oid in pending if (self.v2.store.op(oid) or {}).get("residency") == "bridge"}
        order = self.sequence_activations([op_id, *pending])
        return any(order[oid] > order[op_id] for oid in pending)

    def restoration_debts(self) -> list[dict[str, Any]]:
        from hue_bridge_ui.stream.service import restore_obligations
        return restore_obligations(self)

    def restore_obligation(self, op_id: str, light: str, principal: str) -> dict[str, Any]:
        """In-server retry of ONE open obligation: restore the pre-image, settle, read back, one
        retry. `ok` resolves it durably; otherwise it stays outstanding with the new readback. Refused while an op
        drives the light or when there is no such obligation."""
        from hue_bridge_ui.stream.service import append_obligation, restore_obligations
        with self._lock, self.w.lock:
            obl = next((o for o in restore_obligations(self) if o["op_id"] == op_id and o["light"] == light), None)
            if obl is None or not isinstance(obl.get("pre_image"), Mapping):
                raise WriteRefused(Code.MISSING, "not_restorable", f"{op_id}-{light}")

            def allowed() -> bool:
                if (self.v2.store.op(op_id) or {}).get("residency") == "bridge":
                    if self.sequence_restore_blocked(op_id, light):
                        return False
                    # Closed op stores do not see helpers restarted by a switch. Retry (including
                    # the generic Obligations door) must re-read every receipted helper on this bridge.
                    # only installs still in `created`; a reverted receipt's helper is gone, not running.
                    for _, addr in installed_helpers(self.w.store, self.bridge_id):
                        helper = self.w._read(addr.resource)
                        if helper is None or helper_running(helper):
                            return False
                return light not in self.v2.store.live_lights(self.bridge_id) and \
                    not any(light in r.lights for r in self._runs.values())
            if not allowed():
                raise WriteRefused(Code.HOST_OP_ACTIVE, "host_op_active", light)
            pre = dict(obl["pre_image"])
            op_doc = self.v2.store.op(op_id) or {}
            cid = op_doc.get("config_id") if isinstance(op_doc.get("config_id"), str) else None

            def not_taken() -> None:  # a cleanup write, same not-taken predicate as _check_not_taken
                obs = self._observe(cid, (light,))
                if obs not in (Obs.ours_inactive, Obs.foreign_elsewhere):
                    raise WriteRefused(Code.SLOT_BUSY, "restore_not_safe", f"{light} ({obs.value})")
            handle = mint(self.w, op_id, (light,), allowed)
            rb: Mapping[str, Any] = {}
            ok = False
            try:
                for attempt in range(2):
                    live = self._light(light).get("state") or {}
                    if act_refusal("restore_put", light_state=live) is not None:  # no write
                        rb = live
                        break
                    not_taken()  # last read before the PUT, after reachable validation
                    err = handle.write_many({light: restore_state(pre)}).get(light)
                    if err is not None:
                        log.warning("obligation %s-%s restore write: %s", op_id, light, type(err).__name__)
                    self._sleep(self._settle if attempt == 0 else self._retry)
                    ok, rb = self._verified_now(cid, light, pre)  # light + holder, before `restored`
                    if ok:
                        break
            finally:
                handle.release()
            append_obligation(self, {"event": "restored" if ok else "retry_failed", "op_id": op_id, "light": light,
                                     "readback": light_signature(rb), "principal": principal})
        return {"op_id": op_id, "light": light, "result": "ok" if ok else "failed", "readback": light_signature(rb)}

    def _confirm_stopped(self, op_id: str, cid: str | None, lights: Sequence[str]) -> Obs:
        """our stop PUT failed. Read the configuration back until the stream is seen inactive (bounded);
        restoring while ours still streams lets the bridge commit our last frame over the restore later. Still active
        (or unreadable) at the bound -> `CleanupDeferred`: nothing restored, the op stays open and is retried."""
        deadline = self._mono() + self._stop_confirm_s
        while True:
            obs = self._observe(cid, lights)
            if obs in (Obs.ours_inactive, Obs.foreign_elsewhere, Obs.foreign_ours):
                return obs
            if self._mono() >= deadline:
                raise CleanupDeferred(f"{op_id}: stream not confirmed inactive after a failed stop ({obs.value})")
            self._sleep(STOP_CONFIRM_STEP_S)

    def _check_not_taken(self, op_id: str, cid: str | None, lights: Sequence[str], marks: _Marks | None = None) -> None:
        """immediately before each restore write. Another app on our lights -> `_TakenOver` (closed
        `preempted`, nothing written); anything we cannot prove safe (ours active again, unreadable) defers."""
        obs = self._observe(cid, lights)
        if obs is Obs.foreign_ours:
            raise _TakenOver(op_id)
        if obs not in (Obs.ours_inactive, Obs.foreign_elsewhere):
            self._stream_ended.discard(op_id)  # ours active again (or unknown): the interlock returns
            raise CleanupDeferred(f"{op_id}: restore not safe yet ({obs.value})")
        if marks is not None:
            marks.stamp("inactive_observed", once=True)

    def _verified_now(self, cid: str | None, light: str, pre: Mapping[str, Any],
                      gamut: Any = None) -> tuple[bool, dict[str, Any]]:
        """THE recheck before any `verified: ok` / `restored` record. Re-read the light NOW
        (reachable, pre-image signature) and then the holder on a fresh configuration read: our light must not be in
        another app's active stream (`lifecycle.observe` ours_inactive / foreign_elsewhere). REST keeps showing the
        pre-image while a foreign stream drives the output, so a matching readback alone proves nothing. A failed read
        propagates (never a verification)."""
        body = self._light(light)
        rb = dict(body.get("state") or {})
        if act_refusal("verified_ok", light_state=rb) is not None or not signature_matches(
                pre, rb, gamut if gamut is not None else _gamut_of(body).get("gamut")):
            return False, rb
        return self._observe(cid, (light,)) in (Obs.ours_inactive, Obs.foreign_elsewhere), rb

    def _journal_restore(self, op_id: str, light: str, principal: str, rec: Mapping[str, Any], *, cid: str | None,
                         pre: Mapping[str, Any], gamut: Any = None, soft: bool = False) -> dict[str, Any]:
        """Every `effect_restore` record goes through here (the AST contract tests/contracts pins it). An `ok` is
        journaled only after `_verified_now` passed on this light immediately before; otherwise the record is `failed`,
        verified false. `soft` (an exception path): a failing re-read downgrades instead of raising."""
        out = dict(rec)
        if out.get("result") == "ok":
            try:
                ok, rb = self._verified_now(cid, light, pre, gamut)
            except Exception:
                if not soft:
                    raise
                ok, rb = False, None
            if rb is not None:
                out["readback"] = light_signature(rb)
            if not ok:
                out["result"], out["verified"] = "failed", False
        self._log(HostKind.effect_restore, {"op_id": op_id, "light": light, "principal": principal, **out})
        return out

    def _restore(self, op_id: str, lights: Sequence[str], pre: Mapping[str, Mapping[str, Any]],
                 *, deferred: tuple[float, Mapping[str, Mapping[str, Any]]] | None,
                 principal: str = "system:supervisor",
                 effect: Candle | PaletteCycle | None = None, config_id: str | None = None,
                 marks: _Marks | None = None, fail_closed: bool = False) -> dict[str, str]:
        """restore_state(pre) through the op's RestoreHandle for every light at once, ONE settle, readback each,
        one retry for those not back (readback within 5 s, retry at +2 s; measured 7.6-8.2 s when each
        light settled in turn). `deferred` = (closed_at, last_commanded per light): staleness applies first.
        Each light's `effect_restore` record is journaled once its outcome is known, in light order.
        `fail_closed` (a run that disconnected): a deferred light matching neither its pre-image nor a frame we
        sent is never written; it closes `failed` (verified: false, build 1's record kind) with outcome
        `unknown_owner`, an open obligation, instead of `skipped_stale`. Every record names its `source`."""
        def allowed() -> bool:  # only while the op is stopping or reconciling
            op = self.v2.store.op(op_id)
            return op is not None and op["state"] in ("stopping", "reconciling")
        handle = mint(self.w, op_id, tuple(lights), allowed)
        from hue_bridge_ui.stream.service import durable_restore_failures
        with self.w.lock:
            durable = self.v2.store.op(op_id)
            unacked = {lid for failed_op, lid in durable_restore_failures(self) if failed_op == op_id}
            completed = {lid for lid, result in (durable or {}).get("restore", {}).items()
                         if restore_terminal(result, acked=lid not in unacked)}
        todo = [x for x in lights if x not in completed]

        def unmatched(rb: Mapping[str, Any]) -> dict[str, Any]:
            if fail_closed:
                return {"write": None, "readback": light_signature(rb), "result": "failed", "verified": False,
                        "outcome": "unknown_owner", "source": "unknown"}
            return {"write": None, "readback": light_signature(rb), "result": "skipped_stale"}
        recs: dict[str, dict[str, Any]] = {}
        gamuts: dict[str, Any] = {}
        attempted: set[str] = set()
        verified: set[str] = set()
        # Existing lock order: engine._lock -> run.lock -> writer.lock. start acquires its
        # new, unpublished run.lock under writer.lock; no competing cleanup can reach that run yet.
        # Batch workers send locked=True and never acquire writer.lock themselves.
        try:
            with self.w.lock:
                for lid in todo:
                    light = self._light(lid)
                    gamuts[lid] = _gamut_of(light).get("gamut")
                    rb = light.get("state") or {}
                    if deferred is not None:
                        closed_at, last = deferred
                        # bridge REST does not follow frames, so a streamed light reads its pre-stream
                        # state. Safe = still at the pre-image or at our last command, closed <= 15 min ago.
                        cands = [pre[lid]] + ([last[lid]] if lid in last else [])
                        # ... or a frame of this op's own effect, which the bridge commits when it drops the stream
                        ours = effect is not None and is_effect_frame(effect, rb, gamuts[lid]) and \
                            restore_is_safe(rb, rb, closed_at, self._now())
                        if not ours and not any(restore_is_safe(rb, c, closed_at, self._now(), gamuts[lid])
                                                for c in cands):
                            recs[lid] = unmatched(rb)
                            continue
                    src = "pre_image" if deferred is not None and restore_is_safe(
                        rb, pre[lid], deferred[0], self._now(), gamuts[lid]) else "stream_frame"
                    recs[lid] = {"write": restore_state(pre[lid]), "readback": None, "result": "failed",
                                 "source": src}
                pending = [x for x in todo if recs[x]["write"] is not None]
                for attempt in range(2):
                    if attempt and deferred is not None:
                        closed_at, last = deferred
                        for lid in list(pending):
                            rb = self._light(lid).get("state") or {}
                            cands = [pre[lid]] + ([last[lid]] if lid in last else [])
                            retry_ours = effect is not None and is_effect_frame(effect, rb, gamuts[lid]) and \
                                restore_is_safe(rb, rb, closed_at, self._now())
                            if not (retry_ours or any(restore_is_safe(rb, c, closed_at, self._now(), gamuts[lid])
                                                for c in cands)):
                                # this invocation already wrote this light (attempt 0), and a
                                # mixed PUT can leave a hybrid. Staleness suppresses a FURTHER write; the
                                # verdict stays `failed` (only a never-written light is `skipped_stale`); the op
                                # closes with it as a restore obligation.
                                recs[lid]["readback"] = light_signature(rb)
                                recs[lid]["result"] = "failed"
                                pending.remove(lid)
                    for lid in pending:  # the attempt is durable BEFORE the batch is sent; a kill
                        # before its result leaves a sticky unverified `failed` (build 1's record kind)
                        self._journal_restore(op_id, lid, principal, {
                            "write": recs[lid]["write"], "pre_image": dict(pre[lid]), "readback": None,
                            "result": "failed", "verified": False, "source": recs[lid].get("source", "unknown"),
                            "phase": "attempt", "attempt": attempt}, cid=config_id, pre=pre[lid])
                    # INVARIANT: every light about to be written is re-read here, after the attempt records and
                    # before the holder check and the PUT. Unreachable -> no write, a sticky failure;
                    # a deferred light must also still pass staleness (fsyncs can outlast a manual write)
                    for lid in list(pending):
                        rb = self._light(lid).get("state") or {}
                        unsent = lid not in attempted and lid not in unacked
                        if act_refusal("restore_put", light_state=rb) is not None:
                            recs[lid] = {"write": None, "readback": light_signature(rb), "result": "failed",
                                         "verified": False, "source": "unknown", "detail": "light_unreachable"}
                            self._journal_restore(op_id, lid, principal, recs[lid], cid=config_id, pre=pre[lid])
                            pending.remove(lid)
                            continue
                        if deferred is not None:
                            closed_at, last = deferred
                            cands = [pre[lid]] + ([last[lid]] if lid in last else [])
                            ours = effect is not None and is_effect_frame(effect, rb, gamuts[lid]) and \
                                restore_is_safe(rb, rb, closed_at, self._now())
                            if not (ours or any(restore_is_safe(rb, c, closed_at, self._now(), gamuts[lid])
                                                for c in cands)):
                                recs[lid] = unmatched(rb) if unsent else {
                                    "write": None, "readback": light_signature(rb), "result": "failed",
                                    "source": "unknown"}
                                self._journal_restore(op_id, lid, principal, {**recs[lid], "cancelled_unsent": unsent},
                                                      cid=config_id, pre=pre[lid])
                                pending.remove(lid)
                    if pending:  # the holder is re-read AFTER the attempt records, right before the PUTs
                        # and after the validation GETs above, nothing between it and the send
                        try:
                            self._check_not_taken(op_id, config_id, lights, marks)
                        except _TakenOver:
                            for lid in pending:
                                if lid not in attempted and lid not in unacked:
                                    self._journal_restore(op_id, lid, principal, {
                                        "result": "preempted_not_restored", "cancelled_unsent": True, "write": None,
                                        "readback": None, "source": "unknown"}, cid=config_id, pre=pre[lid])
                            raise
                    attempted.update(pending)
                    if marks is not None:
                        handle.on_ack = lambda x, a=attempt: marks.stamp(f"restore_put_ack.{a}.{x}")
                    errs = handle.write_many({lid: recs[lid]["write"] for lid in pending}) if pending else {}
                    for lid, e in errs.items():
                        if e is not None:  # a refused/failed write is judged by the readback
                            log.warning("restore %s light %s: %s", op_id, lid, type(e).__name__)
                    if not pending:
                        break
                    self._sleep(self._settle if attempt == 0 else self._retry)
                    for lid in pending:
                        rb = self._light(lid).get("state") or {}
                        recs[lid]["readback"] = light_signature(rb)
                        if signature_matches(pre[lid], rb, gamuts[lid]) and act_refusal("verified_ok", light_state=rb) is None:
                            recs[lid]["result"] = "ok"
                            if marks is not None:
                                marks.stamp(f"readback_match.{lid}")
                    pending = [x for x in pending if recs[x]["result"] != "ok"]
                for n, lid in enumerate(todo):
                    if n == 1:
                        self._boundary("restore_1")
                    # Earlier light records fsync before this one: cached success is not live verification; an
                    # `ok` is re-read (light + holder) by `_journal_restore` immediately before it is written
                    recs[lid] = self._journal_restore(op_id, lid, principal, recs[lid], cid=config_id, pre=pre[lid],
                                                      gamut=gamuts[lid])
                    if recs[lid]["result"] == "ok":
                        verified.add(lid)
        except Exception:
            for lid in todo:
                # verification never completed; reconcile must not treat it settled. a light
                # in `verified` already has its durable `ok`; only unfinished lights get the fallback `failed` record
                if lid in attempted and lid not in verified:
                    self._journal_restore(op_id, lid, principal, {**recs[lid], "result": "failed", "verified": False},
                                          cid=config_id, pre=pre[lid])
            raise
        finally:
            handle.release()
        results = {lid: str(recs[lid]["result"]) for lid in todo}
        failed = [x for x, r in results.items() if r == "failed"]
        if failed:
            self.restore_failures += [(op_id, x) for x in failed]
            self._notify("restore_failed", f"{op_id}: {','.join(failed)}")
        return results

    # ------------------------------------------------------------------ crash recovery
    def reconcile(self, only: set[str] | None = None) -> list[str]:
        """Startup (the caller holds the journal's single-instance lock): close every op a previous process
        left open. Activated -> stop PUT if ours still streams, deferred restore, `interrupted`; never
        activated -> no write at all, `recovered`. An unreadable bridge leaves the op open for `retry_pending`
        (cell 2), which calls this again with `only`. An op this process is running is never reconciled."""
        done = []
        with self.w.lock:
            self.v2.store.roll_forward(self.v2.journal)
            for retry_id in list(self.retrying):
                durable = self.v2.store.op(retry_id)
                if durable is not None and durable["state"] == "closed" and retry_id not in self._runs:
                    self._clear_retry(retry_id)
        last_at: dict[str, float] = {}
        last: dict[str, dict[str, Any]] = {}
        cleanup: dict[str, tuple[str, str]] = {}
        recovering: set[str] = set()  # cleanup records must never refresh the last-streamed staleness window
        disconnected: set[str] = set()  # a reconnect remains relevant after process death or later sends
        for rec in self.v2.journal.records():
            op_id = rec.payload.get("op_id")
            if isinstance(op_id, str):
                if rec.kind is HostKind.effect_state and (
                        rec.payload.get("state") == "reconnecting" or rec.payload.get("cleanup_disconnected") is True):
                    disconnected.add(op_id)
                if rec.kind is HostKind.effect_state and rec.payload.get("state") in ("stopping", "reconciling"):
                    if rec.payload.get("state") == "stopping":
                        cleanup[op_id] = (str(rec.payload.get("cleanup_reason", "interrupted")),
                                          str(rec.payload.get("cleanup_principal", "system:reconciler")))
                    recovering.add(op_id)
                if op_id not in recovering and isinstance(rec.payload.get("at"), (int, float)):
                    last_at[op_id] = float(rec.payload["at"])  # when the effect last did anything (window)
                if rec.kind is HostKind.effect_state and isinstance(rec.payload.get("last_commanded"), dict):
                    last[op_id] = rec.payload["last_commanded"]
        for op in self.v2.store.open_ops(self.bridge_id):
            if op.get("residency") != "host":
                continue
            op_id = str(op["op_id"])
            if op_id in self._runs or (only is not None and op_id not in only):
                continue
            try:
                with self._cleanup_attempt(op_id, cleanup.get(op_id)):
                    was = op["state"]
                    lights = [str(x) for x in op["lights"]]
                    pre = {str(k): v for k, v in op["pre_images"].items()}
                    cid = op.get("config_id") if isinstance(op.get("config_id"), str) else None
                    self._stream_ended.discard(op_id)
                    obs = self._observe(cid, lights)
                    act = decide(was, obs)
                    if act is Action.retry:  # cell 2: nothing written, the op stays open
                        self._note_unreadable(op_id, None)
                        continue
                    if act is Action.preempt:
                        self._close_preempted(op_id, was, lights, None)
                        self._clear_retry(op_id)
                        done.append(op_id)
                        continue
                    if act is Action.close:  # never activated: no write at all, readback only (the
                        # intent is closed by ONE record, never first turned into a recovery state replay reads as
                        # activated; the readbacks ride in that record)
                        results: dict[str, str] = {}
                        readbacks: dict[str, dict[str, Any]] = {}
                        for lid in lights:
                            rb = self._light(lid).get("state") or {}
                            readbacks[lid] = light_signature(rb)
                            results[lid] = "ok" if signature_matches(pre[lid], rb) else "skipped_stale"
                        self._log(HostKind.effect_closed, {"op_id": op_id, "close_reason": "recovered", "restore": results,
                                                            "readbacks": readbacks})
                        self._clear_retry(op_id)
                        done.append(op_id)
                        continue
                    if was == "running" and obs in (Obs.ours_inactive, Obs.foreign_elsewhere):
                        disconnected.add(op_id)
                    if was != "reconciling":
                        self._state(op_id, "reconciling", cleanup_disconnected=op_id in disconnected)
                    if act is Action.stop_restore and cid is not None:
                        try:
                            self.v2.execute(Plan(self.bridge_id, "fx:stop", (Op(OpKind.modify, Address(CFG, cid),
                                                                                 {"action": "stop"},
                                                                                 expect_tag=op.get("config_tag")),)),
                                            principal="system:reconciler")
                        except Exception as e:  # noqa: BLE001  the bridge ends an unfed stream itself (T_bridge)
                            if self._refused(e) and decide("reconciling", obs, refused=True) is Action.preempt:
                                self._close_preempted(op_id, "reconciling", lights, None)
                                self._clear_retry(op_id)
                                done.append(op_id)
                                continue
                            log.warning("reconcile %s stop PUT failed: %s", op_id, type(e).__name__)
                            if decide("reconciling", self._confirm_stopped(op_id, cid, lights)) is Action.preempt:
                                self._close_preempted(op_id, "reconciling", lights, None)
                                self._clear_retry(op_id)
                                done.append(op_id)
                                continue
                    self._stream_ended.add(op_id)
                    closed_at = last_at.get(op_id, self._now())
                    ck = self._checkpointed()
                    if ck is not None and ck[0] == op_id:
                        closed_at = ck[1]  # only a successful send proves recent streaming
                    try:
                        effect: Candle | PaletteCycle | None = spec_of(op["spec"])
                    except Exception:  # noqa: BLE001  an unreadable spec recognises nothing: pre/last only
                        effect = None
                    try:
                        results = self._restore(op_id, lights, pre, deferred=(closed_at, last.get(op_id, {})),
                                                principal="system:reconciler",
                                                effect=effect, config_id=cid, fail_closed=op_id in disconnected or (
                                                    was == "running" and obs in (Obs.ours_inactive, Obs.foreign_elsewhere)))
                    except _TakenOver:
                        self._close_preempted(op_id, "reconciling", lights, None)
                        self._clear_retry(op_id)
                        done.append(op_id)
                        continue
                    self._close_restored(op_id, "interrupted", results, {}, "system:reconciler")
                    self._clear_retry(op_id)
                    self._notify("effect_interrupted", op_id)
                    done.append(op_id)
            except Exception:  # queued and surfaced by the shared cleanup exit
                continue
        return done

    # ------------------------------------------------------------------ views
    def running(self) -> list[dict[str, Any]]:
        return [{"op_id": r.op_id, "state": r.state, "lights": list(r.lights), "reconnects": r.reconnects,
                 "frames_sent": r.frames_sent, "spec": effect_to_json(r.spec), "timings": self._stages(r)}
                for r in self._runs.values()]

    def live_states(self) -> frozenset[str]:
        return LIVE_STATES


class _Marks:
    """Stage -> seconds since entry (evidence: the stop PUT ack, inactive observed, each light's restore
    PUT ack per attempt, each readback match)."""

    def __init__(self, mono: Callable[[], float], wall: float) -> None:
        self._mono, self._t0 = mono, mono()
        self.doc: dict[str, Any] = {"entry_wall": round(wall, 3), "stages": {}}

    def stamp(self, stage: str, *, once: bool = False) -> None:
        if once and stage in self.doc["stages"]:
            return
        self.doc["stages"][stage] = round(self._mono() - self._t0, 3)


def _commanded(f: Mapping[str, tuple[float, float, float]]) -> dict[str, dict[str, Any]]:
    """The last frame as v1 light state (what the light shows if the bridge reports streamed colour)."""
    return {lid: {"on": True, "bri": max(1, min(254, round(b))), "colormode": "xy", "xy": [round(x, 4), round(y, 4)]}
            for lid, (x, y, b) in f.items()}


def spec_of(doc: Mapping[str, Any]) -> Candle | PaletteCycle:
    s = effect_from_json(doc)
    if not isinstance(s, (Candle, PaletteCycle)):
        raise WriteRefused(Code.SHAPE, "not_a_host_effect", type(s).__name__)
    return s
