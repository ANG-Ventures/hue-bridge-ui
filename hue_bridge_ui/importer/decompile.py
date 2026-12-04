"""Decompile v1 rules into an `Automation` source. PURE: reads only its arguments.

    decompile(rules, sensors, *, automation_id, name) -> Decompiled

`rules` = `{rule id: v1 body}` (only `enabled` rules are imported: a disabled rule fires nothing, and the
trial leaves it as it is), `sensors` = `{sensor id: v1 body}` for every sensor the rules name. A CLIP
generic sensor among them is a MEMORY sensor (it becomes a `Virtual`).

Passes, in order:
  1. dead rules: a rule whose every action writes a memory sensor no live rule reads changes nothing
     observable (the iConnectHue `RstState` timers); it is listed in `Decompiled.dead`, not imported
  2. gate: a flag memory that starts true, every live rule requires true and none writes = `gated`
  3. hold synthesis (`compiler.py` "hold synth"): press-reset + 1 s arm of a status memory `h` ->
     `Button(..., native_hold=False)` with the hold / long / short gesture
  4. each remaining rule -> one `Behavior` (trigger + restrictions + actions)
  5. cycle: step behaviours `c eq k -> ...; c=(k+1)%n` plus an idle reset `c gt 0 + c ddx` -> `Cycle`
No model equivalent anywhere -> `ImportUnsupported(<construct>)`: the whole cluster refuses.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from hue_bridge_ui.core.address import REF_PREFIX
from hue_bridge_ui.core.buttons import GESTURE_CODES, TAP_CODES
from hue_bridge_ui.model.automation import (
    WEEKDAY_BITS, Action, Alert, Automation, Behavior, Button, Cycle, Dark, DarkIs, Daylight, DaylightIs,
    EnableSensor, FlagIs, Gesture, GroupIs, GroupPower, ModelError, Presence, PresenceIs, Program, Raw, RecallScene,
    Restriction, Rotary, RunAutomation, SetFlag, SetGroup, SetLight, SetVirtual, StepGroup, TimeWindow, Toggle,
    Trigger, Virtual, VirtualFlag, VirtualIs, VirtualValue, Wait,
)

__all__ = ["Decompiled", "ImportUnsupported", "decompile", "is_memory", "normal_form"]

_CLIP_MEMORY = ("CLIPGenericStatus", "CLIPGenericFlag")
_VNAME = re.compile(r"^[a-z][a-z0-9_]{0,15}$")
_PT = re.compile(r"^PT(\d\d):(\d\d):(\d\d)$")
_WINDOW = re.compile(r"^(?:W(\d{1,3})/)?T(\d\d:\d\d:\d\d)/T(\d\d:\d\d:\d\d)$")
_GESTURE_OF = {v: Gesture(k) for k, v in GESTURE_CODES.items()}
_TAP_BUTTON = {v: k for k, v in TAP_CODES.items()}
_LIGHT_SET = frozenset({"on", "bri", "ct", "xy", "hue", "sat", "transitiontime"})
_STEP = frozenset({"bri_inc", "ct_inc", "transitiontime"})
_RAW_OK = frozenset({"on", "bri", "bri_inc", "ct", "ct_inc", "xy", "hue", "sat", "transitiontime", "alert", "scene"})


# the only method an imported rule action may carry (a rule body's field, not an HTTP request of ours)
_RULE_METHOD = "PUT"


class ImportUnsupported(Exception):
    """`IMPORT_UNSUPPORTED:<construct>`: no model equivalent; the whole cluster refuses, nothing is written."""

    def __init__(self, construct: str, detail: str = "") -> None:
        super().__init__(f"IMPORT_UNSUPPORTED:{construct}" + (f": {detail}" if detail else ""))
        self.construct = construct
        self.detail = detail


@dataclass(frozen=True, slots=True)
class Decompiled:
    source: Automation
    live: tuple[str, ...]  # rule ids the source reproduces
    dead: tuple[str, ...]  # enabled rules that change nothing observable (not imported)
    memory: Mapping[str, str] = field(default_factory=dict)  # memory sensor id -> virtual name


def is_memory(body: Mapping[str, Any]) -> bool:
    return body.get("type") in _CLIP_MEMORY


@dataclass(frozen=True, slots=True)
class _C:
    sensor: str  # sensor id or group id ("" for config)
    cls: str  # sensors | groups | config
    field: str
    op: str
    value: str | None

    @property
    def key(self) -> tuple[str, str, str]:
        return (self.cls, self.sensor, self.field)


def _cond(c: Mapping[str, Any]) -> _C:
    addr = str(c.get("address", ""))
    parts = addr.strip("/").split("/")
    v = c.get("value")
    if addr == "/config/localtime":
        return _C("", "config", "localtime", str(c.get("operator")), None if v is None else str(v))
    if len(parts) == 4 and parts[0] in ("sensors", "groups") and parts[2] == "state":
        return _C(parts[1], parts[0], parts[3], str(c.get("operator")), None if v is None else str(v))
    raise ImportUnsupported("condition_address", addr)


def _bool(v: str | None) -> bool:
    if v == "true":
        return True
    if v == "false":
        return False
    raise ImportUnsupported("condition_value", repr(v))


def _int(v: Any, what: str) -> int:
    try:
        return int(str(v))
    except ValueError:
        raise ImportUnsupported(what, repr(v)) from None


def _secs(pt: str | None) -> int:
    m = _PT.match(pt or "")
    if m is None:
        raise ImportUnsupported("ddx_value", repr(pt))
    return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3))


def _sensor_of(address: str) -> str | None:
    parts = str(address).strip("/").split("/")
    return parts[1] if len(parts) >= 2 and parts[0] == "sensors" else None


class _Dc:
    def __init__(self, rules: Mapping[str, Mapping[str, Any]], sensors: Mapping[str, Mapping[str, Any]]) -> None:
        self.rules = {rid: r for rid, r in rules.items() if r.get("status") == "enabled"}
        self.sensors = sensors
        self.mem = {sid for sid, b in sensors.items() if is_memory(b)}
        self.names: dict[str, str] = {}
        self.gate: str | None = None

    # ------------------------------------------------------------------ helpers
    def conds(self, rid: str) -> list[_C]:
        return [_cond(c) for c in self.rules[rid].get("conditions") or []]

    def acts(self, rid: str) -> list[Mapping[str, Any]]:
        return list(self.rules[rid].get("actions") or [])

    def name(self, sid: str) -> str:
        if sid not in self.names:
            sym = sid[len(REF_PREFIX):] if sid.startswith(REF_PREFIX) else ""
            if sid == self.gate:
                self.names[sid] = "gate"
                return "gate"
            sym = sym[2:] if sym.startswith("v_") else sym
            cand = sym if _VNAME.match(sym) and sym != "gate" else f"m{re.sub(r'[^a-z0-9]', '', sid.lower())}"[:16]
            while cand in self.names.values():
                cand = (cand[:14] + f"{len(self.names) % 100:02d}")
            self.names[sid] = cand
        return self.names[sid]

    def at(self, sid: str) -> str:
        return "@" + self.name(sid) if sid in self.mem else sid

    def mem_writes(self, rid: str) -> set[str] | None:
        """Memory sensors whose `state` this rule's actions write, or None if it writes anything else (a
        `config` write, a light, a group: observable)."""
        out: set[str] = set()
        for a in self.acts(rid):
            addr = str(a.get("address", ""))
            s = _sensor_of(addr)
            if s is None or s not in self.mem or not addr.rstrip("/").endswith("/state"):
                return None
            out.add(s)
        return out

    def mem_reads(self, rid: str) -> set[str]:
        return {c.sensor for c in self.conds(rid) if c.cls == "sensors" and c.sensor in self.mem}

    # ------------------------------------------------------------------ 1 dead rules
    def liveness(self) -> tuple[list[str], list[str]]:
        live: set[str] = set()
        read: set[str] = set()
        changed = True
        while changed:
            changed = False
            for rid in self.rules:
                if rid in live:
                    continue
                w = self.mem_writes(rid)
                if w is None or w & read:
                    live.add(rid)
                    read |= self.mem_reads(rid)
                    changed = True
        order = sorted(self.rules, key=_order)
        return [r for r in order if r in live], [r for r in order if r not in live]


def _order(rid: str) -> tuple[str, int, str]:
    """Natural order: `9` < `10`, `$ref:r2` < `$ref:r10` (a plan's rules in emit order)."""
    m = re.match(r"^(.*?)(\d+)$", rid)
    return (m.group(1), int(m.group(2)), "") if m else (rid, -1, rid)


def _restriction(dc: _Dc, c: _C) -> Restriction:
    if c.cls == "config":
        m = _WINDOW.match(c.value or "") if c.op == "in" else None
        if m is None:
            raise ImportUnsupported("condition:localtime", f"{c.op} {c.value}")
        mask = None if m.group(1) is None else int(m.group(1))
        days = () if mask is None else tuple(d for d, bit in WEEKDAY_BITS.items() if mask & bit)
        return TimeWindow(m.group(2), m.group(3), days)
    if c.cls == "groups" and c.field == "any_on" and c.op == "eq":
        return GroupIs(c.sensor, _bool(c.value))
    if c.cls == "sensors":
        s = dc.at(c.sensor)
        if c.field == "presence" and c.op == "eq":
            return PresenceIs(s, _bool(c.value))
        if c.field == "dark" and c.op == "eq":
            return DarkIs(s, _bool(c.value))
        if c.field == "daylight" and c.op == "eq":
            return DaylightIs(s, _bool(c.value))
        if c.field == "status" and c.op in ("eq", "gt", "lt"):
            return VirtualIs(s, c.op, _int(c.value, "condition_value"))
        if c.field == "flag" and c.op == "eq":
            return FlagIs(s, _bool(c.value))
    raise ImportUnsupported(f"condition:{c.op}", f"/{c.cls}/{c.sensor}/state/{c.field}")


def _trigger(dc: _Dc, rid: str, conds: list[_C],
             holds: Mapping[tuple[str, int], str]) -> tuple[Trigger, list[_C]]:
    """(trigger, the conditions left for restrictions)."""
    edges = [c for c in conds if c.op in ("dx", "ddx")]
    if len(edges) != 1:
        raise ImportUnsupported("trigger_edges", f"rule {rid}: {len(edges)} dx/ddx conditions")
    e = edges[0]
    rest = [c for c in conds if c is not e]
    after = _secs(e.value) if e.op == "ddx" else 0

    def take(pred: Any) -> _C | None:
        hit = [c for c in rest if pred(c)]
        if len(hit) != 1:
            return None
        rest.remove(hit[0])
        return hit[0]

    if e.cls == "groups" and e.field == "any_on" and e.op == "dx":
        v = take(lambda c: c.key == e.key and c.op == "eq")
        if v is not None:
            return GroupPower(e.sensor, _bool(v.value)), rest
    if e.cls == "sensors" and e.field in ("presence", "dark", "daylight"):
        v = take(lambda c: c.key == e.key and c.op == "eq")
        if v is not None:
            s = dc.at(e.sensor)
            val = _bool(v.value)
            if e.field == "presence":
                return Presence(s, val, after), rest
            return (Dark(s, val, after) if e.field == "dark" else Daylight(s, val, after)), rest
    if e.cls == "sensors" and e.field == "lastupdated":
        s = e.sensor
        if s in dc.mem:
            st = take(lambda c: c.sensor == s and c.field == "status" and c.op == "eq")
            if st is not None:
                return VirtualValue(dc.at(s), _int(st.value, "condition_value"), after), rest
            fl = take(lambda c: c.sensor == s and c.field == "flag" and c.op == "eq")
            if fl is not None:
                return VirtualFlag(dc.at(s), _bool(fl.value), after), rest
            raise ImportUnsupported("trigger:memory", f"rule {rid}")
        be = take(lambda c: c.sensor == s and c.field == "buttonevent" and c.op == "eq")
        if be is not None:
            code = _int(be.value, "buttonevent")
            tap = str((dc.sensors.get(s) or {}).get("modelid", "")).upper() == "ZGPSWITCH"
            if tap and e.op == "dx" and code in _TAP_BUTTON:
                return Button(s, _TAP_BUTTON[code], Gesture.press), rest
            b, g = divmod(code, 1000)
            if not 1 <= b <= 9 or g not in _GESTURE_OF:
                raise ImportUnsupported("buttonevent", str(code))
            gesture = _GESTURE_OF[g]
            zgp = str((dc.sensors.get(s) or {}).get("type", "")).startswith("ZGP")
            h = holds.get((s, b))
            if h is not None:
                synth = None if zgp else False  # the compiler infers a synthesised hold on a ZGP switch
                if gesture is Gesture.press and e.op == "ddx" and after == 1:
                    return Button(s, b, Gesture.hold, native_hold=synth), rest
                if gesture is Gesture.short_release and e.op == "dx":
                    guards = [c for c in rest if c.sensor == h]
                    if guards:
                        hv = guards[0]
                        if len(guards) != 1 or hv.field != "status" or hv.op != "eq" or hv.value not in ("0", "1"):
                            raise ImportUnsupported("not_round_trippable:hold_state", f"rule {rid}")
                        rest.remove(hv)
                        return Button(s, b, Gesture.long_release if hv.value == "1" else Gesture.short_release,
                                      native_hold=synth), rest
            if e.op != "dx":
                raise ImportUnsupported("trigger:button_delay", f"rule {rid}")
            # a native gesture code: native hold is inferred for every non-ZGP switch (and moot for a press)
            return Button(s, b, gesture, native_hold=True if zgp and gesture is not Gesture.press else None), rest
        rot = [c for c in rest if c.sensor == s and c.field == "expectedrotation"]
        if rot and e.op != "dx":
            raise ImportUnsupported("not_round_trippable:rotary_delay", f"rule {rid}")
        if rot:
            if len(rot) != 1 or rot[0].value != "0" or rot[0].op not in ("gt", "lt"):
                raise ImportUnsupported("trigger:rotary_range", f"rule {rid}")
            rest.remove(rot[0])
            return Rotary(s, rot[0].op == "gt"), rest
    raise ImportUnsupported("trigger", f"rule {rid}: {e.op} on /{e.cls}/{e.sensor}/state/{e.field}")


def _action(dc: _Dc, a: Mapping[str, Any]) -> Action:
    addr = str(a.get("address", ""))
    if str(a.get("method", _RULE_METHOD)).upper() != _RULE_METHOD:
        raise ImportUnsupported("action_method", str(a.get("method")))
    body = a.get("body")
    if not isinstance(body, Mapping) or not body:
        raise ImportUnsupported("action_body", addr)
    keys = set(body)
    parts = addr.strip("/").split("/")
    if len(parts) == 3 and parts[0] == "groups" and parts[2] == "action":
        g = parts[1]
        tt = body.get("transitiontime")
        if "scene" in keys and keys <= {"scene", "transitiontime"}:
            return RecallScene(g, str(body["scene"]), tt)
        if keys <= _STEP and keys & {"bri_inc", "ct_inc"}:
            return StepGroup(g, body.get("bri_inc"), body.get("ct_inc"), tt)
        if keys == {"alert"} and body["alert"] in ("select", "lselect"):
            return Alert(g, body["alert"] == "lselect")
        if keys <= _LIGHT_SET and keys - {"transitiontime"}:
            return SetGroup(g, body.get("on"), body.get("bri"), body.get("ct"), _xy(body.get("xy")), body.get("hue"),
                            body.get("sat"), tt)
        if keys <= _RAW_OK:
            return Raw(addr, body)
        raise ImportUnsupported("action_keys", f"{addr} {sorted(keys)}")
    if len(parts) == 3 and parts[0] == "lights" and parts[2] == "state":
        if keys <= _LIGHT_SET and keys - {"transitiontime"}:
            return SetLight(parts[1], body.get("on"), body.get("bri"), body.get("ct"), _xy(body.get("xy")),
                            body.get("hue"), body.get("sat"), body.get("transitiontime"))
        if keys <= _RAW_OK - {"scene"}:
            return Raw(addr, body)
        raise ImportUnsupported("action_keys", f"{addr} {sorted(keys)}")
    if len(parts) == 3 and parts[0] == "sensors":
        sid = parts[1]
        if sid not in dc.mem:
            raise ImportUnsupported("action:foreign_sensor", addr)
        if parts[2] == "state" and keys == {"status"}:
            return SetVirtual(dc.at(sid), _int(body["status"], "action_value"))
        if parts[2] == "state" and keys == {"flag"} and isinstance(body["flag"], bool):
            return SetFlag(dc.at(sid), body["flag"])
        if parts[2] == "config" and keys == {"on"} and isinstance(body["on"], bool):
            return EnableSensor(dc.at(sid), body["on"])
    if parts and parts[0] == "schedules":
        raise ImportUnsupported("action:schedule", addr)
    if parts and parts[0] == "scenes":
        raise ImportUnsupported("action:scene_store", addr)
    raise ImportUnsupported("action", addr)


def _xy(v: Any) -> tuple[float, float] | None:
    if v is None:
        return None
    if isinstance(v, (list, tuple)) and len(v) == 2:
        return (float(v[0]), float(v[1]))
    raise ImportUnsupported("action_value", f"xy {v!r}")


def _holds(dc: _Dc, live: list[str]) -> tuple[dict[tuple[str, int], str], set[str]]:
    """Synthesised-hold memories: `{(sensor, button): h}` and the reset/arm rules they consume."""
    out: dict[tuple[str, int], str] = {}
    consumed: set[str] = set()
    for h in sorted(dc.mem):
        if dc.sensors[h].get("type") != "CLIPGenericStatus":
            continue
        writers = [r for r in live if any(_sensor_of(str(a.get("address", ""))) == h for a in dc.acts(r))]
        reset = arm = None
        for r in writers:
            cs, acts = dc.conds(r), dc.acts(r)
            if len(acts) != 1 or acts[0].get("body") not in ({"status": 0}, {"status": 1}) or len(cs) != 2:
                break
            be = next((c for c in cs if c.field == "buttonevent" and c.op == "eq"), None)
            lu = next((c for c in cs if c.field == "lastupdated"), None)
            if be is None or lu is None or be.sensor != lu.sensor or _int(be.value, "buttonevent") % 1000:
                break
            key = (be.sensor, _int(be.value, "buttonevent") // 1000)
            if acts[0]["body"] == {"status": 0} and lu.op == "dx":
                reset = (r, key)
            elif acts[0]["body"] == {"status": 1} and lu.op == "ddx" and lu.value == "PT00:00:01":
                arm = (r, key)
        else:
            if len(writers) == 2 and reset is not None and arm is not None and reset[1] == arm[1]:
                out[reset[1]] = h
                consumed |= {reset[0], arm[0]}
    return out, consumed


@dataclass
class _Prog:
    rid: str
    trigger: Trigger
    restrictions: list[Restriction]
    actions: list[Action]


def _last_set(p: _Prog, mem: str) -> int | None:
    last = p.actions[-1] if p.actions else None
    return last.value if isinstance(last, SetVirtual) and last.sensor == mem else None


def _fold_waits(progs: list[_Prog], stage_mems: set[str]) -> list[_Prog]:
    """`s0: trigger -> A_0 + w=1`, `s_k: w eq k for PT -> A_k + w=k+1 (last: 0)` -> one Behavior with Waits
    (compiler "wait"). A stage memory nothing else reads or writes."""
    out: list[_Prog] = []
    by_stage: dict[tuple[str, int], _Prog] = {}
    for p in progs:
        t = p.trigger
        if isinstance(t, VirtualValue) and t.sensor in stage_mems and t.after_s and not p.restrictions:
            by_stage[(t.sensor, t.value)] = p
    used: set[str] = set()
    for p in progs:
        if p.rid in used:
            continue
        w = next((m for m in stage_mems if _last_set(p, m) == 1 and not isinstance(p.trigger, VirtualValue)), None)
        if w is None:
            out.append(p)
            continue
        acts: list[Action] = list(p.actions[:-1])
        k = 1
        chain: list[str] = []
        while True:
            nxt = by_stage.get((w, k))
            if nxt is None:
                raise ImportUnsupported("wait_chain", f"stage memory {w} at step {k}")
            assert isinstance(nxt.trigger, VirtualValue)
            acts.append(Wait(nxt.trigger.after_s))
            acts.extend(nxt.actions[:-1])
            chain.append(nxt.rid)
            v = _last_set(nxt, w)
            if v == 0:
                break
            if v != k + 1:
                raise ImportUnsupported("wait_chain", f"stage memory {w} at step {k}")
            k += 1
        used |= set(chain)
        out.append(_Prog(p.rid, p.trigger, p.restrictions, acts))
    return [p for p in out if p.rid not in used]


def _toggle_half(p: _Prog) -> tuple[str, bool] | None:
    """`(group, any_on value)` when `p` is half of a compiled toggle: `any_on eq v` -> `{on: not v}`."""
    if len(p.actions) != 1:
        return None
    a = p.actions[0]
    if not isinstance(a, SetGroup) or a.on is None:
        return None
    gi = [r for r in p.restrictions if isinstance(r, GroupIs) and r.group == a.group]
    if len(gi) != 1 or a.on == gi[0].on:
        return None
    if any(getattr(a, f) is not None for f in ("bri", "ct", "xy", "hue", "sat", "transitiontime")):
        return None
    return (a.group, gi[0].on)


def _fold_toggles(progs: list[_Prog]) -> list[_Prog | Behavior]:
    out: list[_Prog | Behavior] = []
    used: set[str] = set()
    for i, p in enumerate(progs):
        if p.rid in used:
            continue
        h = _toggle_half(p)
        if h is not None:
            rest = [r for r in p.restrictions if not isinstance(r, GroupIs) or r.group != h[0]]
            # only the NEXT program: folding across an intervening rule would move this half's action ahead of
            # it, and the group's final state can differ
            nxt = progs[i + 1] if i + 1 < len(progs) else None
            mate = nxt if (nxt is not None and nxt.rid not in used and nxt.trigger == p.trigger
                           and _toggle_half(nxt) == (h[0], not h[1])
                           and [r for r in nxt.restrictions if not isinstance(r, GroupIs) or r.group != h[0]] == rest) \
                else None
            if mate is not None:
                used |= {p.rid, mate.rid}
                out.append(Behavior(p.trigger, (Toggle(h[0]),), tuple(rest)))
                continue
        out.append(p)
    return out


def _fold_cycles(progs: list[_Prog | Behavior], cyc_mems: set[str],
                 resets: Mapping[str, tuple[str, int]]) -> list[Program]:
    """`trigger + c eq k -> A_k + c=(k+1)%n` for k in 0..n-1 (+ an idle reset) -> `Cycle` (compiler "cycle")."""
    out: list[Program] = []
    groups: dict[str, list[int]] = {}
    for i, p in enumerate(progs):
        if isinstance(p, _Prog):
            for r in p.restrictions:
                if isinstance(r, VirtualIs) and r.op == "eq" and r.sensor in cyc_mems:
                    groups.setdefault(r.sensor, []).append(i)
    folded: dict[int, Program] = {}
    used: set[int] = set()
    for c, idx in groups.items():
        n = len(idx)
        steps: dict[int, tuple[Action, ...]] = {}
        base: tuple[Trigger, tuple[Restriction, ...]] | None = None
        ok = 2 <= n <= 10
        for i in idx:
            p = progs[i]
            assert isinstance(p, _Prog)
            k = next(r.value for r in p.restrictions if isinstance(r, VirtualIs) and r.sensor == c and r.op == "eq")
            others = tuple(r for r in p.restrictions if not (isinstance(r, VirtualIs) and r.sensor == c))
            if _last_set(p, c) != (k + 1) % max(n, 1) or k in steps or base not in (None, (p.trigger, others)):
                ok = False
                break
            base = (p.trigger, others)
            steps[k] = tuple(p.actions[:-1])
        if not ok or base is None or sorted(steps) != list(range(n)) or any(not x for x in steps.values()):
            raise ImportUnsupported("cycle", f"memory {c}: steps do not form a cycle")
        reset = resets.get(c)
        folded[min(idx)] = Cycle(base[0], tuple(steps[k] for k in range(n)), base[1],
                                 None if reset is None else reset[1])
        used |= set(idx)
    for c in resets:
        if c not in groups:
            raise ImportUnsupported("cycle", f"reset of {c} without a cycle")
    for i, p in enumerate(progs):
        if i in folded:
            out.append(folded[i])
        elif i not in used:
            out.append(p if isinstance(p, Behavior) else Behavior(p.trigger, tuple(p.actions), tuple(p.restrictions)))
    return out


def _mem_role(dc: _Dc, live: list[str], m: str) -> str:
    """How a status memory is used, judged from the whole rule set:
    `stage` (only `Wait` chains), `cycle` (only step selection + increments), else `virtual`."""
    sym = m[len(REF_PREFIX):] if m.startswith(REF_PREFIX) else ""
    if re.fullmatch(r"w\d+", sym):
        return "stage"
    if re.fullmatch(r"c\d+", sym):
        return "cycle"
    return "virtual"


def decompile(rules: Mapping[str, Mapping[str, Any]], sensors: Mapping[str, Mapping[str, Any]], *,
              automation_id: str, name: str) -> Decompiled:
    dc = _Dc(rules, sensors)
    if not dc.rules:
        raise ImportUnsupported("empty", "no enabled rule")
    # a disabled memory reads null and a rule may test exactly that; the model has no disabled memory (every
    # Virtual, hold, stage and gate memory is created enabled), so the cluster refuses rather than lose it
    for m in sorted(dc.mem, key=_order):
        if (dc.sensors[m].get("config") or {}).get("on") is False:
            raise ImportUnsupported("not_round_trippable:disabled_memory", f"/sensors/{m}")
    live, dead = dc.liveness()
    holds, consumed = _holds(dc, live)
    rest_rules = [r for r in live if r not in consumed]
    # 2 gate: a flag memory that starts true and every remaining live rule requires true
    for f in sorted(dc.mem):
        b = dc.sensors[f]
        if b.get("type") != "CLIPGenericFlag" or (b.get("state") or {}).get("flag") is not True:
            continue
        # the gate folds only when its ONLY condition in every rule is `flag eq true`: any other condition on it
        # would be erased with the gating predicate
        if rest_rules and all([(c.field, c.op, c.value) for c in dc.conds(r) if c.cls == "sensors" and c.sensor == f]
                              == [("flag", "eq", "true")] for r in rest_rules):
            dc.gate = f
            break
    gate = dc.gate
    progs: list[_Prog] = []
    resets: dict[str, tuple[str, int]] = {}
    dropped: list[str] = []
    for rid in rest_rules + dead:
        conds = [c for c in dc.conds(rid) if not (gate is not None and c.cls == "sensors" and c.sensor == gate
                                                     and (c.field, c.op, c.value) == ("flag", "eq", "true"))]
        acts = dc.acts(rid)
        # a cycle's idle reset: `c gt 0` + `c.lastupdated ddx PT` -> c = 0
        if len(conds) == 2 and len(acts) == 1 and acts[0].get("body") == {"status": 0}:
            gt = next((c for c in conds if c.field == "status" and c.op == "gt" and c.value == "0"), None)
            dd = next((c for c in conds if c.field == "lastupdated" and c.op == "ddx"), None)
            tgt = _sensor_of(str(acts[0].get("address", "")))
            if gt is not None and dd is not None and gt.sensor == dd.sensor == tgt and tgt in dc.mem \
                    and _mem_role(dc, live, tgt) == "cycle":
                resets[dc.at(tgt)] = (rid, _secs(dd.value))
                continue
        try:
            trig, rest = _trigger(dc, rid, conds, holds)
            p = _Prog(rid, trig, [_restriction(dc, c) for c in rest], [_action(dc, a) for a in acts])
        except ImportUnsupported:
            if rid in dead:
                dropped.append(rid)  # changes nothing observable and has no model form: not imported
                continue
            raise
        progs.append(p)
    roles = {m: _mem_role(dc, live, m) for m in dc.mem}
    progs = _fold_waits(progs, {dc.at(m) for m, r in roles.items() if r == "stage"})
    programs = _fold_cycles(_fold_toggles(progs), {dc.at(m) for m, r in roles.items() if r == "cycle"}, resets)
    if gate is not None:
        programs = [_ungate(p, "@" + dc.name(gate)) for p in programs]
    named = {dc.at(m) for m in dc.mem}
    referenced = _virtual_refs(programs) & named
    hidden = {dc.at(m) for m, r in roles.items() if r != "virtual"} | set(map(dc.at, holds.values()))
    if gate is not None:
        hidden.add("@gate")
    virtuals = []
    for m in sorted(dc.mem, key=_order):
        if dc.at(m) not in referenced or dc.at(m) in hidden:
            continue
        b = dc.sensors[m]
        flag = b.get("type") == "CLIPGenericFlag"
        st = b.get("state") or {}
        init = st.get("flag") if flag else st.get("status")
        virtuals.append(Virtual(dc.name(m), flag, int(bool(init)) if flag else (init if isinstance(init, int) else 0)))
    try:
        src = Automation(automation_id, name, tuple(programs), (), gate is not None, tuple(virtuals))
    except ModelError as e:
        raise ImportUnsupported("model", str(e)) from None
    kept = [r for r in rest_rules + dead if r not in dropped]
    return Decompiled(src, tuple(kept) + tuple(sorted(consumed, key=_order)), tuple(dropped),
                      {m: dc.name(m) for m in sorted(dc.mem, key=_order) if dc.at(m) in referenced})


def _ungate(p: Program, gate: str) -> Program:
    """`SetFlag(@gate, v)` is how a compiled `RunAutomation` reads back."""
    def fix(a: Action) -> Action:
        return RunAutomation(gate, a.flag) if isinstance(a, SetFlag) and a.sensor == gate else a
    if isinstance(p, Behavior):
        return Behavior(p.trigger, tuple(fix(a) for a in p.actions), p.restrictions)
    return Cycle(p.trigger, tuple(tuple(fix(a) for a in s) for s in p.steps), p.restrictions, p.reset_after_s)


def _virtual_refs(programs: list[Program]) -> set[str]:
    out: set[str] = set()

    def note(x: Any) -> None:
        for f in ("sensor", "gate_sensor"):
            v = getattr(x, f, None)
            if isinstance(v, str) and v.startswith("@"):
                out.add(v)
    for p in programs:
        note(p.trigger)
        for r in p.restrictions:
            note(r)
        for a in (p.actions if isinstance(p, Behavior) else tuple(x for s in p.steps for x in s)):
            note(a)
    return out


def _act_sensors(dc: _Dc, rid: str) -> set[str]:
    return {s for a in dc.acts(rid) if (s := _sensor_of(str(a.get("address", "")))) is not None}


_DAY_ORDER = tuple(WEEKDAY_BITS)


def normal_form(a: Automation, sensor_type: Mapping[str, str]) -> dict[str, Any]:
    """The source as the compiler sees it (the round-trip's "normalised" identity): weekdays in calendar
    order, a button's `native_hold` resolved the way the compiler resolves it (from `sensor_type`, sensor
    id -> v1 type; moot, so dropped, for a press). Everything else is `to_json` as is."""
    from hue_bridge_ui.model.automation import to_json

    def fix(o: Any) -> Any:
        if isinstance(o, list):
            return [fix(x) for x in o]
        if not isinstance(o, dict):
            return o
        o = {k: fix(v) for k, v in o.items()}
        if o.get("kind") == "time_window" and "weekdays" in o:
            o["weekdays"] = sorted(o["weekdays"], key=_DAY_ORDER.index)
        if o.get("kind") == "button":
            nh = o.pop("native_hold", None)
            if o.get("gesture") != "press":
                sid = str(o.get("sensor", ""))
                o["native_hold"] = nh if nh is not None else (
                    True if sid.startswith("@") else not str(sensor_type.get(sid, "")).startswith("ZGP"))
        return o
    out: dict[str, Any] = fix(to_json(a))
    return out
