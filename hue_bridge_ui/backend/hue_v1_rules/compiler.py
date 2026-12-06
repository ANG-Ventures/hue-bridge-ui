"""`HueV1RulesBackend` compiler: Automation -> v1 rules + CLIP memory sensors.

`compile_automation(source, view)` is PURE: it reads only its arguments (no socket, file,
clock, randomness); `tests/compiler/test_purity.py` runs every golden under a fixture that
makes all of those raise. Output is deterministic for a given (source, view).

Compiled patterns (measured shapes, bridge API 1.78):
  button       buttonevent eq <b><gesture> + lastupdated dx
  hold synth   (switch without native hold) per (sensor, button) memory `h<k>`:
                 press  -> h=0                          [buttonevent eq b000 + lastupdated dx]
                 arm    -> h=1 + hold actions           [buttonevent eq b000 + lastupdated ddx PT00:00:01]
                 release-after-hold  -> long actions    [buttonevent eq b002 + dx + h eq 1]
                 release-before-hold -> short actions   [buttonevent eq b002 + dx + h eq 0]
  cycle        memory `c<k>` (status); step i: trigger + c eq i -> actions + c=(i+1) mod n;
               reset_after: c gt 0 + c.lastupdated ddx -> c=0
  wait         memory `w<k>` (status); segment 0 at the trigger sets w=1; segment i:
               w eq i + w.lastupdated ddx PT<wait> -> actions + w=i+1 (last: w=0)
  countdown    sensor trigger with after_s: <field> eq v + <field> ddx PT<after_s>
  window       /config/localtime in [W<mask>/]Thh:mm:ss/Thh:mm:ss (bridge clock; wraps midnight)
  toggle       two rules, any_on eq false -> on:true / any_on eq true -> on:false
  gate         memory flag `gate` (starts true); every rule carries gate.flag eq true
  clock        (v0.2) per clock trigger: memory `k<n>` (the clock sensor) + schedule `t<n>`
               PUT /api/key:sched@<g>/sensors/k<n>/state {status:1} at `localtime` (F1..F5);
               the program's rule triggers on k<n>.lastupdated dx (a same-value write moves it)
A same-value write to a CLIP status does NOT fire `status dx` (measured on a test bridge,
2026-10-31), so value triggers on memory use `lastupdated dx`.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

from hue_bridge_ui.backend import BridgeView, CompiledPlan, CompileError, PlanOp, Reason
from hue_bridge_ui.capacity import RESERVE
from hue_bridge_ui.core.address import (
    REF_PREFIX, Address, AddressError, Class, Resource, canonical, key_token, localtime_form, parse,
)
from hue_bridge_ui.core.buttons import TAP_CODES, buttonevent
from hue_bridge_ui.core.bundle import BUNDLE_LINK_CAP, bundle_body, bundle_problems
from hue_bridge_ui.core.ownership import Ownership, classify
from hue_bridge_ui.core.receipts import OpKind
from hue_bridge_ui.core.refs import (
    COMPILED_CONDITIONS, OUR_SCHEDULE_LABELS, UNBOUNDED_FORMS, RefKind, RefsError, check_compiled,
    check_compiled_schedule, check_targets, embed_violations, refs,
)
from hue_bridge_ui.core.tag import NAME_MAX, TAG_LEN, tag_of
from hue_bridge_ui.core.volatility import VOLATILE_V2_VERSION, light_fields
from hue_bridge_ui.model.automation import (
    Action, Alert, At, Automation, Behavior, Button, Clock, Cycle, Every, On, Dark, DarkIs, Daylight, DaylightIs, EnableSensor, FadeOff,
    FlagIs, Gesture, GroupIs, GroupPower, Presence, PresenceIs, Program, Raw, RecallScene, Restriction, Rotary,
    RunAutomation, SetFlag, SetGroup, SetLight, SetVirtual, StepGroup, TimeWindow, Toggle, Trigger, VirtualFlag,
    VirtualIs, VirtualValue, Wait, WEEKDAY_BITS, thaw_json, to_json,
)

__all__ = ["EFFECT_TABLE", "EXTERNAL_ONLY", "HUMAN_NAME_MAX", "MAX_ACTIONS", "MAX_CONDITIONS", "READABLE", "check_cycles",
           "compile_automation", "find_cycle", "produced_fields", "uniqueid_for"]

HUMAN_NAME_MAX = NAME_MAX - TAG_LEN - 1  # the writer appends " ha:XXXXXX"
MAX_CONDITIONS = 8
MAX_ACTIONS = 8
# Friends-of-Hue (ZGP) switches report press/release only: their hold is synthesised
_NO_NATIVE_HOLD_PREFIXES = ("ZGP",)
_MEMORY_MODEL = "HueBridgeUIMemory"

Cond = dict[str, Any]
Act = dict[str, Any]


def _pt(seconds: int) -> str:
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"PT{h:02d}:{m:02d}:{s:02d}"


def _b(v: bool) -> str:
    return "true" if v else "false"


def uniqueid_for(automation_id: str, sym: str) -> str:
    """Deterministic CLIP `uniqueid` (<= 32 chars: the 14-char prefix + 18 hex) for a memory sensor of an automation."""
    h = hashlib.sha256(f"{automation_id}/{sym}".encode()).hexdigest()[:18]
    return f"hue-bridge-ui-{h}"


@dataclass
class _Rule:
    role: str
    conditions: list[Cond]
    actions: list[Act]


@dataclass
class _Ctx:
    src: Automation
    view: BridgeView
    memory: dict[str, tuple[str, bool, int]] = field(default_factory=dict)  # sym -> (role, flag, initial)
    rules: list[_Rule] = field(default_factory=list)
    holds: dict[tuple[str, int], str] = field(default_factory=dict)  # (sensor, button) -> h sym
    counter: dict[str, int] = field(default_factory=dict)
    schedules: list[tuple[str, str, str]] = field(default_factory=list)  # (sym, clock sensor sym, localtime)

    def mem(self, prefix: str, role: str, *, flag: bool = False, initial: int = 0) -> str:
        n = self.counter.get(prefix, 0)
        self.counter[prefix] = n + 1
        sym = f"{prefix}{n}"
        self.memory[sym] = (role, flag, initial)
        return sym

    def sensor(self, sid: str) -> str:
        """`@name` -> `$ref:v_name`; `@gate` -> `$ref:gate`; a bridge id stays."""
        if not sid.startswith("@"):
            return sid
        name = sid[1:]
        if name == "gate":
            if not self.src.gated:
                raise CompileError(Reason.MISSING, "@gate used but the automation is not gated")
            return REF_PREFIX + "gate"
        if f"v_{name}" not in self.memory:
            raise CompileError(Reason.MISSING, f"virtual @{name} is not declared")
        return REF_PREFIX + f"v_{name}"

    def typed(self, sid: str, *, flag: bool, what: str) -> str:
        """`sensor()` for a use that reads or writes ONE field: `flag` of a CLIPGenericFlag, `status`
        of a CLIPGenericStatus. A declared virtual (or `@gate`) of the other type is refused: the PUT
        or condition would name a field that sensor does not have."""
        out = self.sensor(sid)
        if sid.startswith("@"):
            sym = out[len(REF_PREFIX):]
            is_flag = self.memory[sym][1]
            if is_flag is not flag:
                raise CompileError(Reason.UNSUPPORTED, f"{what} on {sid}: it is a "
                                   f"{'flag' if is_flag else 'status (integer)'} virtual")
        return out


# --------------------------------------------------------------------------- conditions
_ALL_DAYS = sum(WEEKDAY_BITS.values())  # 127: every day, so the start-day rule cannot bite

def _restriction(c: _Ctx, r: Restriction) -> Cond:
    match r:
        case TimeWindow():
            mask = r.mask
            if mask is not None and mask != _ALL_DAYS and r.start > r.end:
                # the bridge tests the W mask against the day the interval STARTED (measured live on a test bridge,
                # 2026-11-01 00:03): 23:53-00:13 on {Sun,Tue} does not fire at 00:03 Sun, because that
                # interval began on Sat. One v1 condition cannot say it right, so refuse
                raise CompileError(Reason.UNSUPPORTED, f"time window {r.start}-{r.end} runs past midnight and is "
                                                       f"limited to {','.join(r.weekdays)}: the bridge counts the "
                                                       "part after midnight as the day before. Use every day, or "
                                                       "split it at midnight")
            # the bridge stores the weekday mask as 3 digits (measured on a test bridge, 2026-10-31: `W66/...` reads
            # back `W066/...`); emit that form so the create's readback verifies
            value = (f"W{mask:03d}/" if mask is not None else "") + f"T{r.start}/T{r.end}"
            return {"address": "/config/localtime", "operator": "in", "value": value}
        case GroupIs():
            return {"address": f"/groups/{r.group}/state/any_on", "operator": "eq", "value": _b(r.on)}
        case PresenceIs():
            return {"address": f"/sensors/{c.sensor(r.sensor)}/state/presence", "operator": "eq", "value": _b(r.present)}
        case DarkIs():
            return {"address": f"/sensors/{c.sensor(r.sensor)}/state/dark", "operator": "eq", "value": _b(r.dark)}
        case DaylightIs():
            return {"address": f"/sensors/{c.sensor(r.sensor)}/state/daylight", "operator": "eq",
                    "value": _b(r.daylight)}
        case VirtualIs():
            return {"address": f"/sensors/{c.typed(r.sensor, flag=False, what='virtual_is')}/state/status", "operator": r.op, "value": str(r.value)}
        case FlagIs():
            return {"address": f"/sensors/{c.typed(r.sensor, flag=True, what='flag_is')}/state/flag", "operator": "eq", "value": _b(r.flag)}


def _native_hold(c: _Ctx, t: Button) -> bool:
    if t.native_hold is not None:
        return t.native_hold
    if t.sensor.startswith("@"):
        return True
    res = c.view.get(Address(Class.sensors, t.sensor))
    stype = str(res.body.get("type", "")) if res is not None else ""
    return not stype.startswith(_NO_NATIVE_HOLD_PREFIXES)


def _is_tap(c: _Ctx, sid: str) -> bool:
    """A Hue Tap (`ZGPSwitch`, modelid `ZGPSWITCH`; a Friends-of-Hue switch is also `ZGPSwitch` but
    uses the thousands encoding, so the modelid decides)."""
    if sid.startswith("@"):
        return False
    res = c.view.get(Address(Class.sensors, sid))
    return res is not None and str(res.body.get("modelid", "")).upper() == "ZGPSWITCH"


# A Hue Tap reports ONE buttonevent per press (`hue_bridge_ui.core.buttons.TAP_CODES`)
_TAP_CODES = TAP_CODES


def _tap_code(sid: str, t: Button) -> str:
    if t.button not in _TAP_CODES:
        raise CompileError(Reason.UNSUPPORTED, f"sensor {sid} is a Hue Tap: buttons 1-4 only, got {t.button}")
    if t.gesture is not Gesture.press:
        raise CompileError(Reason.UNSUPPORTED, f"sensor {sid} is a Hue Tap: it reports a press only, no "
                                               f"{t.gesture.value}")
    return str(_TAP_CODES[t.button])


def _edge(field_: str, sensor: str, after_s: int) -> Cond:
    if after_s:
        return {"address": f"/sensors/{sensor}/state/{field_}", "operator": "ddx", "value": _pt(after_s)}
    return {"address": f"/sensors/{sensor}/state/{field_}", "operator": "dx"}


def _trigger(c: _Ctx, t: Trigger) -> tuple[list[Cond], list[Act]]:
    """(conditions, extra actions) for one activation of `t`."""
    match t:
        case Button():
            s = c.sensor(t.sensor)
            be = f"/sensors/{s}/state/buttonevent"
            lu = f"/sensors/{s}/state/lastupdated"
            if _is_tap(c, t.sensor):
                return ([{"address": be, "operator": "eq", "value": _tap_code(t.sensor, t)},
                         {"address": lu, "operator": "dx"}], [])
            if _native_hold(c, t) or t.gesture is Gesture.press:
                return ([{"address": be, "operator": "eq", "value": str(buttonevent(t.button, t.gesture.code))},
                         {"address": lu, "operator": "dx"}], [])
            h = _hold_mem(c, t.sensor, t.button)
            hm = f"/sensors/{REF_PREFIX}{h}"
            press = str(buttonevent(t.button, Gesture.press.code))
            release = str(buttonevent(t.button, Gesture.short_release.code))
            match t.gesture:
                case Gesture.hold:
                    return ([{"address": be, "operator": "eq", "value": press},
                             {"address": lu, "operator": "ddx", "value": "PT00:00:01"}], [])
                case Gesture.long_release:
                    return ([{"address": be, "operator": "eq", "value": release}, {"address": lu, "operator": "dx"},
                             {"address": f"{hm}/state/status", "operator": "eq", "value": "1"}], [])
                case _:  # short_release on a synthesised switch: only if no hold happened
                    return ([{"address": be, "operator": "eq", "value": release}, {"address": lu, "operator": "dx"},
                             {"address": f"{hm}/state/status", "operator": "eq", "value": "0"}], [])
        case Rotary():
            s = c.sensor(t.sensor)
            return ([{"address": f"/sensors/{s}/state/expectedrotation", "operator": "gt" if t.clockwise else "lt",
                      "value": "0"}, {"address": f"/sensors/{s}/state/lastupdated", "operator": "dx"}], [])
        case Presence():
            s = c.sensor(t.sensor)
            return ([{"address": f"/sensors/{s}/state/presence", "operator": "eq", "value": _b(t.present)},
                     _edge("presence", s, t.after_s)], [])
        case Dark():
            s = c.sensor(t.sensor)
            return ([{"address": f"/sensors/{s}/state/dark", "operator": "eq", "value": _b(t.dark)},
                     _edge("dark", s, t.after_s)], [])
        case Daylight():
            s = c.sensor(t.sensor)
            return ([{"address": f"/sensors/{s}/state/daylight", "operator": "eq", "value": _b(t.daylight)},
                     _edge("daylight", s, t.after_s)], [])
        case GroupPower():
            a = f"/groups/{t.group}/state/any_on"
            return ([{"address": a, "operator": "eq", "value": _b(t.on)}, {"address": a, "operator": "dx"}], [])
        case VirtualValue():
            s = c.typed(t.sensor, flag=False, what="virtual_value")
            return ([{"address": f"/sensors/{s}/state/status", "operator": "eq", "value": str(t.value)},
                     _edge("lastupdated", s, t.after_s)], [])
        case VirtualFlag():
            s = c.typed(t.sensor, flag=True, what="virtual_flag")
            return ([{"address": f"/sensors/{s}/state/flag", "operator": "eq", "value": _b(t.flag)},
                     _edge("lastupdated", s, t.after_s)], [])
        case At() | On() | Every():
            k = c.mem("k", f"clock:{len(c.schedules)}")
            c.schedules.append((f"t{len(c.schedules)}", k, localtime_of(t)))
            return ([{"address": f"/sensors/{REF_PREFIX}{k}/state/lastupdated", "operator": "dx"}], [])


def _hms(seconds: int) -> str:
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}"


def localtime_of(t: Clock) -> str:
    """The compiled `localtime` (one of `LOCALTIME_FORMS`) of a clock trigger."""
    match t:
        case At():
            base = f"W{t.mask:03d}/T{t.time}"  # 3 digits: the bridge's stored mask form
        case On():
            base = t.datetime
        case Every():
            base = (f"R{t.times:02d}" if t.times is not None else "R") + f"/PT{_hms(t.interval_s)}"
    return base + (f"A{_hms(t.random_s)}" if t.random_s else "")


def _hold_mem(c: _Ctx, sensor: str, button: int) -> str:
    key = (sensor, button)
    if key not in c.holds:
        sym = c.mem("h", f"hold:{sensor}/{button}")
        c.holds[key] = sym
        s = c.sensor(sensor)
        # press resets the hold memory; the 1 s `ddx` arm sets it (bare when no hold program exists)
        c.rules.append(_Rule(f"hold-reset:{sensor}/{button}",
                             [{"address": f"/sensors/{s}/state/buttonevent", "operator": "eq", "value": str(buttonevent(button, Gesture.press.code))},
                              {"address": f"/sensors/{s}/state/lastupdated", "operator": "dx"}],
                             [{"address": f"/sensors/{REF_PREFIX}{sym}/state", "method": "PUT", "body": {"status": 0}}]))
        c.rules.append(_Rule(f"hold-arm:{sensor}/{button}",
                             [{"address": f"/sensors/{s}/state/buttonevent", "operator": "eq", "value": str(buttonevent(button, Gesture.press.code))},
                              {"address": f"/sensors/{s}/state/lastupdated", "operator": "ddx", "value": "PT00:00:01"}],
                             [{"address": f"/sensors/{REF_PREFIX}{sym}/state", "method": "PUT", "body": {"status": 1}}]))
    return c.holds[key]


# ------------------------------------------------------------------------------ actions
def _light_body(a: SetGroup | SetLight) -> dict[str, Any]:
    body: dict[str, Any] = {}
    for k in ("on", "bri", "ct", "hue", "sat"):
        v = getattr(a, k)
        if v is not None:
            body[k] = v
    if a.xy is not None:
        body["xy"] = [a.xy[0], a.xy[1]]
    if a.transitiontime is not None:
        body["transitiontime"] = a.transitiontime
    return body


def _action(c: _Ctx, a: Action) -> Act:
    match a:
        case RecallScene():
            body: dict[str, Any] = {"scene": a.scene}
            if a.transitiontime is not None:
                body["transitiontime"] = a.transitiontime
            return {"address": f"/groups/{a.group}/action", "method": "PUT", "body": body}
        case SetGroup():
            return {"address": f"/groups/{a.group}/action", "method": "PUT", "body": _light_body(a)}
        case SetLight():
            return {"address": f"/lights/{a.light}/state", "method": "PUT", "body": _light_body(a)}
        case StepGroup():
            body = {}
            if a.bri_inc is not None:
                body["bri_inc"] = a.bri_inc
            if a.ct_inc is not None:
                body["ct_inc"] = a.ct_inc
            if a.transitiontime is not None:
                body["transitiontime"] = a.transitiontime
            return {"address": f"/groups/{a.group}/action", "method": "PUT", "body": body}
        case FadeOff():
            return {"address": f"/groups/{a.group}/action", "method": "PUT",
                    "body": {"on": False, "transitiontime": a.seconds * 10}}
        case Alert():
            return {"address": f"/groups/{a.group}/action", "method": "PUT",
                    "body": {"alert": "lselect" if a.long else "select"}}
        case EnableSensor():
            return {"address": f"/sensors/{c.sensor(a.sensor)}/config", "method": "PUT", "body": {"on": a.on}}
        case SetVirtual():
            return {"address": f"/sensors/{c.typed(a.sensor, flag=False, what='set_virtual')}/state", "method": "PUT",
                    "body": {"status": a.value}}
        case SetFlag():
            return {"address": f"/sensors/{c.typed(a.sensor, flag=True, what='set_flag')}/state", "method": "PUT",
                    "body": {"flag": a.flag}}
        case RunAutomation():
            return {"address": f"/sensors/{c.typed(a.gate_sensor, flag=True, what='run_automation')}/state",
                    "method": "PUT", "body": {"flag": a.run}}
        case Raw():
            return _raw(c, a)
        case Toggle() | Wait():
            raise CompileError(Reason.UNSUPPORTED, f"{type(a).__name__} is structural, not a single action")


_AT = re.compile(r"@[A-Za-z0-9_-]+")


def _raw(c: _Ctx, a: Raw) -> Act:
    try:
        # `@name` resolves exactly as in a typed action (`_Ctx.sensor`: `@gate` -> `$ref:gate`,
        # `@n` -> `$ref:v_n`), so a raw write uses the same reserved mapping
        addr = parse(_AT.sub(lambda m: c.sensor(m.group(0)), a.address))
    except AddressError as e:
        raise CompileError(Reason.ALLOWLIST, f"raw action address: {e}") from None
    if addr.cls is Class.schedules:
        raise CompileError(Reason.SCHEDULE_OP, f"{canonical(addr)}: schedules are not authored in v0.1")
    if addr.cls is Class.resourcelinks:
        raise CompileError(Reason.RESOURCELINK_OP, f"{canonical(addr)}: resourcelinks are not authored in v0.1")
    if a.method != "PUT":
        raise CompileError(Reason.ALLOWLIST, f"method {a.method!r}: compiled actions are PUT only")
    if addr.is_ref and addr.id[len(REF_PREFIX):] not in c.memory:
        raise CompileError(Reason.MISSING, f"raw action names an undeclared virtual: {a.address}")
    return {"address": canonical(addr), "method": "PUT", "body": thaw_json(a.body)}


# ------------------------------------------------------------------------------ programs
def _program(c: _Ctx, i: int, p: Program, common: list[Cond], gate: list[Cond]) -> None:
    """`common` = the automation's activation restrictions + the run gate: they decide whether an
    activation STARTS. A delayed stage or a cycle reset continues one already started, so it carries
    only the run gate (a restriction the sequence's own actions change must not
    strand it half-way)."""
    trig, extra = _trigger(c, p.trigger)
    restr = [_restriction(c, r) for r in p.restrictions]
    base = trig + restr + common
    if isinstance(p, Cycle):
        cm = c.mem("c", f"cycle:{i}")
        addr = f"/sensors/{REF_PREFIX}{cm}/state"
        n = len(p.steps)
        for k, step in enumerate(p.steps):
            c.rules.append(_Rule(f"p{i}:step{k}", base + [{"address": f"{addr}/status", "operator": "eq", "value": str(k)}],
                                 [_action(c, a) for a in step] + extra +
                                 [{"address": addr, "method": "PUT", "body": {"status": (k + 1) % n}}]))
        if p.reset_after_s is not None:
            c.rules.append(_Rule(f"p{i}:reset",
                                 [{"address": f"{addr}/status", "operator": "gt", "value": "0"},
                                  {"address": f"{addr}/lastupdated", "operator": "ddx", "value": _pt(p.reset_after_s)}]
                                 + gate,
                                 [{"address": addr, "method": "PUT", "body": {"status": 0}}]))
        return
    acts = list(p.actions)
    if any(isinstance(a, Toggle) for a in acts):
        if len(acts) != 1:
            raise CompileError(Reason.UNSUPPORTED, "a toggle is the only action of its behavior")
        t = acts[0]
        assert isinstance(t, Toggle)
        ao = f"/groups/{t.group}/state/any_on"
        ga = f"/groups/{t.group}/action"
        c.rules.append(_Rule(f"p{i}:on", base + [{"address": ao, "operator": "eq", "value": "false"}],
                             [{"address": ga, "method": "PUT", "body": {"on": True}}] + extra))
        c.rules.append(_Rule(f"p{i}:off", base + [{"address": ao, "operator": "eq", "value": "true"}],
                             [{"address": ga, "method": "PUT", "body": {"on": False}}] + extra))
        return
    segs: list[list[Action]] = [[]]
    waits: list[int] = []
    for a in acts:
        if isinstance(a, Wait):
            segs.append([])
            waits.append(a.seconds)
        else:
            segs[-1].append(a)
    if len(segs) == 1:
        c.rules.append(_Rule(f"p{i}", base, [_action(c, a) for a in segs[0]] + extra))
        return
    wm = c.mem("w", f"stage:{i}")
    addr = f"/sensors/{REF_PREFIX}{wm}/state"
    c.rules.append(_Rule(f"p{i}:s0", base, [_action(c, a) for a in segs[0]] + extra +
                         [{"address": addr, "method": "PUT", "body": {"status": 1}}]))
    for k in range(1, len(segs)):
        nxt = k + 1 if k + 1 < len(segs) else 0
        c.rules.append(_Rule(f"p{i}:s{k}",
                             [{"address": f"{addr}/status", "operator": "eq", "value": str(k)},
                              {"address": f"{addr}/lastupdated", "operator": "ddx", "value": _pt(waits[k - 1])}] + gate,
                             [_action(c, a) for a in segs[k]] +
                             [{"address": addr, "method": "PUT", "body": {"status": nxt}}]))


# ------------------------------------------------------------------------------ checks
def bundle_links(ops: Sequence[PlanOp]) -> list[str]:
    """The bundle's `links`: exactly the canonical address of every resource the plan creates, in plan order.
    The bridge keeps a link's entries in the order given (baseline: no bundle is sorted)."""
    return [canonical(o.addr) for o in ops if o.kind is OpKind.create and o.addr.cls is not Class.resourcelinks]


def check_bundle(view: BridgeView, links: Sequence[str]) -> None:
    """LINK_CAP over the measured entry cap; every link must resolve to ours/ours_pending (LINK_FOREIGN), a
    non-ours `recycle:true` target keeping its own code (RECYCLE_TARGET). A plan's own creates are `$ref`
    (ours_pending) by construction; the check is still run so a link can never name anything else."""
    if len(links) > BUNDLE_LINK_CAP:
        raise CompileError(Reason.LINK_CAP, f"the bundle would link {len(links)} resources; a resourcelink holds "
                                            f"at most {BUNDLE_LINK_CAP}")
    res = Resource(Class.resourcelinks, REF_PREFIX + "bundle", {"links": list(links)})
    try:
        viol = check_targets(res, view.ctx())
    except RefsError as e:
        raise CompileError(Reason.ALLOWLIST, f"bundle: {e}") from None
    for v in viol:
        live = view.get(v.ref.addr.resource)
        where = f"bundle {v.ref.where} -> {canonical(v.ref.addr)}"
        if v.code == "MISSING":
            raise CompileError(Reason.MISSING, where)
        if live is not None and live.body.get("recycle") is True:
            raise CompileError(Reason.RECYCLE_TARGET, f"{where}: non-ours recycle:true resource")
        raise CompileError(Reason.LINK_FOREIGN, f"{where}: {v.reason}")


def bundle_op(view: BridgeView, name: str, automation_id: str, ops: Sequence[PlanOp]) -> PlanOp:
    """The plan's last create: one resourcelink of ours linking everything else the plan creates."""
    links = bundle_links(ops)
    check_bundle(view, links)
    body = bundle_body(name[:HUMAN_NAME_MAX].rstrip(), automation_id, links)
    bad = bundle_problems(body)
    if bad:
        raise CompileError(Reason.NAME_LENGTH if any("description" in b for b in bad) else Reason.ALLOWLIST,
                           f"bundle: {'; '.join(bad)}")
    return PlanOp(OpKind.create, Address(Class.resourcelinks, REF_PREFIX + "bundle"), body)


def _check_name(name: str) -> None:
    if len(name) > HUMAN_NAME_MAX:
        raise CompileError(Reason.NAME_LENGTH, f"{name!r} is {len(name)} chars; with the tag suffix "
                                               f"(\" ha:XXXXXX\") it would exceed {NAME_MAX}")


def _check_rule(view: BridgeView, sym: str, body: Mapping[str, Any]) -> None:
    res = Resource(Class.rules, REF_PREFIX + sym, body)
    if len(body["conditions"]) > MAX_CONDITIONS or len(body["actions"]) > MAX_ACTIONS:
        raise CompileError(Reason.RULE_LIMIT, f"{body['name']}: {len(body['conditions'])} conditions, "
                                              f"{len(body['actions'])} actions (max 8 each)")
    try:
        viol = check_compiled(res)
    except RefsError as e:
        raise CompileError(Reason.ALLOWLIST, str(e)) from None
    if viol:
        v = viol[0]
        raise CompileError(Reason.ALLOWLIST, f"{body['name']} {v.ref.where}: {v.code} {v.reason}")
    ctx = view.ctx()
    for v in check_targets(res, ctx):
        live = view.get(v.ref.addr.resource)
        where = f"{body['name']} {v.ref.where} -> {canonical(v.ref.addr)}"
        if v.code == "MISSING":
            raise CompileError(Reason.MISSING, where)
        if v.ref.kind in (RefKind.body_scene, RefKind.link):
            if live is not None and live.body.get("recycle") is True:
                raise CompileError(Reason.RECYCLE_TARGET, f"{where}: non-ours recycle:true resource")
            raise CompileError(Reason.FOREIGN_SCENE, f"{where}: {v.reason}")
        raise CompileError(Reason.FOREIGN_ADDRESS, f"{where}: {v.reason}")
    for ref in refs(res):
        if ref.kind is RefKind.trigger and not ref.addr.is_ref and ref.addr.cls is not Class.config \
                and view.get(ref.addr.resource) is None:
            raise CompileError(Reason.MISSING, f"{body['name']} {ref.where}: {canonical(ref.addr)} not on the bridge")


# Which sensor state fields a sensor TYPE has (measured on a test bridge 2026-10-31: a
# CLIPSwitch refuses `expectedrotation` with error 6, a CLIPLightLevel refuses `dark`/`daylight`
# writes with error 8 because it derives them, a rule reading `flag` on a status sensor is error 607).
# A type is matched by suffix, so the ZLL/ZGP device and its CLIP stand-in share a row.
_TYPE_FIELDS: tuple[tuple[str, frozenset[str], frozenset[str]], ...] = (
    # (type suffix, readable state fields, writable state fields)
    ("GenericStatus", frozenset({"status"}), frozenset({"status"})),
    ("GenericFlag", frozenset({"flag"}), frozenset({"flag"})),
    ("Presence", frozenset({"presence"}), frozenset({"presence"})),
    ("Switch", frozenset({"buttonevent"}), frozenset({"buttonevent"})),
    ("Rotary", frozenset({"expectedrotation", "rotaryevent"}), frozenset()),
    ("LightLevel", frozenset({"lightlevel", "dark", "daylight"}), frozenset({"lightlevel"})),
    ("Daylight", frozenset({"daylight"}), frozenset()),
    ("Temperature", frozenset({"temperature"}), frozenset({"temperature"})),
    ("Humidity", frozenset({"humidity"}), frozenset({"humidity"})),
)
_ANY_SENSOR = frozenset({"lastupdated"})


def _sensor_type(c: _Ctx, sid: str) -> str | None:
    """The TYPE of the sensor a compiled address names: one of ours by `$ref`, else the view's."""
    if sid.startswith(REF_PREFIX):
        m = c.memory.get(sid[len(REF_PREFIX):])
        return None if m is None else ("CLIPGenericFlag" if m[1] else "CLIPGenericStatus")
    res = c.view.get(Address(Class.sensors, sid))
    t = res.body.get("type") if res is not None else None
    return t if isinstance(t, str) else None


def _type_fields(stype: str, *, write: bool) -> frozenset[str]:
    for suffix, read, wr in _TYPE_FIELDS:
        if stype.endswith(suffix):
            return wr if write else read | _ANY_SENSOR
    return frozenset()


def _check_fields(c: _Ctx, rules: Sequence[Mapping[str, Any]]) -> None:
    """Every sensor state field a compiled rule READS (condition) or WRITES (action body) exists on
    that sensor's TYPE. One check over the
    compiled output, so a typed trigger, a restriction and a raw action are judged alike."""
    for body in rules:
        for cond in body["conditions"]:
            a = _attr(str(cond.get("address", "")))
            if a is None or a[0] != Class.sensors.value or a[2] != "state":
                continue
            st = _sensor_type(c, a[1])
            if st is None:
                raise CompileError(Reason.MISSING, f"{body['name']}: sensor {a[1]} is not on the bridge")
            if a[3] not in _type_fields(st, write=False):
                raise CompileError(Reason.UNSUPPORTED, f"{body['name']}: {cond['address']}: a {st} has no "
                                                       f"state.{a[3]}")
        for act in body["actions"]:
            try:
                addr = parse(str(act.get("address", "")))
            except AddressError:
                continue
            if addr.cls is not Class.sensors or addr.subpath != ("state",):
                continue
            st = _sensor_type(c, addr.id)
            if st is None:
                raise CompileError(Reason.MISSING, f"{body['name']}: sensor {addr.id} is not on the bridge")
            bad = sorted(set(act.get("body") or {}) - _type_fields(st, write=True))
            if bad:
                raise CompileError(Reason.UNSUPPORTED, f"{body['name']}: {act['address']}: a {st} cannot be "
                                                       f"written {bad}")


def _check_capacity(view: BridgeView, delta: Mapping[str, int], n_cond: int, n_act: int) -> None:
    caps = view.capabilities
    for cls, d in delta.items():
        entry = caps.get(cls) if isinstance(caps, Mapping) else None
        avail = entry.get("available") if isinstance(entry, Mapping) else None
        if not isinstance(avail, int) or isinstance(avail, bool):
            raise CompileError(Reason.CAPACITY, f"{cls}: bridge reported no free count")
        if avail - d < RESERVE[cls]:
            raise CompileError(Reason.CAPACITY, f"{cls}: bridge reports {avail} free; {d} more would leave "
                                                f"{avail - d} < reserve {RESERVE[cls]}")
    rules = caps.get("rules") if isinstance(caps, Mapping) else None
    for sub, n in (("conditions", n_cond), ("actions", n_act)):
        e = rules.get(sub) if isinstance(rules, Mapping) else None
        avail = e.get("available") if isinstance(e, Mapping) else None
        if isinstance(avail, int) and avail - n < 0:
            raise CompileError(Reason.CAPACITY, f"rule {sub}: bridge reports {avail} free; plan needs {n}")


# --------------------------------------------------------------------------- cycle graph
_UNKNOWN = object()
Attr = tuple[str, str, str, str]  # (class, id, subpath-without-field, field): `/groups/82/state/any_on`
# an effect that may change ANY readable field anywhere: a hop whose effect cannot be read (an
# unreadable schedule command). A path through it is refused CYCLE_UNKNOWN, never assumed safe
_WILD: Attr = ("*", "*", "*", "*")

# Every condition field the cycle graph knows how to judge, per (class, subpath). A condition on a
# field outside this map is judged conservatively (ANY write to that resource may fire it). Built
# from core's compiled condition allowlist plus the v1 fields foreign rules are seen to read.
_READ_EXTRA: Mapping[tuple[Class, tuple[str, ...]], frozenset[str]] = {
    (Class.sensors, ("state",)): frozenset({"lightlevel", "temperature", "humidity"}),
    (Class.sensors, ("config",)): frozenset({"on", "reachable", "battery"}),
    (Class.groups, ("state",)): frozenset({"all_on"}),
    (Class.groups, ("action",)): frozenset({"on", "bri", "ct", "xy", "hue", "sat", "alert", "effect", "colormode"}),
    (Class.lights, ("state",)): frozenset({"on", "bri", "ct", "xy", "hue", "sat", "alert", "effect", "colormode",
                                           "reachable"}),
}
READABLE: Mapping[tuple[Class, tuple[str, ...]], frozenset[str]] = {
    k: _READ_EXTRA.get(k, frozenset()) | COMPILED_CONDITIONS.get(k[0], {}).get(k[1], frozenset())
    for k in {*_READ_EXTRA, *((c, sub) for c, subs in COMPILED_CONDITIONS.items() if c is not Class.config
                              for sub in subs)}
}
# readable fields that no rule action can change (the bridge sets them from the device)
EXTERNAL_ONLY: frozenset[tuple[Class, tuple[str, ...], str]] = frozenset({
    (Class.lights, ("state",), "reachable"), (Class.sensors, ("config",), "reachable"),
    (Class.sensors, ("config",), "battery"),
})

# THE effect table: a write `(class, subpath, body key)` -> every readable
# field it can change, as `(scope, subpath, field, value)`.
#   scope  self   = the written resource
#          lights = the lights it reaches (a light: itself; a group: its members; group 0: all)
#          groups = every OTHER group holding one of those lights (group 0 included)
#   value  v = the written value; any = True if the write turns lights on, else unknown;
#          all = False if it turns lights off, else unknown; ? = unknown
_Eff = tuple[str, tuple[str, ...], str, str]
_POWER_LIGHT: tuple[_Eff, ...] = (("lights", ("state",), "on", "v"), ("groups", ("state",), "any_on", "any"),
                                  ("groups", ("state",), "all_on", "all"))


def _light_attr(*fields: str) -> tuple[_Eff, ...]:
    return tuple(("lights", ("state",), f, "?") for f in fields)


def _group_attr(*fields: str) -> tuple[_Eff, ...]:
    return tuple(("self", ("action",), f, "?") for f in fields) + _light_attr(*fields)


# A colour write moves the WHOLE colour group: the bridge re-derives xy from ct,
# ct from xy, and so on. The group is core's `light_fields()` set for a colour key, never a second
# list. An `effect` (colorloop) and a `colormode` write move it too.
_COLOR = tuple(sorted(f.split(".", 1)[1] for f in light_fields({"ct": 0})))
_COLOUR_TOO = ("effect", "colormode")


def _lights_of_key(k: str, *extra: str) -> tuple[str, ...]:
    """The light `state` fields a body key `k` changes: `light_fields()` + the colour group for the
    colour-moving keys that core does not list, plus any field named in `extra`."""
    fs = {f.split(".", 1)[1] for f in light_fields({k: 0})} | set(extra)
    if k in _COLOUR_TOO:
        fs |= set(_COLOR)
    return tuple(sorted(fs))


EFFECT_TABLE: Mapping[tuple[Class, tuple[str, ...]], Mapping[str, tuple[_Eff, ...]]] = {
    (Class.lights, ("state",)): {
        "on": _POWER_LIGHT,
        **{k: _light_attr(*_lights_of_key(k)) for k in ("bri", "bri_inc", "ct", "ct_inc", "xy", "xy_inc", "hue",
                                                        "hue_inc", "sat", "sat_inc", "colormode")},
        "alert": _light_attr("alert"), "effect": _light_attr(*_lights_of_key("effect", "effect")),
        "transitiontime": (),
    },
    (Class.groups, ("action",)): {
        "on": (("self", ("action",), "on", "v"), ("self", ("state",), "any_on", "v"),
               ("self", ("state",), "all_on", "v")) + _POWER_LIGHT,
        **{k: _group_attr(*_lights_of_key(k)) for k in ("bri", "bri_inc", "ct", "ct_inc", "xy", "xy_inc", "hue",
                                                        "hue_inc", "sat", "sat_inc", "colormode")},
        "alert": _group_attr("alert"), "effect": _group_attr(*_lights_of_key("effect", "effect")),
        "transitiontime": (),
        # a recall may switch the scene's lights either way and set any light attribute
        "scene": (("self", ("state",), "any_on", "?"), ("self", ("state",), "all_on", "?"),
                  ("lights", ("state",), "on", "?"), ("groups", ("state",), "any_on", "?"),
                  ("groups", ("state",), "all_on", "?"))
                 + _group_attr("on", "bri", "ct", "xy", "hue", "sat", *_COLOR),
    },
    (Class.sensors, ("state",)): {
        **{k: (("self", ("state",), k, "v"), ("self", ("state",), "lastupdated", "?"))
           for k in ("status", "flag", "presence", "buttonevent", "expectedrotation", "temperature", "humidity",
                     "dark", "daylight")},
        # a light-level write DERIVES dark/daylight from the sensor's thresholds
        "lightlevel": (("self", ("state",), "lightlevel", "v"), ("self", ("state",), "dark", "?"),
                       ("self", ("state",), "daylight", "?"), ("self", ("state",), "lastupdated", "?")),
    },
    (Class.sensors, ("config",)): {
        # a disabled CLIP sensor serves its state value as null (measured on a test bridge, 2026-10-31)
        "on": (("self", ("config",), "on", "v"), ("self", ("state",), "status", "?"),
               ("self", ("state",), "flag", "?")),
    },
}


def _fallback(key: tuple[Class, tuple[str, ...]], k: str) -> tuple[_Eff, ...]:
    """A body key outside the table (only foreign rules write those): the field of the same name,
    on what the write reaches. Never nothing."""
    cls, sub = key
    if cls is Class.lights:
        return _light_attr(k)
    if cls is Class.groups:
        return _group_attr(k)
    if sub == ("state",):
        return (("self", sub, k, "v"), ("self", sub, "lastupdated", "?"))
    return (("self", sub, k, "v"),)


def produced_fields() -> dict[tuple[Class, tuple[str, ...], str], set[tuple[Class, tuple[str, ...], str]]]:
    """`(class, subpath, key) -> {(class, subpath, field)}` the table says the write can change."""
    out: dict[tuple[Class, tuple[str, ...], str], set[tuple[Class, tuple[str, ...], str]]] = {}
    for (cls, sub), rows in EFFECT_TABLE.items():
        for k, effs in rows.items():
            out[(cls, sub, k)] = {({"self": cls, "lights": Class.lights, "groups": Class.groups}[scope], s, f)
                                  for scope, s, f, _ in effs}
    return out


def _attr(cond_addr: str) -> Attr | None:
    """`/cls/id/<sub>/field` -> (cls, id, sub, field); None for config/unknown shapes."""
    try:
        a = parse(cond_addr)
    except AddressError:
        return None
    if a.cls is Class.config or len(a.subpath) < 2:
        return None
    return (a.cls.value, a.id, "/".join(a.subpath[:-1]), a.subpath[-1])


def _readable(at: Attr) -> bool:
    return at[3] in READABLE.get((Class(at[0]), tuple(at[2].split("/"))), frozenset())


_SCHEDULE_ARM = frozenset({"status", "localtime", "time", "command"})


def _schedule_effects(a: Address, body: Mapping[str, Any], view: BridgeView, depth: int,
                      cmds: Mapping[str, Sequence[object]] | None = None) -> list[tuple[Attr, object]]:
    """A rule that arms, re-times or re-commands a schedule (`PUT /schedules/N` with `status`,
    `localtime`, the legacy `time` or `command`) changes, when the timer fires,
    whatever the command it then holds changes (the Hue Labs "off
    after N minutes" shape). That command is the one written in the SAME PUT when there is one.
    Otherwise it is the schedule's from the view OR any command a rule writes to that
    schedule (`cmds`: an earlier action, or another rule, can replace the command
    while the schedule is disarmed). A disarm (`status: disabled`) fires nothing. A schedule that is
    missing, or whose command cannot be read, is a WILD effect: any path through it refuses
    CYCLE_UNKNOWN."""
    if a.subpath or not (set(body) & _SCHEDULE_ARM):
        return []
    if body.get("status") == "disabled":
        return []
    if "command" in body:
        options: list[object] = [body["command"]]
    else:
        sch = view.get(Address(Class.schedules, a.id))
        options = [sch.body.get("command") if sch is not None else None, *((cmds or {}).get(a.id) or ())]
    out: list[tuple[Attr, object]] = []
    for cmd in options:
        out += _command_effects(cmd, view, depth, cmds)
    return out


def _command_effects(cmd: object, view: BridgeView, depth: int,
                     cmds: Mapping[str, Sequence[object]] | None) -> list[tuple[Attr, object]]:
    if depth > 3 or not isinstance(cmd, Mapping) or str(cmd.get("method", "")).upper() != "PUT" or \
            not isinstance(cmd.get("body"), Mapping):
        return [(_WILD, _UNKNOWN)]
    try:
        parse(str(cmd.get("address", "")))
    except AddressError:
        return [(_WILD, _UNKNOWN)]
    return _effects({"address": cmd["address"], "body": cmd["body"]}, view, depth + 1, cmds)


def _written_commands(nodes: Mapping[str, Mapping[str, Any]]) -> dict[str, list[object]]:
    """`{schedule id: [every command a rule action writes to it]}` over the whole rule set."""
    out: dict[str, list[object]] = {}
    for b in nodes.values():
        for act in b.get("actions") or []:
            try:
                a = parse(str(act.get("address", "")))
            except AddressError:
                continue
            body = act.get("body")
            if a.cls is Class.schedules and not a.subpath and isinstance(body, Mapping) and "command" in body:
                out.setdefault(a.id, []).append(body["command"])
    return out


def _effects(act: Mapping[str, Any], view: BridgeView, _depth: int = 0,
             cmds: Mapping[str, Sequence[object]] | None = None) -> list[tuple[Attr, object]]:
    """What a rule action changes, as `(attr, value | _UNKNOWN)`, from `EFFECT_TABLE` only."""
    try:
        a = parse(str(act.get("address", "")))
    except AddressError:
        return []
    key = (a.cls, a.subpath)
    raw = act.get("body")
    body: Mapping[str, Any] = raw if isinstance(raw, Mapping) else {}
    if a.cls is Class.schedules:
        return _schedule_effects(a, body, view, _depth, cmds)
    rows = EFFECT_TABLE.get(key)
    if rows is None:
        return []  # scenes/<id> (a scene edit) changes no readable state
    # nodes are (class, id): a light and a group may share an id and are different resources
    if a.cls is Class.groups:
        lights = _group_lights(view, a.id)
    elif a.cls is Class.lights:
        lights = {a.id}
    else:
        lights = set()
    holding = sorted(g for g in _groups(view) if not (a.cls is Class.groups and g == a.id)
                     and lights & _group_lights(view, g))
    out: list[tuple[Attr, object]] = []
    for k, v in body.items():
        written: object = bool(v) if k == "on" else v
        for scope, sub, f, val in rows.get(str(k)) or _fallback(key, str(k)):
            if val == "v":
                value = written
            elif val == "any":
                value = True if written is True else _UNKNOWN
            elif val == "all":
                value = False if written is False else _UNKNOWN
            else:
                value = _UNKNOWN
            s = "/".join(sub)
            if scope == "self":
                out.append(((a.cls.value, a.id, s, f), value))
            elif scope == "lights":
                out += [(("lights", lid, s, f), value) for lid in sorted(lights)]
            else:
                out += [(("groups", gid, s, f), value) for gid in holding]
    return out


def _all_lights(view: BridgeView) -> set[str]:
    return {lid for (cls, lid) in view.resources if cls is Class.lights}


def _groups(view: BridgeView) -> set[str]:
    """Every group id, the implicit all-lights group 0 included (the full dump omits it)."""
    return {gid for (cls, gid) in view.resources if cls is Class.groups} | {"0"}


def _group_lights(view: BridgeView, gid: str) -> set[str]:
    if gid == "0":
        return _all_lights(view)
    g = view.get(Address(Class.groups, gid))
    return {str(x) for x in (g.body.get("lights") or [])} if g is not None else set()


_EDGE_OPS = frozenset({"dx", "ddx"})


def _satisfies(op: str, want: object, got: object) -> bool:
    if got is _UNKNOWN:
        return True
    g = (_b(got) if isinstance(got, bool) else str(got))
    w = str(want)
    if op == "eq":
        return g == w
    try:
        if op == "gt":
            return float(g) > float(w)
        if op == "lt":
            return float(g) < float(w)
    except ValueError:
        return True
    return True


def _triggered_by(cond: Sequence[Mapping[str, Any]], effects: Iterable[tuple[Attr, object]]) -> bool:
    """Can a write with these effects make a rule with these conditions fire?

    A v1 rule is evaluated when an attribute one of its conditions names changes. If it has
    edge conditions (`dx`, `ddx`) only a change of an edge attribute can fire it; otherwise any
    named attribute can. A constant the write sets must also satisfy the rule's eq/gt/lt on
    that attribute.
    """
    eff: dict[Attr, object] = {}
    for at, v in effects:  # one PUT can reach an attribute twice (a recall + `on`): differing = unknown
        eff[at] = v if at not in eff or eff[at] == v else _UNKNOWN
    if _WILD in eff:
        return True  # an unreadable hop may change anything
    touched = {(at[0], at[1]) for at in eff}
    edges = {_attr(str(c.get("address"))) for c in cond if c.get("operator") in _EDGE_OPS}
    edges.discard(None)
    named = {_attr(str(c.get("address"))) for c in cond}
    named.discard(None)
    trig = edges or named

    def hit(t: Attr | None) -> bool:
        # a field the table cannot judge fires on ANY write that reaches its resource (conservative)
        return t is not None and (t in eff or (not _readable(t) and (t[0], t[1]) in touched))
    if not any(hit(t) for t in trig):
        return False
    # a `ddx` rule judges its other conditions when the delay EXPIRES, not at this write:
    # a later write may change them first. Only a condition no later write can change
    # without restarting the delay is judged at the write: the delayed attribute itself, and, for a
    # sensor's `lastupdated` delay, every state field of that sensor (any state write restarts it).
    delayed = [_attr(str(c.get("address"))) for c in cond if c.get("operator") == "ddx"]
    pinned: set[Attr] | None = None
    sensor_pins: set[tuple[str, str]] = set()
    if delayed:
        pinned = {d for d in delayed if d is not None}
        sensor_pins = {(d[0], d[1]) for d in pinned if d[0] == Class.sensors.value and d[3] == "lastupdated"}
    for c in cond:
        ca = _attr(str(c.get("address")))
        if pinned is not None and ca is not None and ca not in pinned and \
                not ((ca[0], ca[1]) in sensor_pins and ca[2] == "state"):
            continue
        if ca is not None and ca in eff and c.get("operator") in ("eq", "gt", "lt") and \
                not _satisfies(str(c.get("operator")), c.get("value"), eff[ca]):
            return False
    return True


def find_cycle(ours: Mapping[str, Mapping[str, Any]], view: BridgeView) -> list[str] | None:
    return _find_cycle(ours, view)[0]


def _find_cycle(ours: Mapping[str, Mapping[str, Any]], view: BridgeView) -> tuple[list[str] | None, set[str]]:
    """A path that starts and ends at one of OUR rules, over our rules AND every rule on the
    bridge (enabled or not: a disabled foreign rule can be enabled at any time). `ours` maps a
    rule key to its compiled body. Returns the path (rule keys; foreign as `rules/<id>`) or None."""
    nodes: dict[str, Mapping[str, Any]] = dict(ours)
    for (cls, rid), res in view.resources.items():
        if cls is Class.rules:
            nodes.setdefault(f"rules/{rid}", res.body)
    # sequences have an intentional >=2 s self-step loop. Strip only that
    # exact family's timer actions; retain its group writes and every foreign hop.
    from hue_bridge_ui.core.sequence import sequence_families, timed_sequence_rules
    shaped = timed_sequence_rules(ours)
    internal: dict[str, set[str]] = {}
    for members in sequence_families(ours):  # members only, not every rule reading the helper
        for key in members:
            if shaped[key] != ours[key]:
                internal[key] = set(members)
    # Keep original writes for foreign edges. Only intra-family delayed edges use the stripped body.
    cmds = _written_commands(nodes)
    eff = {k: [_effects(a, view, 0, cmds) for a in (b.get("actions") or [])] for k, b in nodes.items()}
    trimmed = {k: [_effects(a, view, 0, cmds) for a in (shaped[k].get("actions") or [])] for k in internal}
    succ = {k: [q for q, qb in nodes.items()
                if any(_triggered_by(qb.get("conditions") or [], e)
                       for e in (trimmed[k] if q in internal.get(k, set()) else eff[k]))] for k in nodes}
    wild = {k for k, es in eff.items() if any(at == _WILD for e in es for at, _ in e)}
    for start in ours:
        stack: list[tuple[str, list[str]]] = [(start, [start])]
        seen: set[str] = set()
        while stack:
            cur, path = stack.pop()
            for nxt in succ[cur]:
                if nxt == start:
                    return path + [nxt], wild
                if nxt not in seen:
                    seen.add(nxt)
                    stack.append((nxt, path + [nxt]))
    return _reachable_loop(ours, nodes, succ, eff), wild


_LOOP_BUDGET = 20000


def _reachable_loop(ours: Mapping[str, Mapping[str, Any]], nodes: Mapping[str, Mapping[str, Any]],
                    succ: Mapping[str, list[str]], eff: Mapping[str, list[list[tuple[Attr, object]]]]) -> list[str] | None:
    """A loop made only of OTHER rules that one of ours sets off: the path from
    our rule into it, then the loop. A foreign loop nothing of ours reaches is not ours to refuse.

    A loop can only sustain itself if the state its rules require holds all the way round: when two
    of its rules need different values of one attribute and no rule of the loop writes it, the loop
    stops at the first of them (the shape of a pair of rules seen on a real bridge, which reset each
    other only while one group is on / off). Such a loop is not refused. If the search budget runs
    out the answer is conservative: a loop."""
    parent: dict[str, str] = {}
    stack = list(ours)
    while stack:
        k = stack.pop()
        for n in succ[k]:
            if n not in ours and n not in parent:
                parent[n] = k
                stack.append(n)
    reach = set(parent)
    budget = [_LOOP_BUDGET]
    for comp in _sccs(reach, succ):
        if len(comp) == 1:
            (only,) = comp
            if only not in succ[only]:
                continue
        loop = _sustaining_cycle(comp, nodes, succ, eff, budget)
        if loop is None:
            continue
        entry: list[str] = []
        k = loop[0]
        while k in parent:
            k = parent[k]
            entry.append(k)
        return list(reversed(entry)) + loop
    return None


def _sccs(keep: set[str], succ: Mapping[str, list[str]]) -> list[set[str]]:
    """Strongly connected components of the subgraph on `keep` (iterative Tarjan)."""
    index: dict[str, int] = {}
    low: dict[str, int] = {}
    on: set[str] = set()
    st: list[str] = []
    out: list[set[str]] = []
    for root in sorted(keep):
        if root in index:
            continue
        work: list[tuple[str, int]] = [(root, 0)]
        while work:
            v, i = work.pop()
            if i == 0:
                index[v] = low[v] = len(index)
                st.append(v)
                on.add(v)
            nbrs = [n for n in succ[v] if n in keep]
            for j in range(i, len(nbrs)):
                w = nbrs[j]
                if w not in index:
                    work.append((v, j + 1))
                    work.append((w, 0))
                    break
                if w in on:
                    low[v] = min(low[v], index[w])
            else:
                if low[v] == index[v]:
                    comp: set[str] = set()
                    while True:
                        w = st.pop()
                        on.discard(w)
                        comp.add(w)
                        if w == v:
                            break
                    out.append(comp)
                if work:
                    u = work[-1][0]
                    low[u] = min(low[u], low[v])
    return out


def _sustaining_cycle(comp: set[str], nodes: Mapping[str, Mapping[str, Any]], succ: Mapping[str, list[str]],
                      eff: Mapping[str, list[list[tuple[Attr, object]]]], budget: list[int]) -> list[str] | None:
    """A simple cycle inside `comp` whose required state is consistent (see `_reachable_loop`)."""
    for start in sorted(comp):
        work: list[tuple[str, list[str]]] = [(start, [start])]
        while work:
            budget[0] -= 1
            if budget[0] < 0:
                return [start, start]  # out of budget: conservative
            cur, path = work.pop()
            for nxt in succ[cur]:
                if nxt not in comp:
                    continue
                if nxt == start:
                    if _sustains(path, nodes, eff, _closure(path, succ)):
                        return path + [start]
                elif nxt not in path and nxt > start:  # each cycle once, from its least node
                    work.append((nxt, path + [nxt]))
    return None


def _closure(cycle: Sequence[str], succ: Mapping[str, list[str]]) -> set[str]:
    """Every rule outside `cycle` that a write of the cycle can set off, directly or through others."""
    seen: set[str] = set(cycle)
    stack = list(cycle)
    while stack:
        for n in succ[stack.pop()]:
            if n not in seen:
                seen.add(n)
                stack.append(n)
    return seen - set(cycle)


def _sustains(cycle: Sequence[str], nodes: Mapping[str, Mapping[str, Any]],
              eff: Mapping[str, list[list[tuple[Attr, object]]]], helpers: Iterable[str] = ()) -> bool:
    """`helpers`: every other rule the loop's own writes can set off. A guard is
    constant only if NEITHER the loop NOR a helper it reaches writes it."""
    written: set[Attr] = set()
    for k in (*cycle, *helpers):
        for e in eff[k]:
            written |= {at for at, _ in e}
    if _WILD in written:
        return True
    touched = {(at[0], at[1]) for at in written}
    need: dict[Attr, set[str]] = {}
    for k in cycle:
        for c in nodes[k].get("conditions") or []:
            at = _attr(str(c.get("address")))
            if at is not None and c.get("operator") == "eq":
                need.setdefault(at, set()).add(str(c.get("value")))
    for at, vals in need.items():
        if len(vals) > 1 and at not in written and (_readable(at) or (at[0], at[1]) not in touched):
            return False
    return True


# ------------------------------------------------------------------------------- compile
def _ours_ids(view: BridgeView) -> dict[str, str]:
    """Live rule id -> key for rules that are ours (installed by another automation)."""
    ctx = view.ctx()
    return {rid: f"rules/{rid}" for (cls, rid), res in view.resources.items()
            if cls is Class.rules and classify(res, ctx).ownership is Ownership.ours}


def check_cycles(plan_rules: Mapping[str, Mapping[str, Any]], view: BridgeView) -> None:
    """Refuse (CYCLE) if `plan_rules` (sym -> compiled body) can re-trigger itself over the rule set
    `view` holds: our installed rules join as ours (an automation can loop with another), every
    other rule as a possible hop. Run at compile AND at install against a fresh read:
    two plans compiled against one view, or a foreign rule edited since, are caught."""
    ours: dict[str, Mapping[str, Any]] = dict(plan_rules)
    for rid, key in _ours_ids(view).items():
        res = view.get(Address(Class.rules, rid))
        if res is not None:
            ours[key] = res.body
    path, wild = _find_cycle(ours, view)
    if path is not None:
        through = [k for k in path[:-1] if k in wild]
        if through:
            raise CompileError(Reason.CYCLE_UNKNOWN, " -> ".join(path) + f" (unreadable schedule hop at "
                                                                         f"{', '.join(through)})")
        raise CompileError(Reason.CYCLE, " -> ".join(path))


def concrete_ref_tags(bodies: Iterable[Mapping[str, Any]], view: BridgeView) -> dict[str, str]:
    """`{canonical resource: tag in the view}` for every concrete (non-`$ref`) reference the rules
    make to a tagged resource: another automation's gate or virtual. Recorded in
    the plan; install refuses when the live resource no longer carries it, and drift compares it, so a
    reused id is never silently re-targeted."""
    out: dict[str, str] = {}
    for body in bodies:
        try:
            rr = refs(Resource(Class.rules, "0", dict(body)))
        except RefsError:
            continue
        for x in rr:
            if x.addr.is_ref:
                continue
            live = view.get(x.addr.resource)
            t = tag_of(live) if live is not None else None
            if t is not None:
                out[canonical(x.addr.resource)] = t
    return out


@contextmanager
def _ids_at(where: str) -> Iterator[None]:
    """A source id the bridge could never have (`SENSOR_ID`, `x1`) is a refusal that names where it is, not a crash."""
    try:
        yield
    except AddressError as e:
        raise CompileError(Reason.MISSING, f"{where}: {e}; use an id from this bridge") from None


def compile_automation(source: Automation, view: BridgeView) -> CompiledPlan:
    with _ids_at("source"):
        return _compile_automation(source, view)


def _compile_automation(source: Automation, view: BridgeView) -> CompiledPlan:
    c = _Ctx(source, view)
    for v in source.virtuals:
        c.memory[f"v_{v.name}"] = (f"virtual:{v.name}", v.flag, v.initial)
    if source.gated:
        c.memory["gate"] = ("gate", True, 1)
    gate: list[Cond] = []
    if source.gated:
        gate.append({"address": f"/sensors/{REF_PREFIX}gate/state/flag", "operator": "eq", "value": "true"})
    with _ids_at("restrictions"):
        common = [_restriction(c, r) for r in source.restrictions] + gate
    # hold synthesis first: the reset/arm rules belong to the button, not to one program
    for i, p in enumerate(source.programs):
        t = p.trigger
        with _ids_at(f"program {i + 1} trigger"):
            if isinstance(t, Button) and t.gesture in (Gesture.hold, Gesture.long_release) \
                    and not _native_hold(c, t) and not _is_tap(c, t.sensor):
                _hold_mem(c, t.sensor, t.button)
    for i, p in enumerate(source.programs):
        with _ids_at(f"program {i + 1}"):
            _program(c, i, p, common, gate)

    ops: list[PlanOp] = []
    for sym, (role, flag, initial) in c.memory.items():
        name = f"{source.name} {sym}"
        _check_name(name)
        body: dict[str, Any] = {"name": name, "type": "CLIPGenericFlag" if flag else "CLIPGenericStatus",
                                "modelid": _MEMORY_MODEL, "manufacturername": "hue_bridge_ui", "swversion": "1.0",
                                "uniqueid": uniqueid_for(source.id, sym), "recycle": False,
                                "state": {"flag": bool(initial)} if flag else {"status": initial}}
        ops.append(PlanOp(OpKind.create, Address(Class.sensors, REF_PREFIX + sym), body))
    ours: dict[str, Mapping[str, Any]] = {}
    n_cond = n_act = 0
    for k, r in enumerate(c.rules):
        sym = f"r{k}"
        name = f"{source.name} r{k}"
        _check_name(name)
        body = {"name": name, "status": "enabled", "recycle": False,
                "conditions": [dict(x) for x in r.conditions], "actions": [dict(x) for x in r.actions]}
        _check_rule(view, sym, body)
        n_cond += len(r.conditions)
        n_act += len(r.actions)
        ours[sym] = body
        ops.append(PlanOp(OpKind.create, Address(Class.rules, REF_PREFIX + sym), body))
    _check_fields(c, list(ours.values()))
    check_cycles(ours, view)
    tok = key_token(view.sched_token)
    if c.schedules and (tok is None or tok[0] not in OUR_SCHEDULE_LABELS):
        raise CompileError(Reason.SCHEDULE_KEY_MISSING, "a clock trigger needs the bridge's hue_bridge_ui#sched key; "
                                                        "none is configured")
    held = frozenset({tok[1]}) if tok is not None else frozenset()
    for sym, clk, lt in c.schedules:
        name = f"{source.name} {sym}"
        _check_name(name)
        body = {"name": name, "description": f"Hue Bridge UI automation {source.id}"[:64],
                "command": {"address": f"/api/{view.sched_token}/sensors/{REF_PREFIX}{clk}/state", "method": "PUT",
                            "body": {"status": 1}},
                "localtime": lt, "status": "enabled", "recycle": False}
        form = localtime_form(lt)
        if form is not None and form.form not in UNBOUNDED_FORMS:
            body["autodelete"] = False  # refused on F1/F3 (bridge error 6); check_compiled_schedule judges it
        res = Resource(Class.schedules, REF_PREFIX + sym, body)
        viol = check_compiled_schedule(res)
        if viol:
            raise CompileError(Reason.ALLOWLIST, f"{name}: {viol[0].code} {viol[0].reason}")
        if embed_violations(body, held):
            raise CompileError(Reason.ALLOWLIST, f"{name}: key-bearing text outside command.address")
        ops.append(PlanOp(OpKind.create, Address(Class.schedules, REF_PREFIX + sym), body))
    delta = {"sensors": len(c.memory), "rules": len(c.rules), "schedules": len(c.schedules),
             "resourcelinks": 1}
    delta = {k: v for k, v in delta.items() if v}
    _check_capacity(view, delta, n_cond, n_act)  # before LINK_CAP: a plan over the bridge's number says CAPACITY
    ops.append(bundle_op(view, source.name, source.id, ops))
    snapshot = {"automation": to_json(source), "compiler": "hue_v1_rules/1",
                **({"volatile": VOLATILE_V2_VERSION} if c.schedules else {}),
                # captured from the COMPILE view and carried in the plan:
                # install compares the live state against these, never re-captures them
                "ref_tags": concrete_ref_tags(ours.values(), view),
                "roles": {sym: role for sym, (role, _, _) in c.memory.items()} |
                {f"r{k}": r.role for k, r in enumerate(c.rules)} | {sym: f"schedule:{clk}" for sym, clk, _ in c.schedules}}
    return CompiledPlan(view.bridge_id, f"auto:{source.id}", tuple(ops), json.loads(json.dumps(snapshot)),
                        {sym: role for sym, (role, _, _) in c.memory.items()}, delta)

