"""hue-bridge-ui-engine: the v1-shaped rules engine on Zigbee2MQTT.

One `Engine` object holds the store, the Z2M device mirror, the evaluator, the timers, the event
model and the ONE write door `apply_v1_write`. Every entry point (an HTTP request, an MQTT message
drained by `pump()`, a timer `tick()`) runs under `Engine.lock`, so evaluation is serialised exactly as
on the single evaluation thread: ordering = arrival order, no interleaving inside a rule chain.

Safety: `enabled` is the kill switch (`HUE_BRIDGE_UI_ENGINE`, unset = off). `gate()` is the transport
gate: MQTT connected AND Z2M `online` AND not overloaded AND the baseline window closed. While the
gate is shut nothing is evaluated, no timer fires, the publisher refuses, and every actuating or
CLIP-state write is type 901.
"""

from __future__ import annotations

import collections
import hashlib
import json
import logging
import random
import threading
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from hue_bridge_ui.core.bridges import ENGINE_API_VERSION
from hue_bridge_ui.engine.clock import Clock, SystemClock
from hue_bridge_ui.engine.daylight import DAYLIGHT_BODY, DaylightConfig, is_daylight
from hue_bridge_ui.engine.devices import (
    ACTIONS,
    ALERTS,
    IGNORED_ACTIONS,
    ROTARY_DURATION_MS,
    ROTARY_MODELS,
    Device,
    light_body,
    lightlevel_from,
    parse_devices,
    rotary_of,
    set_body,
    state_from_z2m,
)
from hue_bridge_ui.engine.fires import FireLog
from hue_bridge_ui.engine.keys import KeyStore, Principal
from hue_bridge_ui.engine.mqtt import DEFAULT_BASE, Message, Publisher, Transport, ieee_topic
from hue_bridge_ui.engine.rules import OPERATORS, Attr, as_str, attr_of, in_window, pt_seconds
from hue_bridge_ui.engine.store import Store
from hue_bridge_ui.engine.timers import command_path, command_principal, timer_of

__all__ = ["API_VERSION", "ECHO_DEADLINE_S", "Engine", "EngineConfig", "LATE_GRACE_S", "LIMITS", "StartRefused",
           "V1Error", "kill_switch"]

API_VERSION = ENGINE_API_VERSION
LATE_GRACE_S = 30.0  # fire a countdown that came due <= 30 s ago, drop older
TICK_SLACK_S = 2.0  # a timer seen this late by a normal tick is on time, whatever the grace
ECHO_DEADLINE_S = 3.0  # to be replaced by a measured p99 x 2
BASELINE_GET_AFTER_S = 5.0
BASELINE_WINDOW_S = 10.0
QUEUE_MAX = 1000
DUP_WINDOW_S = 2.0
MAX_DEPTH = 64
HUE_BRIDGE_GROUPS = 64  # one Hue bridge's group table (group 0 not counted)
MERGED_BRIDGES = 4  # the target merges the house's four bridges (hue_bridge_ui.importer.stage)
# each bridge keeps its own groups plus its synthesized "all of this bridge's lights" group, and the engine its own 0
GROUP_LIMIT = MERGED_BRIDGES * (HUE_BRIDGE_GROUPS + 1) + 1
LIMITS = {"rules": 2000, "sensors": 1000, "scenes": 1000, "schedules": 500, "resourcelinks": 500,
          "conditions": 12000, "actions": 8000, "lights": 100, "groups": GROUP_LIMIT}
CLIP_TYPES = frozenset({"CLIPGenericStatus", "CLIPGenericFlag", "CLIPSwitch", "CLIPPresence", "CLIPLightLevel"})
_LIGHT_KEYS = frozenset({"on", "bri", "ct", "xy", "hue", "sat", "bri_inc", "ct_inc", "transitiontime", "alert"})
_GROUP_ACTION_KEYS = _LIGHT_KEYS | {"scene"}
_ACTION_METHODS = frozenset({"PUT", "POST", "DELETE"})  # a rule action's HTTP verb (v1)
_DEFAULT_ACTION_METHOD = "PUT"

log = logging.getLogger("hue_bridge_ui.engine")


class StartRefused(RuntimeError):
    """A fail-closed start (docs/runbooks/engine-start-refusals.md)."""


class V1Error(Exception):
    def __init__(self, type_: int, address: str, description: str) -> None:
        super().__init__(f"{type_} {address}: {description}")
        self.type = type_
        self.address = address
        self.description = description

    def envelope(self) -> list[dict[str, Any]]:
        return [{"error": {"type": self.type, "address": self.address, "description": self.description}}]


def kill_switch(env: Mapping[str, str]) -> bool:
    """`HUE_BRIDGE_UI_ENGINE` in {off, on}; unset = off; anything else refuses to start."""
    v = env.get("HUE_BRIDGE_UI_ENGINE")
    if v is None or v == "off":
        return False
    if v == "on":
        return True
    raise StartRefused(f"HUE_BRIDGE_UI_ENGINE={v!r}: must be 'on' or 'off'")


@dataclass
class EngineConfig:
    bridge_id: str
    name: str = "Zig"
    base: str = DEFAULT_BASE
    enabled: bool = False
    late_grace_s: float = LATE_GRACE_S
    light_ids: Mapping[str, str] = field(default_factory=dict)  # ieee -> carried-over v1 light id
    group_ids: Mapping[str, str] = field(default_factory=dict)  # str(Z2M group id) -> carried-over v1 group id
    zigbeechannel: int = 0
    daylight: DaylightConfig | None = None  # None: no Daylight sensor


def _akey(a: Attr) -> str:
    return "/".join(a)


def _now_str(lt: datetime) -> str:
    return lt.strftime("%Y-%m-%dT%H:%M:%S")


def _addr(path: str) -> str:
    return "/" + path.strip("/")


class Engine:
    def __init__(self, cfg: EngineConfig, *, state_dir: Path | None, clock: Clock | None = None,
                 transport: Transport | None = None, keys: KeyStore | None = None,
                 alert: Callable[[str, str], None] | None = None, rng: random.Random | None = None) -> None:
        self.cfg = cfg
        self.state_dir = state_dir
        self.config_refused: str | None = None  # Z2M settings mismatch (bridge/info): the gate stays shut
        self.bridge_id = cfg.bridge_id.upper()
        self.enabled = cfg.enabled
        self.clock: Clock = clock or SystemClock()
        self.keys: KeyStore
        if keys is not None:
            self.keys = keys
        elif state_dir is not None:
            self.keys = KeyStore(state_dir / "engine-keys.json")
        else:
            self.keys = _MemKeys()
        self.store = Store(state_dir)
        self.fires = FireLog(None if state_dir is None else state_dir / "fires" / "fires.jsonl")
        self.alerts: list[tuple[str, str]] = []
        self._alert_hook = alert
        self.rng = rng or random.Random(0)
        self.lock = threading.RLock()
        self.counters: collections.Counter[str] = collections.Counter()
        self.evaluated = 0  # rules evaluated (the index test reads it)
        # runtime state (rebuilt from the store)
        self.devices: dict[str, Device] = {}
        # `changed_at`/`ddx_done` run on the monotonic clock and are journaled as wall-clock times (the
        # restart rule re-derives every countdown from them)
        off = self.clock.wall() - self.clock.monotonic()
        self.changed_at: dict[str, float] = {k: float(v) - off for k, v in (self.store.meta.get("changed_at") or {}).items()}
        self.ddx_done: dict[str, float] = {k: float(v) - off for k, v in (self.store.meta.get("ddx_done") or {}).items()}
        self.suppressed: set[str] = set(self.store.meta.get("suppressed") or [])
        self.held: dict[str, Any] = dict(self.store.meta.get("held") or {})
        self.fired: list[tuple[float, str]] = []
        self.sse: collections.deque[dict[str, Any]] = collections.deque(maxlen=1000)
        # transport
        self.transport = transport
        self.mqtt_connected = False
        self.z2m_online = False
        self.overloaded = False
        self.window_open = False
        self.window_started = 0.0
        self.got_sent = False
        self.baselined: set[str] = set()
        self.rebase_levels: set[str] = set()
        # overdue-timer reconciliation: when the gate last opened (None: shut since), each light's
        # mirrored state before this connection's baseline, and the lights the baseline found changed by hand
        self._gate_open_since: float | None = None
        self._pre_baseline: dict[str, dict[str, Any]] = {}
        self._moved_unseen: set[str] = set()
        self._queue: collections.deque[Message] = collections.deque()
        self._qlock = threading.Lock()
        self._recent: dict[str, collections.deque[tuple[float, str]]] = {}
        # light id -> open expectations, oldest first: (deadline mono, the v1 fields that publish asked for)
        self.expect: dict[str, list[tuple[float, dict[str, Any]]]] = {}
        self._divergences: collections.deque[float] = collections.deque()
        self._last_progress = self.clock.monotonic()
        self._last_wall_mono = (self.clock.wall(), self.clock.monotonic())
        self._depth = 0
        self._index: dict[str, set[str]] | None = None
        self.last_created: str | None = None
        self.last_unsupported: list[str] = []  # fields the last write door call dropped (a plug's non-`on` keys)
        self.link_until = -1.0
        self._get_pending: set[str] = set()
        self._deferred_levels: dict[str, tuple[str, str, Any]] = {}  # sid -> (device ieee, field, value)
        self._rotary_last: dict[str, float] = {}  # tap dial ieee -> monotonic time of its last dial message
        self._groups_payload: Any = None
        self.store.on_abort.append(self._on_store_abort)
        self.publisher = Publisher(transport or _NullTransport(), base=cfg.base, allowed=self._publish_gate,
                                   is_light=lambda ieee: self._light_id(ieee) is not None, alert=self._alert)
        self._ensure_group0()
        self._daylight_seen: float | None = None  # wall time of the last daylight check (None: not since start)
        self._ensure_daylight()

    def _on_store_abort(self) -> None:
        """A transaction raised: the store reverted to its committed model; drop what was derived from the rest."""
        self._index = None
        self.suppressed = set(self.store.meta.get("suppressed") or [])
        self.held = dict(self.store.meta.get("held") or {})

    # ------------------------------------------------------------------ alerts / health
    def _alert(self, kind: str, detail: str) -> None:
        self.alerts.append((kind, detail))
        if kind == "PUBLISH_REFUSED":
            self.counters["publish_refused"] += 1
        if self._alert_hook is not None:
            self._alert_hook(kind, detail)

    def health(self) -> dict[str, Any]:
        stale = sorted(lid for lid in self.store.res["lights"] if lid not in self.baselined)
        stale += sorted(sid for sid in self.rebase_levels)
        return {"transport_up": self.gate() is None, "enabled": self.enabled, "overloaded": self.overloaded,
                "stale_devices": stale, **{k: self.counters[k] for k in (
                    "ingest_ignored", "ingest_unknown", "actuation_dropped", "mirror_divergence", "publish_refused",
                    "mqtt_dup_dropped", "retained_action", "lightlevel_from_lux")},
                "suppressed_rules": sorted(self.suppressed, key=int),
                "eval_last_progress_age_s": round(self.clock.monotonic() - self._last_progress, 3),
                "divergences": ["resourcelinks: no recycle cascade"]}

    # ------------------------------------------------------------------ gates
    def gate(self) -> str | None:
        """Why the transport gate is shut, or None."""
        if self.config_refused is not None:
            return "transport down"
        if not self.mqtt_connected:
            return "transport down"
        if not self.z2m_online:
            return "transport down"
        if self.overloaded:
            return "transport down"
        if self.window_open:
            return "transport down"
        return None

    def _publish_gate(self, verb: str) -> str | None:
        if not self.enabled:
            return "engine disabled"
        if verb == "get":
            return None if (self.mqtt_connected and self.z2m_online) else "transport down"
        return self.gate()

    # ------------------------------------------------------------------ resources
    @property
    def res(self) -> dict[str, dict[str, dict[str, Any]]]:
        return self.store.res

    def _ensure_group0(self) -> None:
        if "0" not in self.res["groups"]:
            with self.store.txn() as t:
                t.write("groups", "0", {"name": "Group 0", "lights": [], "type": "LightGroup", "class": "Other",
                                        "recycle": False, "state": {"any_on": False, "all_on": False}, "action": {}})

    def _light_id(self, ieee: str) -> str | None:
        lid = (self.store.meta.get("lightmap") or {}).get(ieee)
        return lid if isinstance(lid, str) and lid in self.res["lights"] else None

    def _ieee_of(self, lid: str) -> str | None:
        for ieee, x in (self.store.meta.get("lightmap") or {}).items():
            if x == lid:
                return str(ieee)
        return None

    def localtime(self) -> str:
        return _now_str(self.clock.localtime())

    # ------------------------------------------------------------------ rule index
    def _named(self) -> dict[str, set[str]]:
        if self._index is None:
            idx: dict[str, set[str]] = {}
            for rid, r in self.res["rules"].items():
                for c in r.get("conditions") or []:
                    a = attr_of(str(c.get("address", "")))
                    if a is not None:
                        idx.setdefault(_akey(a), set()).add(rid)
            self._index = idx
        return self._index

    # ------------------------------------------------------------------ values
    def value(self, a: Attr) -> Any:
        cls, rid, sub, fld = a
        r = self.res.get(cls, {}).get(rid)
        if r is None:
            return None
        if cls == "lights" and rid not in self.baselined:
            return None  # a stale light: conditions on it are false
        return (r.get(sub) or {}).get(fld)

    def _cond(self, c: Mapping[str, Any], changed: set[Attr], ddx_hit: bool) -> bool:
        op = c.get("operator")
        addr = str(c.get("address", ""))
        if addr == "/config/localtime":
            if op not in ("in", "not in"):
                return False
            inside = in_window(str(c.get("value")), self.clock.localtime())
            return inside if op == "in" else not inside
        a = attr_of(addr)
        if a is None:
            return False
        if op == "dx":
            return a in changed
        if op == "ddx":
            return ddx_hit
        if op == "stable":
            t = self.changed_at.get(_akey(a))
            return t is not None and self.clock.monotonic() - t >= pt_seconds(str(c.get("value")))
        v = self.value(a)
        w = str(c.get("value"))
        if op == "eq":
            return v is not None and as_str(v) == w
        try:
            if op == "gt":
                return float(v) > float(w)
            if op == "lt":
                return float(v) < float(w)
        except (TypeError, ValueError):
            return False
        return False

    def _rule_ids(self) -> list[str]:
        return sorted(self.res["rules"], key=int)

    # ------------------------------------------------------------------ evaluation
    def _evaluate(self, changed: set[Attr], trigger: list[dict[str, Any]] | None = None) -> None:
        if not changed or not self.enabled or self.gate() is not None:
            return
        self._depth += 1
        try:
            if self._depth > MAX_DEPTH:
                raise _Loop()
            named = self._named()
            cand: set[str] = set()
            for a in changed:
                cand |= named.get(_akey(a), set())
            hits = []
            for rid in sorted(cand, key=int):
                r = self.res["rules"].get(rid)
                if r is None or r.get("status") != "enabled" or rid in self.suppressed:
                    continue
                self.evaluated += 1
                conds = r.get("conditions") or []
                if any(c.get("operator") == "ddx" for c in conds):
                    continue
                if all(self._cond(c, changed, False) for c in conds):
                    hits.append(rid)
            trig = trigger if trigger is not None else [{"address": _akey(a), "value": self.value(a)}
                                                         for a in sorted(changed)]
            for rid in hits:
                self._run(rid, trig)
        finally:
            self._depth -= 1

    def _run(self, rid: str, trigger: list[dict[str, Any]]) -> None:
        r = self.res["rules"][rid]
        self.fired.append((self.clock.monotonic(), rid))
        owner = str(r.get("_owner", ""))
        actions = list(r.get("actions") or [])
        seq = self.fires.append({"kind": "intent", "t_wall": self.clock.wall(), "t_mono": self.clock.monotonic(),
                                 "rule_id": rid, "rule_name": r.get("name"), "principal": owner,
                                 "trigger": trigger, "planned": [{"address": a.get("address"), "body": a.get("body")}
                                                                 for a in actions], "depth": self._depth})
        r["timestriggered"] = int(r.get("timestriggered", 0)) + 1
        r["lasttriggered"] = self.localtime()
        with self.store.txn() as t:
            t.write("rules", rid, r)
        changed: set[Attr] = set()
        results = []
        for act in actions:
            c, outs = self._apply_as(owner, str(act.get("method") or "PUT"), str(act.get("address", "")),
                                     dict(act.get("body") or {}))
            changed |= c
            results.append({"address": act.get("address"), "publish": outs})
        # only after the last action: an intent left without a result is marked `interrupted` at the next start
        self.fires.append({"kind": "result", "of": seq, "actions": results})
        self._persist_runtime(changed)
        try:
            self._evaluate(changed, [{"address": _akey(a), "value": self.value(a)} for a in sorted(changed)])
        except _Loop:
            if self._depth > 1:
                raise
            self._suppress(rid)

    def _suppress(self, rid: str) -> None:
        self.suppressed.add(rid)
        with self.store.txn() as t:
            t.meta("suppressed", sorted(self.suppressed, key=int))
        self.fires.append({"kind": "rule_loop", "rule_id": rid})
        self._alert("rule_loop", f"rule {rid} suppressed: chain deeper than {MAX_DEPTH}")

    def unsuppress(self, rid: str) -> bool:
        with self.lock:
            if rid not in self.suppressed:
                return False
            self.suppressed.discard(rid)
            with self.store.txn() as t:
                t.meta("suppressed", sorted(self.suppressed, key=int))
            return True

    def _apply_as(self, key_id: str, method: str, address: str, body: dict[str, Any]) -> tuple[set[Attr], str]:
        """A rule action through the write door, as the rule's owner."""
        try:
            changed, outs = self.apply_v1_write(_Internal(key_id), method, address, body)
        except V1Error as e:
            return set(), f"refused:{e.type}"
        return changed, ",".join(outs) or "none"

    # ------------------------------------------------------------------ timers
    def advance(self, seconds: float, step: float = 0.1) -> None:
        """Virtual time only: move the clock in `step`s, ticking each step (rulesim's `advance`)."""
        clk = self.clock
        end = clk.monotonic() + seconds
        while clk.monotonic() < end - 1e-9:
            clk.now = min(end, clk.monotonic() + step)  # type: ignore[attr-defined]
            self.pump()
            self.tick()

    def tick(self) -> None:
        with self.lock:
            now_w, now_m = self.clock.wall(), self.clock.monotonic()
            lw, lm = self._last_wall_mono
            stepped = abs((now_w - lw) - (now_m - lm)) > 5.0
            if stepped:
                self.fires.append({"kind": "clock_step", "by_s": round((now_w - lw) - (now_m - lm), 3)})
            self._last_wall_mono = (now_w, now_m)
            self._last_progress = now_m
            self._requests()
            self._daylight_tick(now_w, stepped)
            self._baseline_tick(now_m)
            if not self.window_open:
                self._pre_baseline = {}  # closed by timeout here: nothing queued is compared after this point
            self._expect_tick(now_m)
            if not self.enabled or self.gate() is not None:
                return
            self._timers(now_m)
            self._schedules(now_w)

    # ------------------------------------------------------------------ one-shot PT timer schedules (timers.py)
    def _schedule_put(self, principal: Any, sid: str, body: Mapping[str, Any], p: str) -> set[Attr]:
        """`PUT /schedules/<id> {"status"}`: `enabled` arms a new generation from now (re-arming an armed timer
        restarts it), `disabled` disarms. Only `status` is writable; only a `PT` timer can be armed. Only the key the
        command runs as (or a rule it owns) may arm or disarm it: the household's 106 arming actions all sit in rules
        owned by their schedule's command username, and anyone else could otherwise write as that owner."""
        rec = self.res["schedules"][sid]
        cmd = command_path(rec)
        owner = command_principal(rec, cmd[3], self.keys.by_username) if cmd is not None else rec.get("_owner")
        if owner is None:  # no command principal and no owner: nobody can be shown to own it, so nobody writes it
            raise V1Error(1, p, "unauthorized user (schedule has no owner)")
        self._check_owner(principal, {"_owner": owner}, p)
        bad = sorted(set(body) - {"status"})
        if bad:
            raise V1Error(6, f"{p}/{bad[0]}", f"parameter, {bad[0]}, not available")
        st = body.get("status")
        if st not in ("enabled", "disabled"):
            raise V1Error(7, f"{p}/status", "invalid value, status, for parameter, status")
        t = timer_of(rec)
        if st == "enabled" and t is None:
            raise V1Error(6, f"{p}/status", "parameter, status, not available (only one-shot PT timers run)")
        rec.pop("_timer", None)
        rec["status"] = st
        if st == "enabled" and t is not None:
            secs, window = t
            gen = int(rec.get("_gen", 0)) + 1
            now = self.clock.wall()
            delay = max(0, secs + (self.rng.randint(-window, window) if window else 0))
            rec["_gen"] = gen
            rec["_timer"] = {"gen": gen, "due": round(now + delay, 3)}
            rec["starttime"] = datetime.fromtimestamp(now, UTC).strftime("%Y-%m-%dT%H:%M:%S")
        with self.store.txn() as tx:
            tx.write("schedules", sid, rec)
        return set()

    def _schedules(self, now_w: float) -> None:
        """Run every armed timer that came due. One that came due more than the grace ago (the engine was down,
        the gate shut, the clock stepped) is disarmed and logged `schedule_missed`, never fired late; so is an
        `enabled` timer the engine never armed (imported or restored: its countdown ran on another box)."""
        for sid in sorted(self.res["schedules"], key=lambda s: (len(s), s)):
            rec = self.res["schedules"].get(sid)
            if rec is None or rec.get("status") != "enabled" or timer_of(rec) is None:
                continue
            tm = rec.get("_timer")
            if not isinstance(tm, Mapping):
                self._disarm(sid, rec, {"reason": "not_armed_here"})
                continue
            due = float(tm["due"])
            if now_w + 1e-9 < due:
                continue
            late = now_w - due
            if late > max(self.cfg.late_grace_s, TICK_SLACK_S):
                self._disarm(sid, rec, {"reason": "late", "gen": tm.get("gen"), "late_s": round(late, 3)})
                continue
            if self._moved_unseen and self._gate_open_since is not None and \
                    due < now_w - (self.clock.monotonic() - self._gate_open_since) - 1e-9:
                # came due while the gate was shut and a light was changed by hand meanwhile: the command's
                # downstream rules may write that light (an animation step), so the stale step is not run
                self._disarm(sid, rec, {"reason": "manual_override", "gen": tm.get("gen"), "late_s": round(late, 3)})
                continue
            self._fire_schedule(sid, rec, tm)

    def _disarm(self, sid: str, rec: dict[str, Any], info: Mapping[str, Any]) -> None:
        rec.pop("_timer", None)
        rec["status"] = "disabled"
        with self.store.txn() as tx:
            tx.write("schedules", sid, rec)
        self.fires.append({"kind": "schedule_missed", "schedule_id": sid, **info})

    def _fire_schedule(self, sid: str, rec: dict[str, Any], tm: Mapping[str, Any]) -> None:
        """At most once per generation: the disarm is journaled BEFORE the command runs, so a restart after it
        never fires the generation again (a crash between the two loses the command; its intent is marked
        `interrupted` at the next start). A one-shot ends `disabled` (f2_oneshot), or is removed if `autodelete`."""
        cmd = command_path(rec)
        key = command_principal(rec, cmd[3], self.keys.by_username) if cmd is not None else ""
        shown = key if cmd is None or key != cmd[3] else "unresolved"  # a raw username never reaches the log
        seq = self.fires.append({"kind": "intent", "t_wall": self.clock.wall(), "t_mono": self.clock.monotonic(),
                                 "rule_id": None, "schedule_id": sid, "gen": tm.get("gen"), "principal": shown,
                                 "trigger": [{"address": f"/schedules/{sid}", "value": "timer"}],
                                 "planned": [{"address": cmd[1] if cmd else None, "body": cmd[2] if cmd else None}],
                                 "depth": self._depth})
        rec.pop("_timer", None)
        rec["status"] = "disabled"
        with self.store.txn() as tx:
            if rec.get("autodelete") is True:
                tx.remove("schedules", sid)
            else:
                tx.write("schedules", sid, rec)
        changed: set[Attr] = set()
        outcome = "refused:3"
        if cmd is not None:
            body = cmd[2] if isinstance(cmd[2], dict) else {}
            changed, outcome = self._apply_as(key, cmd[0], cmd[1], dict(body))
        self.fires.append({"kind": "result", "of": seq, "actions": [{"address": cmd[1] if cmd else None,
                                                                      "publish": outcome}]})
        self._persist_runtime(changed)
        self._evaluate(changed)

    # ------------------------------------------------------------------ daylight (daylight.py)
    def _ensure_daylight(self) -> None:
        dl = self.cfg.daylight
        owned = self.store.meta.get("daylight_producer")  # the sensor id this producer wrote, if any
        if owned is not None and (dl is None or dl.sensor_id != owned):
            self._retire_daylight(str(owned))
        if dl is None:
            return
        cur = self.res["sensors"].get(dl.sensor_id)
        if cur is not None and cur.get("type") != "Daylight":
            self._alert("daylight_id_taken", dl.sensor_id)
            log.warning("Daylight producer off: sensor %s is a %s, not a Daylight sensor; set a free id as the 5th "
                        "field of HUE_BRIDGE_UI_ENGINE_DAYLIGHT (runbook: docs/runbooks/engine-start-refusals.md"
                        "#daylight-config)", dl.sensor_id, cur.get("type"))
            return
        body = {**DAYLIGHT_BODY, **{k: v for k, v in (cur or {}).items() if k == "name"},
                "state": dict((cur or {}).get("state") or {"daylight": None, "lastupdated": "none"}),
                "config": {"on": True, "configured": dl.configured, "sunriseoffset": dl.sunriseoffset,
                           "sunsetoffset": dl.sunsetoffset, "lat": "none", "long": "none"}}
        if not dl.configured:
            body["state"] = {"daylight": None, "lastupdated": "none"}
        with self.store.txn() as t:
            self.store.reserve_id("sensors", dl.sensor_id)
            t.write("sensors", dl.sensor_id, body)
            t.meta("daylight_producer", dl.sensor_id)

    def _retire_daylight(self, sid: str) -> None:
        """The producer was configured off (or moved to another id): its sensor stays (rules address it) but reads
        as an unconfigured bridge's, `configured` false and `daylight` null, never a frozen last value."""
        cur = self.res["sensors"].get(sid)
        self._forget_changes(f"sensors/{sid}/")  # its value is gone: no delayed (ddx) rule may still run off it
        with self.store.txn() as t:
            if cur is not None and cur.get("type") == "Daylight":
                body = dict(cur)
                body["config"] = {**dict(cur.get("config") or {}), "configured": False}
                body["state"] = {"daylight": None, "lastupdated": "none"}
                t.write("sensors", sid, body)
            t.meta("daylight_producer", None)

    def _forget_changes(self, prefix: str) -> None:
        """Drop the change times under `prefix` (memory and journal): a ddx armed by them never fires."""
        for k in [k for k in self.changed_at if k.startswith(prefix)]:
            del self.changed_at[k]
        stored = self.store.meta.get("changed_at") or {}
        if any(k.startswith(prefix) for k in stored):
            with self.store.txn() as t:
                t.meta("changed_at", {k: v for k, v in stored.items() if not k.startswith(prefix)})

    def _daylight_tick(self, now_w: float, stepped: bool = False) -> None:
        dl = self.cfg.daylight
        if dl is None or not dl.configured:
            return
        s = self.res["sensors"].get(dl.sensor_id)
        if s is None or s.get("type") != "Daylight":
            return
        prev_w, self._daylight_seen = self._daylight_seen, now_w
        val, edge = is_daylight(datetime.fromtimestamp(now_w, UTC), dl)
        st = s.setdefault("state", {})
        if st.get("daylight") == val:
            return
        # the boundary as bridge local time (the engine's zone, naive)
        off = self.clock.localtime() - datetime.fromtimestamp(now_w, UTC).replace(tzinfo=None)
        stamp = _now_str((edge.replace(tzinfo=None) + off) if edge is not None else self.clock.localtime())
        live = (prev_w is not None and not stepped and edge is not None and prev_w <= edge.timestamp() + 1e-6
                and now_w - edge.timestamp() <= max(self.cfg.late_grace_s, TICK_SLACK_S)
                and st.get("daylight") is not None and self.enabled and self.gate() is None)
        if not live:
            # start, a missed boundary (down, clock step, gate shut) or engine disabled: fold, never an edge.
            # A ddx armed by the previous transition no longer describes this value: disarm it (only this sensor's
            # state times; no edge, so nothing re-arms until the next live transition).
            self._forget_changes(f"sensors/{dl.sensor_id}/state/")
            st.update({"daylight": val, "lastupdated": stamp})
            with self.store.txn() as t:
                t.write("sensors", dl.sensor_id, s)
            self.fires.append({"kind": "daylight_init" if prev_w is None else "daylight_stale",
                               "daylight": val})
            return
        changed = self._set_sensor(dl.sensor_id, "state", {"daylight": val})  # lastupdated: now (within grace)
        self._persist_runtime(changed)
        self._evaluate(changed)

    def _requests(self) -> None:
        """Host-side CLI requests (`linkbutton`, `unsuppress`) dropped in `<state>/requests/`."""
        if self.state_dir is None:
            return
        d = self.state_dir / "requests"
        for f in sorted(d.glob("*.json")) if d.is_dir() else []:
            try:
                req = json.loads(f.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                req = {}
            f.unlink(missing_ok=True)
            if req.get("kind") == "linkbutton":
                self.open_link(float(req.get("seconds", 30)))
            elif req.get("kind") == "unsuppress":
                self.unsuppress(str(req.get("rule")))

    def _timers(self, now: float) -> None:
        for rid in self._rule_ids():
            r = self.res["rules"].get(rid)
            if r is None or r.get("status") != "enabled" or rid in self.suppressed:
                continue
            conds = r.get("conditions") or []
            for i, c in enumerate(conds):
                if c.get("operator") != "ddx":
                    continue
                a = attr_of(str(c.get("address", "")))
                if a is None:
                    continue
                t = self.changed_at.get(_akey(a))
                key = f"{rid}/{i}"
                if t is None or self.ddx_done.get(key) == t:
                    continue
                due = t + pt_seconds(str(c.get("value")))
                if now - due + 1e-9 < 0:
                    continue
                self.ddx_done[key] = t
                with self.store.txn() as tx:
                    tx.meta("ddx_done", self._walls(self.ddx_done))
                late = now - due
                if late > max(self.cfg.late_grace_s, TICK_SLACK_S):
                    self.fires.append({"kind": "timer_dropped", "reason": "late", "rule_id": rid, "cond": i,
                                       "late_s": round(late, 3)})
                    continue
                if not all(self._cond(x, set(), j == i) for j, x in enumerate(conds)):
                    continue
                stale = self._stale_timer(r, due)
                if stale is not None:  # it would fire, but on a value or over a change the engine never saw
                    self.fires.append({"kind": "timer_dropped", "reason": stale, "rule_id": rid, "cond": i,
                                       "late_s": round(late, 3)})
                    continue
                try:
                    self._run(rid, [{"address": _akey(a), "value": "ddx"}])
                except _Loop:
                    self._suppress(rid)

    def _stale_timer(self, r: Mapping[str, Any], due: float) -> str | None:
        """Why a countdown that would fire now must not (engine-defined, no bridge loses its radio):

        * `unconfirmed`: a physical level sensor (presence / light level) the rule reads has not reported since
          the transport came back, so its value is the journal's guess (an edge during the outage is lost);
        * `manual_override`: the countdown came due while the gate was shut, and the reconnect baseline found a
          light the rule's actions write changed outside the engine during that outage.

        A newer change of the timed attribute (a new generation) never reaches here: it re-arms `changed_at`."""
        if self._gate_open_since is None or due >= self._gate_open_since - 1e-9:
            return None  # came due with the gate open: not overdue, the engine saw everything up to now
        for c in r.get("conditions") or []:
            a = attr_of(str(c.get("address", "")))
            if a is not None and a[0] == "sensors" and a[1] in self.rebase_levels:
                return "unconfirmed"
        return "manual_override" if self._targets(r) & self._moved_unseen else None

    def _targets(self, r: Mapping[str, Any]) -> set[str]:
        """The light ids a rule's actions write (group 0 = every light; a scene recall = its lights in the group)."""
        out: set[str] = set()
        for act in r.get("actions") or []:
            parts = str(act.get("address", "")).strip("/").split("/")
            body = act.get("body") or {}
            if parts[0] == "lights" and parts[2:] == ["state"]:
                out.add(parts[1])
            elif parts[0] == "groups" and parts[2:] == ["action"]:
                g = self.res["groups"].get(parts[1])
                members = set(self.res["lights"]) if parts[1] == "0" else set((g or {}).get("lights", []))
                if isinstance(body, Mapping) and "scene" in body:
                    members &= set(self.res["_lightstates"].get(str(body["scene"]), {}))
                out |= members
        return out

    # ------------------------------------------------------------------ runtime persistence
    def _touch(self, a: Attr) -> None:
        self.changed_at[_akey(a)] = self.clock.monotonic()

    def _walls(self, d: Mapping[str, float]) -> dict[str, float]:
        off = self.clock.wall() - self.clock.monotonic()
        return {k: round(v + off, 3) for k, v in d.items()}

    def _persist_runtime(self, changed: Iterable[Attr]) -> None:
        """One path for both store kinds: an in-memory store commits `held` too, so an abort keeps it."""
        named = self._named()
        stamp = any(_akey(a) in named for a in changed)
        held = self.held != (self.store.meta.get("held") or {})  # a disabled CLIP sensor's value, named or not
        if stamp or held:
            with self.store.txn() as t:
                if stamp:
                    t.meta("changed_at", self._walls({k: v for k, v in self.changed_at.items() if k in named}))
                if stamp or held:
                    t.meta("held", dict(self.held))  # a copy: the in-memory store keeps the object it is given

    # ------------------------------------------------------------------ effects (rulesim semantics)
    def _set_sensor(self, sid: str, sub: str, body: Mapping[str, Any]) -> set[Attr]:
        res = self.res["sensors"].get(sid)
        if res is None:
            return set()
        node = res.setdefault(sub, {})
        out: set[Attr] = set()
        for k, v in body.items():
            if node.get(k) != v:
                out.add(("sensors", sid, sub, k))
            node[k] = v
        if sub == "config" and "on" in body and str(res.get("type", "")).startswith("CLIPGeneric"):
            st = res.setdefault("state", {})
            key = "flag" if res.get("type") == "CLIPGenericFlag" else "status"
            if body["on"] is False:
                if sid not in self.held:
                    self.held[sid] = st.get(key)
                st[key] = None
            elif sid in self.held:
                st[key] = self.held.pop(sid)
        if sub == "state":
            if str(res.get("type", "")).endswith("LightLevel") and "lightlevel" in body:
                cfg = res.get("config") or {}
                dark = int(body["lightlevel"]) < int(cfg.get("tholddark", 16000))
                day = int(body["lightlevel"]) >= int(cfg.get("tholddark", 16000)) + int(cfg.get("tholdoffset", 7000))
                for k, v in (("dark", dark), ("daylight", day)):
                    if node.get(k) != v:
                        out.add(("sensors", sid, "state", k))
                    node[k] = v
            node["lastupdated"] = self.localtime()
            out.add(("sensors", sid, "state", "lastupdated"))
        for a in out:
            self._touch(a)
        with self.store.txn() as t:
            t.write("sensors", sid, res)
        return out

    def _set_light(self, lid: str, body: Mapping[str, Any]) -> tuple[set[Attr], str]:
        light = self.res["lights"].get(lid)
        if light is None:
            return set(), "none"
        if lid not in self.baselined:
            self.counters["actuation_dropped"] += 1
            return set(), "dropped"
        st = light["state"]
        dev0 = self.devices.get(self._ieee_of(lid) or "")
        if dev0 is not None and dev0.onoff_only:
            body = {k: v for k, v in body.items() if k == "on"}  # a plug: on/off only (no bri, colour, alert)
            if not body:
                return set(), "none"
        if not st.get("on") and "on" not in body and any(k in body for k in ("bri", "bri_inc", "ct", "ct_inc", "xy")):
            return set(), "none"  # error 201 on an off light: nothing changes, nothing is published
        if _hs_missing(body, st) is not None:  # a group/scene half hue/sat: never invent the other half
            body = {k: v for k, v in body.items() if k not in ("hue", "sat")}
        new = dict(st)
        for k in ("on", "bri", "ct", "hue", "sat"):
            if k in body:
                new[k] = body[k]
        if "xy" in body:
            new["xy"] = list(body["xy"])
        dev = self.devices.get(self._ieee_of(lid) or "")
        lo, hi = (dev.ct_range() if dev is not None else None) or (153, 500)
        if "bri_inc" in body:
            new["bri"] = max(1, min(254, int(st.get("bri", 1)) + int(body["bri_inc"])))
        if "ct_inc" in body:
            new["ct"] = max(lo, min(hi, int(st.get("ct", 366)) + int(body["ct_inc"])))
        if "xy" in body:
            new["colormode"] = "xy"
        elif "ct" in body or "ct_inc" in body:
            new["colormode"] = "ct"
        elif "hue" in body or "sat" in body:
            new["colormode"] = "hs"
        if "alert" in body:
            new["alert"] = body["alert"]
        out = {("lights", lid, "state", k) for k in new if new.get(k) != st.get(k)}
        light["state"] = new
        for a in out:
            self._touch(a)
        with self.store.txn() as t:
            t.write("lights", lid, light)
        outcome = "none"
        if dev is not None:
            hs = "hue" in body or "sat" in body
            z = set_body(dev, {**{k: new[k] for k in ("on", "bri", "ct", "xy") if k in body or
                                  (k == "bri" and "bri_inc" in body) or (k == "ct" and "ct_inc" in body)},
                               **({"hue": new["hue"], "sat": new["sat"]} if hs and "xy" not in body else {}),
                               **({"alert": body["alert"]} if "alert" in body else {}),
                               **({"transitiontime": body["transitiontime"]} if "transitiontime" in body else {})}, st)
            if z:
                outcome = self.publisher.send(ieee_topic(self.cfg.base, dev.ieee, "set"), z)
                want = state_from_z2m(z)
                if outcome == "ok" and want:  # an effect-only publish has no state echo to wait for
                    self.expect.setdefault(lid, []).append((self.clock.monotonic() + ECHO_DEADLINE_S, want))
        return out, outcome

    def _group_state(self, gid: str) -> set[Attr]:
        g = self.res["groups"][gid]
        lights = [self.res["lights"][x]["state"].get("on") for x in g.get("lights", []) if x in self.res["lights"]]
        st = g.setdefault("state", {})
        out: set[Attr] = set()
        for k, v in (("any_on", any(lights)), ("all_on", bool(lights) and all(lights))):
            if st.get(k) != v:
                out.add(("groups", gid, "state", k))
                self._touch(("groups", gid, "state", k))
            st[k] = v
        if out:
            with self.store.txn() as t:
                t.write("groups", gid, g)
        return out

    def _regroup(self, touched: Iterable[str]) -> set[Attr]:
        ts = set(touched)
        out: set[Attr] = set()
        for gid, g in self.res["groups"].items():
            if ts & set(g.get("lights", [])):
                out |= self._group_state(gid)
        return out

    def _apply(self, address: str, body: Mapping[str, Any]) -> tuple[set[Attr], list[str]]:
        parts = address.strip("/").split("/")
        out: set[Attr] = set()
        outs: list[str] = []
        if parts[0] == "sensors" and len(parts) == 3:
            return self._set_sensor(parts[1], parts[2], body), []
        lids: list[str] = []
        if parts[0] == "groups" and parts[2:] == ["action"]:
            g = self.res["groups"].get(parts[1])
            if g is None:
                return out, outs
            if "scene" in body:
                ls = self.res["_lightstates"].get(str(body["scene"]), {})
                members = set(g.get("lights", [])) if parts[1] != "0" else set(self.res["lights"])
                for lid in sorted(ls, key=int):
                    if lid not in members:
                        continue  # a scene light outside this group is not set (bridge behaviour)
                    st = dict(ls[lid])
                    if "transitiontime" in body:
                        st["transitiontime"] = body["transitiontime"]
                    c, o = self._set_light(lid, st)
                    out |= c
                    outs.append(o)
                    lids.append(lid)
            else:
                for lid in sorted(g.get("lights", []), key=int):
                    c, o = self._set_light(lid, body)
                    out |= c
                    outs.append(o)
                    lids.append(lid)
        elif parts[0] == "lights" and parts[2:] == ["state"]:
            c, o = self._set_light(parts[1], body)
            out |= c
            outs.append(o)
            lids.append(parts[1])
        return out | self._regroup(lids), outs

    # ------------------------------------------------------------------ THE write door
    def apply_v1_write(self, principal: Any, method: str, path: str, body: Any) -> tuple[set[Attr], list[str]]:
        """Every state mutation (HTTP, rule action, schedule command) passes here. Kill switch,
        transport gate, ownership of the target, the store write and the evaluation hook. Structural
        CRUD (create/modify/delete of rules, sensors, scenes, resourcelinks) goes through `crud`, which
        this calls; it is gated by the kill switch alone."""
        p = _addr(path)
        self.last_unsupported = []
        if not self.enabled:
            raise V1Error(901, p, "engine disabled")
        parts = p.strip("/").split("/")
        actuating = (parts[0] in ("lights", "groups") and parts[2:] in (["state"], ["action"]) and method == "PUT") or \
            (parts[0] == "sensors" and parts[2:] in (["state"], ["config"]) and method == "PUT")
        if not actuating:
            return self.crud(principal, method, p, body), []
        if self.gate() is not None:
            raise V1Error(901, p, "transport down")
        if not isinstance(body, dict) or not body:
            raise V1Error(2, p, "body contains invalid json")
        cls, rid = parts[0], parts[1]
        target = self.res.get(cls, {}).get(rid)
        if target is None:
            raise V1Error(3, p, f"resource, {p}, not available")
        if cls == "sensors":
            if str(target.get("type", "")) not in CLIP_TYPES:
                raise V1Error(6, p, "parameter, state, not available (a physical sensor)")
            self._check_owner(principal, target, p)
            allowed = {"config": {"on", "reachable", "battery", "tholddark", "tholdoffset"}}.get(parts[2])
            bad = sorted(set(body) - allowed) if allowed is not None else []
            if bad:
                raise V1Error(6, f"{p}/{bad[0]}", f"parameter, {bad[0]}, not available")
            changed, outs = self._apply(p, body)
        else:
            keys = _LIGHT_KEYS if cls == "lights" else _GROUP_ACTION_KEYS
            bad = sorted(set(body) - keys)
            if bad:
                raise V1Error(6, f"{p}/{bad[0]}", f"parameter, {bad[0]}, not available")
            if "scene" in body and str(body["scene"]) not in self.res["scenes"]:
                raise V1Error(7, f"{p}/scene", "invalid value")
            dev = self.devices.get(self._ieee_of(rid) or "") if cls == "lights" else None
            if dev is not None and dev.onoff_only:  # a plug takes `on` only: drop the rest before the bulb checks
                if "on" not in body:
                    k = sorted(body)[0]
                    raise V1Error(6, f"{p}/{k}", f"parameter, {k}, not available")
                self.last_unsupported = [k for k in body if k != "on"]  # answered per field: error 6, not success
                body = {"on": body["on"]}
            _check_alert(body, p)
            off = cls == "lights" and rid in self.baselined and not target["state"].get("on") and "on" not in body
            refused = [k for k in ("bri", "bri_inc", "ct", "ct_inc", "xy") if off and k in body]  # = _set_light's rule
            if refused:  # nothing changes, nothing is published; the caller is told so (v1 error 201)
                raise V1Error(201, f"{p}/{refused[0]}",
                              f"parameter, {refused[0]}, is not modifiable. Device is set to off.")
            missing = _hs_missing(body, target["state"]) if cls == "lights" else None
            if missing is not None:  # a partial hue/sat write with no mirrored other half: never invent 0
                raise V1Error(7, f"{p}/{missing}", f"invalid value, {missing} unknown for a partial hue/sat write")
            changed, outs = self._apply(p, body)
        self._persist_runtime(changed)
        if not isinstance(principal, _Internal):
            self._evaluate(changed)
        return changed, outs

    def _check_owner(self, principal: Any, target: Mapping[str, Any], p: str) -> None:
        owner = target.get("_owner")
        kid = getattr(principal, "key_id", None)
        if owner is not None and owner != kid:
            raise V1Error(1, p, "unauthorized user (not the owner)")

    # ------------------------------------------------------------------ structural CRUD
    def crud(self, principal: Any, method: str, p: str, body: Any) -> set[Attr]:
        parts = p.strip("/").split("/")
        cls = parts[0]
        kid = str(getattr(principal, "key_id", ""))
        if cls == "schedules" and method != "PUT":
            raise V1Error(4, p, f"method, {method}, not available for resource, {p} (status PUT only)")
        if cls in ("lights", "groups") or (cls == "config" and method == "PUT"):
            raise V1Error(4, p, f"method, {method}, not available for resource, {p}")
        if cls not in ("rules", "sensors", "scenes", "resourcelinks", "schedules"):
            raise V1Error(3, p, f"resource, {p}, not available")
        if method == "POST" and len(parts) == 1:
            if not isinstance(body, dict):
                raise V1Error(2, p, "body contains invalid json")
            if len(self.res[cls]) >= LIMITS[cls]:
                raise V1Error(11, p, "too many items in list")
            return self._create(kid, cls, body, p)
        if len(parts) < 2 or parts[1] not in self.res[cls]:
            raise V1Error(3, p, f"resource, {p}, not available")
        target = self.res[cls][parts[1]]
        if cls == "schedules":
            if len(parts) != 2 or not isinstance(body, dict):
                raise V1Error(3, p, f"resource, {p}, not available")
            return self._schedule_put(principal, parts[1], body, p)
        self._check_owner(principal, target, p)
        if cls == "sensors" and str(target.get("type", "")) not in CLIP_TYPES and method != "PUT":
            raise V1Error(1, p, "unauthorized user (a physical sensor is owned by no key)")
        if method == "DELETE" and len(parts) == 2:
            with self.store.txn() as t:
                t.remove(cls, parts[1])
                if cls == "scenes":
                    t.remove("_lightstates", parts[1])
            if cls == "rules":
                self._index = None
            return set()
        if method != "PUT" or not isinstance(body, dict):
            raise V1Error(4, p, f"method, {method}, not available for resource, {p}")
        return self._modify(cls, parts[1], parts[2:], body, p)

    def _validate_rule(self, body: Mapping[str, Any], p: str) -> None:
        conds, acts = body.get("conditions"), body.get("actions")
        if conds is not None and (not isinstance(conds, list) or len(conds) > 8):
            raise V1Error(11, f"{p}/conditions", "too many items in list")
        if acts is not None and (not isinstance(acts, list) or len(acts) > 8):
            raise V1Error(11, f"{p}/actions", "too many items in list")
        for c in conds or []:
            if not isinstance(c, dict) or c.get("operator") not in OPERATORS or not isinstance(c.get("address"), str):
                raise V1Error(7, f"{p}/conditions", "invalid value")
            try:  # a value the evaluator cannot parse is refused here, never raised from the tick loop
                if c["operator"] in ("ddx", "stable"):
                    pt_seconds(str(c.get("value")))
                elif c["operator"] in ("in", "not in"):
                    in_window(str(c.get("value")), self.clock.localtime())
            except (ValueError, TypeError, IndexError):
                raise V1Error(7, f"{p}/conditions", "invalid value") from None
        for a in acts or []:
            if not isinstance(a, dict) or not isinstance(a.get("address"), str) or \
                    not isinstance(a.get("body", {}), dict) or str(a.get("method") or _DEFAULT_ACTION_METHOD) not in _ACTION_METHODS:
                raise V1Error(7, f"{p}/actions", "invalid value")
            if a["address"].rstrip("/").endswith(("/state", "/action")):
                _check_alert(a.get("body") or {}, f"{p}/actions")

    def _create(self, kid: str, cls: str, body: dict[str, Any], p: str) -> set[Attr]:
        rec = json.loads(json.dumps(body))
        now = self.localtime()
        states: dict[str, Any] = {}
        if cls == "sensors":
            if rec.get("type") not in CLIP_TYPES:
                raise V1Error(7, f"{p}/type", "invalid value, type, for parameter, type")
            rec.setdefault("config", {"on": True, "reachable": True})
            rec["config"].setdefault("on", True)
            rec["config"].setdefault("reachable", True)
            st = rec.setdefault("state", {})
            st["lastupdated"] = "none"
            if rec.get("type") == "CLIPLightLevel":
                rec["config"].setdefault("tholddark", 16000)
                rec["config"].setdefault("tholdoffset", 7000)
                st.setdefault("lightlevel", 0)
                st.setdefault("dark", True)
                st.setdefault("daylight", False)
        elif cls == "rules":
            self._validate_rule(rec, p)
            rec.update({"created": now, "lasttriggered": "none", "timestriggered": 0})
            rec.setdefault("status", "enabled")
        elif cls == "scenes":
            ls = rec.pop("lightstates", None)
            rec.pop("storelightstate", None)
            rec.setdefault("appdata", {"version": 0, "data": ""})
            rec.update({"locked": False, "picture": "", "lastupdated": now, "version": 2})
            rec.setdefault("type", "LightScene")
            lights = [str(x) for x in rec.get("lights") or []]
            if isinstance(ls, dict):
                states = {lid: {a: x for a, x in st.items() if a != "transitiontime"} for lid, st in ls.items()}
            else:  # storelightstate: the mirror's state of each light
                states = {lid: {k: v for k, v in self.res["lights"][lid]["state"].items()
                                if k in ("on", "bri", "ct", "xy")} for lid in lights if lid in self.res["lights"]}
        rec["_owner"] = kid
        if cls == "scenes":
            rid = f"sc{int(self.store.next_id('scenes')):06d}"
        else:
            rid = self.store.next_id(cls)
        with self.store.txn() as t:
            t.write(cls, rid, rec)
            if cls == "scenes":
                t.write("_lightstates", rid, states)
        if cls == "rules":
            self._index = None
        self.last_created = rid
        return set()

    def _modify(self, cls: str, rid: str, sub: list[str], body: dict[str, Any], p: str) -> set[Attr]:
        res = self.res[cls][rid]
        table: dict[tuple[str, tuple[str, ...]], set[str]] = {
            ("rules", ()): {"name", "status", "conditions", "actions"},
            ("scenes", ()): {"name", "lights", "lightstates", "storelightstate"},
            ("sensors", ()): {"name"},
            ("resourcelinks", ()): {"name", "description", "links", "classid"}}
        allowed = table.get((cls, tuple(sub)))
        if cls == "scenes" and len(sub) == 2 and sub[0] == "lightstates":
            ls = self.res["_lightstates"].setdefault(rid, {})
            ls.setdefault(sub[1], {}).update({a: x for a, x in body.items() if a != "transitiontime"})
            with self.store.txn() as t:
                t.write("_lightstates", rid, ls)
            return set()
        if allowed is None:
            raise V1Error(3, p, f"resource, {p}, not available")
        if "recycle" in body:
            raise V1Error(8, f"{p}/recycle", "parameter, recycle, is not modifiable")
        bad = sorted(set(body) - allowed)
        if bad:
            raise V1Error(6, f"{p}/{bad[0]}", f"parameter, {bad[0]}, not available")
        if cls == "rules":
            self._validate_rule(body, p)
        for k, v in body.items():
            if cls == "scenes" and k == "lightstates":
                ls = self.res["_lightstates"].setdefault(rid, {})
                for lid, st in v.items():
                    ls[lid] = {a: x for a, x in st.items() if a != "transitiontime"}
                with self.store.txn() as t:
                    t.write("_lightstates", rid, ls)
            elif cls == "scenes" and k == "storelightstate":
                if v:
                    ls = {lid: {a: x for a, x in self.res["lights"][lid]["state"].items() if a in ("on", "bri", "ct", "xy")}
                          for lid in res.get("lights", []) if lid in self.res["lights"]}
                    with self.store.txn() as t:
                        t.write("_lightstates", rid, ls)
            else:
                res[k] = v
        if cls == "scenes":
            res["lastupdated"] = self.localtime()
        with self.store.txn() as t:
            t.write(cls, rid, res)
        if cls == "rules":
            self._index = None
        return set()

    # ------------------------------------------------------------------ ingest (MQTT)
    def submit(self, m: Message) -> None:
        """The MQTT thread's only call: queue the message (bounded)."""
        with self._qlock:
            if len(self._queue) >= QUEUE_MAX:
                self._queue.clear()
                if not self.overloaded:
                    self.overloaded = True
                    self._alert("engine_overloaded", f"ingest queue passed {QUEUE_MAX}")
                return
            self._queue.append(m)

    def on_transport(self, up: bool) -> None:
        with self.lock:
            self.mqtt_connected = up
            if up:
                self._start_window()
            else:
                self.z2m_online = False

    def _start_window(self) -> None:
        self.window_open = True
        self.window_started = self.clock.monotonic()
        self.got_sent = False
        self.baselined.clear()
        self.expect.clear()
        self._gate_open_since = None
        self._pre_baseline = {lid: dict(x.get("state") or {}) for lid, x in self.res["lights"].items()}
        self._moved_unseen = set()
        self._deferred_levels.clear()  # a sample buffered before this connection is not this baseline's
        self.rebase_levels = {sid for sid, s in self.res["sensors"].items()
                              if str(s.get("type", "")) in ("ZLLPresence", "ZLLLightLevel")}

    def _close_window_if_done(self, now: float) -> None:
        if not self.window_open:
            return
        if (self.res["lights"] and set(self.res["lights"]) <= self.baselined) or \
                now - self.window_started >= BASELINE_WINDOW_S:
            self.window_open = False
            self._gate_open_since = now  # _pre_baseline stays until the queue in hand is drained (pump/tick end):
            # a report already queued behind the one that closed the window was sent before any timer could run
            if self.overloaded:
                self.overloaded = False
            deferred, self._deferred_levels = self._deferred_levels, {}
            reports: dict[str, list[tuple[str, str, Any]]] = {}
            for sid, (ieee, fld, val) in sorted(deferred.items()):
                reports.setdefault(ieee, []).append((sid, fld, val))
            for items in reports.values():
                self._levels(items)  # one device's presence + light level together, as on the live path

    def _baseline_tick(self, now: float) -> None:
        if not self.window_open or not (self.mqtt_connected and self.z2m_online):
            return
        if not self.got_sent and now - self.window_started >= BASELINE_GET_AFTER_S:
            self.got_sent = True
            for lid in sorted(set(self.res["lights"]) - self.baselined, key=int)[:10 * int(BASELINE_WINDOW_S)]:
                ieee = self._ieee_of(lid)
                if ieee is not None:
                    self.publisher.send(ieee_topic(self.cfg.base, ieee, "get"), {"state": ""})
        self._close_window_if_done(now)

    def _expect_tick(self, now: float) -> None:
        for lid, pending in list(self.expect.items()):
            if pending and now >= pending[0][0]:
                del self.expect[lid]
                ieee = self._ieee_of(lid)
                if ieee is not None and self.publisher.send(ieee_topic(self.cfg.base, ieee, "get"),
                                                            {"state": ""}) == "ok":
                    self._get_pending.add(lid)

    def pump(self) -> int:
        """Drain the ingest queue on the evaluation side. Returns messages processed."""
        n = 0
        while True:
            with self._qlock:
                if not self._queue:
                    break
                m = self._queue.popleft()
            with self.lock:
                self._ingest(m)
                self._last_progress = self.clock.monotonic()
            n += 1
        with self.lock:
            if self.overloaded and not self._queue and not self.window_open:
                self._start_window()  # drained: re-baseline every device before the gate reopens
            if not self.window_open:
                self._pre_baseline = {}
        return n

    def _dup(self, m: Message) -> bool:
        h = hashlib.sha256(m.payload).hexdigest()
        now = self.clock.monotonic()
        dq = self._recent.setdefault(m.topic, collections.deque(maxlen=64))
        hit = m.dup and m.qos == 1 and any(t2 == h and now - t1 <= DUP_WINDOW_S for t1, t2 in dq)
        dq.append((now, h))
        return hit

    def _ingest(self, m: Message) -> None:
        base = self.cfg.base + "/"
        if not m.topic.startswith(base):
            return
        if self._dup(m):
            self.counters["mqtt_dup_dropped"] += 1
            return
        sub = m.topic[len(base):]
        try:
            payload = json.loads(m.payload.decode("utf-8")) if m.payload else None
        except (ValueError, UnicodeDecodeError):
            return
        if sub == "bridge/state":
            st = payload.get("state") if isinstance(payload, dict) else payload
            online = st == "online"
            if online and not self.z2m_online:
                self.z2m_online = True
                self._start_window()
            elif not online:
                self.z2m_online = False
            return
        if sub == "bridge/info":
            adv = ((payload or {}).get("config") or {}).get("advanced") or {} if isinstance(payload, dict) else {}
            bad = [k for k, want in (("output", "json"), ("legacy_api", False)) if adv.get(k, want) != want]
            if bad:
                self.config_refused = f"Z2M settings mismatch: {bad}"
                self._alert("engine_config_refused", self.config_refused)
            return
        if sub == "bridge/devices":
            self._devices(payload)
            return
        if sub == "bridge/groups":
            self._groups(payload)
            return
        if sub.startswith("bridge/"):
            return
        # the whole suffix is the device: a friendly name may contain `/` (`room/lamp`); `<name>/set` names nobody
        dev = self.devices.get(sub) or next((d for d in self.devices.values() if d.name == sub), None)
        if dev is None or not isinstance(payload, dict):
            return
        if dev.kind == "light":
            self._light_msg(dev, payload, m.retain)
        elif dev.kind == "switch":
            self._switch_msg(dev, payload, m.retain)
        elif dev.kind == "motion":
            self._motion_msg(dev, payload)
        elif dev.kind == "ignored":
            self.counters["ingest_ignored"] += 1  # an owned model the bridge has no v1 sensor for either
        else:
            self.counters["ingest_unknown"] += 1

    def _devices(self, payload: Any) -> None:
        self.devices = parse_devices(payload)
        lmap: dict[str, str] = dict(self.store.meta.get("lightmap") or {})
        smap: dict[str, str] = dict(self.store.meta.get("sensormap") or {})
        with self.store.txn() as t:
            for kept in {*lmap.values(), *self.cfg.light_ids.values()}:
                self.store.reserve_id("lights", kept)  # every carried-over id first: a new light never takes one
            for ieee, d in sorted(self.devices.items()):
                if d.kind == "light":
                    lid = lmap.get(ieee) or self.cfg.light_ids.get(ieee)
                    if lid is None:
                        lid = self.store.next_id("lights")
                    else:
                        self.store.reserve_id("lights", lid)
                    lmap[ieee] = lid
                    cur = self.res["lights"].get(lid)
                    st = (cur or {}).get("state") or (
                        {"on": False, "alert": "none", "reachable": True, "mode": "homeautomation"} if d.onoff_only
                        else {"on": False, "bri": 1, "alert": "none", "colormode": "ct", "reachable": True,
                              "mode": "homeautomation"})
                    t.write("lights", lid, light_body(d, st))
                elif d.kind in ("switch", "motion"):
                    # uniqueid suffixes as the four bridges report them (fixtures house-a): every switch
                    # `-01-fc00`, the tap dial's rotary `-01-fc00-0014`, motion `-02-0406` / light level `-02-0400`
                    kinds = [("switch", "ZLLSwitch", "01-fc00")] if d.kind == "switch" else \
                        [("presence", "ZLLPresence", "02-0406"), ("lightlevel", "ZLLLightLevel", "02-0400")]
                    if d.kind == "switch" and d.model in ROTARY_MODELS:
                        kinds.append(("rotary", "ZLLRelativeRotary", "01-fc00-0014"))
                    for k, typ, ep in kinds:
                        sk = f"{ieee}/{k}"
                        sid = smap.get(sk)
                        if sid is None:
                            sid = self.store.next_id("sensors")
                            smap[sk] = sid
                        if sid not in self.res["sensors"]:
                            h = ieee.removeprefix("0x")
                            st0: dict[str, Any] = {"lastupdated": "none"}
                            cfg: dict[str, Any] = {"on": True, "reachable": True}
                            if typ == "ZLLSwitch":
                                st0["buttonevent"] = None
                            elif typ == "ZLLRelativeRotary":
                                st0.update({"rotaryevent": None, "expectedrotation": None,
                                            "expectedeventduration": None})
                            elif typ == "ZLLPresence":
                                st0["presence"] = False
                            else:
                                st0.update({"lightlevel": 0, "dark": True, "daylight": False})
                                cfg.update({"tholddark": 16000, "tholdoffset": 7000})
                            t.write("sensors", sid, {
                                "name": d.name[:32], "type": typ, "modelid": d.model,
                                "manufacturername": d.manufacturer, "productname": d.description, "swversion": "",
                                "uniqueid": ":".join(h[i:i + 2] for i in range(0, 16, 2)) + f"-{ep}",
                                "state": st0, "config": cfg})
            t.meta("lightmap", lmap)
            t.meta("sensormap", smap)
            g0 = self.res["groups"]["0"]
            g0["lights"] = sorted(self.res["lights"], key=int)
            t.write("groups", "0", g0)
        self._group_state("0")
        if self._groups_payload is not None:
            self._groups(self._groups_payload)

    def _groups(self, payload: Any) -> None:
        gmap: dict[str, str] = dict(self.store.meta.get("groupmap") or {})
        lmap: dict[str, str] = dict(self.store.meta.get("lightmap") or {})
        seen: set[str] = set()
        with self.store.txn() as t:
            for kept in {*gmap.values(), *self.cfg.group_ids.values()}:
                self.store.reserve_id("groups", kept)
            for g in payload if isinstance(payload, list) else []:
                if not isinstance(g, Mapping):
                    continue
                zid = str(g.get("id"))
                gid = gmap.get(zid) or self.cfg.group_ids.get(zid)
                if gid is None:
                    gid = self.store.next_id("groups")
                else:
                    self.store.reserve_id("groups", gid)
                gmap[zid] = gid
                seen.add(gid)
                members = sorted({lmap[str(x.get("ieee_address"))] for x in g.get("members") or []
                                  if isinstance(x, Mapping) and str(x.get("ieee_address")) in lmap}, key=int)
                cur = self.res["groups"].get(gid) or {"type": "LightGroup", "class": "Other", "recycle": False,
                                                      "state": {"any_on": False, "all_on": False}, "action": {}}
                cur["name"] = str(g.get("friendly_name") or gid)[:32]
                cur["lights"] = members
                t.write("groups", gid, cur)
            z2m_backed = set(gmap.values())
            for gid in list(self.res["groups"]):
                # only a group Z2M once reported can be retired by its absence; a staged (imported) group that no
                # Z2M group maps to yet is not Z2M's to remove (hue_bridge_ui.importer.stage: no implicit retirement)
                if gid != "0" and gid not in seen and gid in z2m_backed:
                    t.remove("groups", gid)  # the v1 id stays retired: groupmap keeps it
            t.meta("groupmap", gmap)
        # cached only once committed (a payload whose transaction raised is never replayed); re-resolved when
        # bridge/devices arrives later (no cross-topic ordering)
        self._groups_payload = payload
        for gid in seen:
            self._group_state(gid)  # structural: recompute, no evaluation

    def _light_msg(self, dev: Device, payload: Mapping[str, Any], retained: bool) -> None:
        lid = self._light_id(dev.ieee)
        if lid is None:
            return
        light = self.res["lights"][lid]
        got = state_from_z2m(payload)
        before = self._pre_baseline.get(lid)
        if before is not None and any(k in before and not _same(before[k], v) for k, v in got.items()):
            self._moved_unseen.add(lid)  # changed while the engine could not see it (an overdue timer's veto);
            # every report until the gate opens counts, not only the first (a partial report confirms few fields)
        if lid not in self.baselined:
            light["state"] = {**light["state"], **got, "reachable": True}
            self.baselined.add(lid)
            with self.store.txn() as t:
                t.write("lights", lid, light)
            self._regroup([lid])
            self._close_window_if_done(self.clock.monotonic())
            return
        st = light["state"]
        diff = {k: v for k, v in got.items() if not _same(st.get(k), v)}
        pending = self.expect.get(lid) or []
        hit = next((i for i, (_, want) in enumerate(pending)
                    if all(_same(got.get(k), v) for k, v in want.items() if k != "colormode")), None)
        if hit is not None:
            # the fields we asked for (this write or one still in flight) are ours; anything else it reports is news
            ours = {"colormode", *(k for _, w in pending[hit:] for k in w)}
            del pending[:hit + 1]  # the echo of a write we made (in order; an older one is superseded)
            diff = {k: v for k, v in diff.items() if k not in ours}
            if not diff:
                return
        reconcile = lid in self._get_pending
        self._get_pending.discard(lid)
        if not diff:
            return  # equal to the mirror (an echo, early or late): no event
        if reconcile:
            self._divergence()
        new = {**st, **diff}
        light["state"] = new
        changed = {("lights", lid, "state", k) for k in diff}
        for a in changed:
            self._touch(a)
        with self.store.txn() as t:
            t.write("lights", lid, light)
        changed |= self._regroup([lid])
        self._persist_runtime(changed)
        self._evaluate(changed)

    def _divergence(self) -> None:
        now = self.clock.monotonic()
        self.counters["mirror_divergence"] += 1
        self._divergences.append(now)
        while self._divergences and now - self._divergences[0] > 600:
            self._divergences.popleft()
        if len(self._divergences) > 3:
            self._alert("mirror_divergence", f"{len(self._divergences)} in 10 min")

    def _sse(self, typ: str, data: Mapping[str, Any]) -> None:
        self.sse.append({"type": typ, **data})

    def _switch_msg(self, dev: Device, payload: Mapping[str, Any], retained: bool) -> None:
        smap = self.store.meta.get("sensormap") or {}
        sids = [x for x in (smap.get(f"{dev.ieee}/switch"), smap.get(f"{dev.ieee}/rotary"))
                if x is not None and x in self.res["sensors"]]
        if not sids:
            return
        for x in sids:  # the dial's two v1 sensors share one battery, as on the bridge
            if "battery" in payload or "linkquality" in payload:
                self.res["sensors"][x].setdefault("config", {})["reachable"] = True
                if isinstance(payload.get("battery"), (int, float)):
                    self.res["sensors"][x]["config"]["battery"] = int(payload["battery"])
        action = payload.get("action")
        if action in (None, ""):
            return
        if retained:
            self.counters["retained_action"] += 1
            self._alert("retained_action", dev.ieee)
            return
        action = str(action)
        code = ACTIONS.get(dev.model, {}).get(action)
        rot = rotary_of(action, payload) if dev.model in ROTARY_MODELS else None
        sid = smap.get(f"{dev.ieee}/rotary" if rot is not None else f"{dev.ieee}/switch")
        if code is None and rot is None:
            self.counters["ingest_ignored" if action in IGNORED_ACTIONS.get(dev.model, frozenset())
                          else "ingest_unknown"] += 1
            return
        if sid is None or sid not in self.res["sensors"]:
            return
        s = self.res["sensors"][sid]
        now = self.clock.monotonic()
        last = self._rotary_last.get(dev.ieee)
        if rot is not None:
            self._rotary_last[dev.ieee] = now  # the dial's rhythm, kept while the gate is shut too
        self._sse("button" if rot is None else "rotary", {"id_v1": f"/sensors/{sid}", "event": action})
        if not self.enabled or self.gate() is not None:
            return  # an edge while the gate is shut is lost, never replayed
        st = s.setdefault("state", {})
        if rot is None:
            st["buttonevent"] = code
            fields: tuple[str, ...] = ("buttonevent",)
        else:
            rotation, ev = rot
            if ev is None:  # no `action_type`: start after >= 1 s idle, else repeat
                ev = 1 if last is None or now - last >= 1.0 else 2
            st.update({"rotaryevent": ev, "expectedrotation": rotation, "expectedeventduration": ROTARY_DURATION_MS})
            fields = ("rotaryevent", "expectedrotation", "expectedeventduration")
        st["lastupdated"] = self.localtime()
        changed = {("sensors", sid, "state", f) for f in (*fields, "lastupdated")}
        for a in changed:
            self._touch(a)
        with self.store.txn() as t:
            t.write("sensors", sid, s)
        self._persist_runtime(changed)
        self._evaluate(changed)

    def _motion_msg(self, dev: Device, payload: Mapping[str, Any]) -> None:
        smap = self.store.meta.get("sensormap") or {}
        ll = lightlevel_from(payload)
        if ll is not None and not ll[1]:
            self.counters["lightlevel_from_lux"] += 1  # rounded lux: set the device's `illuminance_raw` option
        occ = payload.get("occupancy")
        bat = payload.get("battery")
        if isinstance(bat, (int, float)):  # one battery, both v1 sensors, with or without a reading (no event)
            for kind in ("presence", "lightlevel"):
                bsid = smap.get(f"{dev.ieee}/{kind}")
                if bsid is not None and bsid in self.res["sensors"]:
                    self._set_sensor(bsid, "config", {"battery": int(bat)})
        due: list[tuple[str, str, Any]] = []
        for kind, fld, val in (("presence", "presence", occ if isinstance(occ, bool) else None),
                               ("lightlevel", "lightlevel", None if ll is None else ll[0])):
            sid = smap.get(f"{dev.ieee}/{kind}")
            if val is None or sid is None or sid not in self.res["sensors"]:
                continue
            s = self.res["sensors"][sid]
            st = s.setdefault("state", {})
            s.setdefault("config", {})["reachable"] = True
            if sid in self.rebase_levels:
                self.rebase_levels.discard(sid)
                if st.get(fld) == val:
                    continue  # baseline: same as the journaled value
            elif st.get(fld) == val:
                # Z2M (cache_state, its default) re-sends every cached attribute with each report: a temperature
                # or battery report repeats occupancy/illuminance unchanged. Not an event (no lastupdated, no eval).
                self._deferred_levels.pop(sid, None)  # back to the journaled value inside the window: nothing pends
                continue
            if self.enabled and self.window_open and self.mqtt_connected and self.z2m_online:
                self._deferred_levels[sid] = (dev.ieee, fld, val)  # evaluated when the baseline window closes
                continue
            due.append((sid, fld, val))
        self._levels(due)  # presence + light level of one report: both applied, then ONE evaluation

    def _levels(self, items: list[tuple[str, str, Any]]) -> None:
        if not items:
            return
        if not self.enabled:
            for sid, fld, val in items:
                self._set_sensor(sid, "state", {fld: val})  # folded (tiles stay live), never evaluated
            return
        if self.gate() is not None:
            return
        changed: set[Attr] = set()
        for sid, fld, val in items:
            changed |= self._set_sensor(sid, "state", {fld: val})
        self._persist_runtime(changed)
        self._evaluate(changed)

    # ------------------------------------------------------------------ virtual link button
    def open_link(self, seconds: float = 30.0) -> None:
        """`hue-bridge-ui-engine linkbutton --seconds N` (host-side, like the Hue Remote-API press)."""
        self.link_until = self.clock.monotonic() + seconds

    def link_open(self) -> bool:
        return self.clock.monotonic() < self.link_until

    def connect(self) -> None:
        if self.transport is not None:
            self.transport.connect(self.submit, self.on_transport)


class _Loop(Exception):
    pass


@dataclass(frozen=True)
class _Internal:
    """A rule action's principal: the rule's owner key_id (the write door's caller)."""

    key_id: str


class _NullTransport:
    def connect(self, on_message: Callable[[Message], None], on_state: Callable[[bool], None]) -> None:
        return None

    def publish(self, topic: str, payload: bytes) -> bool:
        return False

    def close(self) -> None:
        return None


class _MemKeys(KeyStore):
    def __init__(self) -> None:
        self.path = Path("/dev/null")
        self._keys = {}

    def _save(self) -> None:
        return None


def _check_alert(body: Mapping[str, Any], p: str) -> None:
    """`alert` is one of the v1 strings; a JSON array/object (or any other value) is error 7, before any write."""
    if "alert" in body and not (isinstance(body["alert"], str) and body["alert"] in ALERTS):
        raise V1Error(7, f"{p}/alert", "invalid value, alert, for parameter, alert")


def _hs_missing(body: Mapping[str, Any], st: Mapping[str, Any]) -> str | None:
    """A hue-only or sat-only write needs the other half from the mirror: the field that is missing, or None."""
    if "xy" in body:
        return None
    for have, other in (("hue", "sat"), ("sat", "hue")):
        if have in body and other not in body and not isinstance(st.get(other), int):
            return other
    return None


def _same(a: Any, b: Any) -> bool:
    if isinstance(a, list) and isinstance(b, list) and len(a) == len(b):
        try:
            return all(abs(float(x) - float(y)) <= 5e-4 for x, y in zip(a, b, strict=True))
        except (TypeError, ValueError):
            return a == b
    return bool(a == b)


OWNER_SHOWN = frozenset({"rules", "scenes", "resourcelinks"})  # the classes whose v1 body carries `owner`


def render(engine: Engine, cls: str, body: Mapping[str, Any], viewer: Principal) -> dict[str, Any]:
    """A stored body as `viewer` sees it: `_owner` -> `owner` (raw username to Hue Bridge UI's own keys,
    `opaque:<key_id>` to everyone else) on the owner-bearing classes; internal `_` keys dropped."""
    out: dict[str, Any] = {k: json.loads(json.dumps(v)) for k, v in body.items() if not str(k).startswith("_")}
    if cls in OWNER_SHOWN and "_owner" in body:
        out["owner"] = engine.keys.render(str(body["_owner"]), viewer)
    return out


__all__ += ["Principal", "render"]
