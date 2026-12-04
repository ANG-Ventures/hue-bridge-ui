"""Switch + motion programmer (DESIGN.md "Programmers"): form fields -> `Automation`.

Pure: no I/O. The programmer page is a GET form; its fields come back here as a multi-dict and
become one `Automation` (model/automation.py, the 3a source model) plus the plain-language
summary that re-renders on every change. The plan preview compiles that automation through the
`ProgramControl` seam; nothing here knows about rules, bridges or ownership.

Field names (one programmer per device):
  g             target room/zone id (on the device's own bridge)
  <slot>        action for one button event: slot = b<button>_<gesture> (gesture: short_release,
                press, hold, long_release); wall rockers use b<input>_press ("flip")
  <slot>_s      scene id (scene)                <slot>_c   scene ids, repeated (cycle, 2..10)
  <slot>_p      percent (on: brightness; up/down: step)
  <slot>_t      minutes until off (countdown; 0 = none)
  cr            cycle restarts at step 1 after this many idle seconds (0 = never)
  ring          tap-dial ring step percent (0 = ring does nothing)
  ws / we / wd  time window by the bridge clock: HH:MM start, HH:MM end, weekdays (repeated)
  motion:  m (action: scene | on | nothing), m_s, m_p, dark (1 = only when dark),
           only_off (1 = only if the room is off), after (minutes of no motion, 0 = never),
           then (off | dim), daylight (1 = only between sunset and sunrise, the bridge's Daylight sensor)
           1..3 periods: p<k>_ws, p<k>_we, p<k>_m, p<k>_m_s, p<k>_m_p, p<k>_after, p<k>_then;
           period 1 also reads the names above (ws, we, m, ...) so an old URL keeps working
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from hue_bridge_ui.model.automation import (
    Action, Automation, Behavior, Button, Cycle, DarkIs, DaylightIs, FlagIs, GroupIs, GroupPower, ModelError, Presence,
    Program, RecallScene, Restriction, Rotary, SetFlag, SetGroup, StepGroup, TimeWindow, Toggle, Virtual, Wait,
    WEEKDAY_BITS,
)

__all__ = ["ACTIONS", "Form", "Grid", "GridRow", "Slot", "auto_id", "check_scenes", "conflicts", "dark_lux", "describe_rule",
           "device_rules", "entry_of", "form_from", "motion_automation", "motion_layout", "motion_now", "motion_periods",
           "motion_summary", "reason_words", "slots", "switch_automation", "switch_grid", "switch_summary"]

Q = Mapping[str, Sequence[str]]

# (gesture, label, hint)
_GESTURES = {
    "short_release": ("Tap", "press and let go"),
    "press": ("Press down", "the instant it goes down"),
    "hold": ("Hold", "repeats about once a second while held"),
    "long_release": ("Let go after a hold", ""),
}
# action key -> label in the picker
ACTIONS: Mapping[str, str] = {
    "": "Do nothing", "scene": "Recall a scene", "cycle": "Cycle scenes", "on": "Turn on", "off": "Turn off",
    "toggle": "Toggle on / off", "up": "Brighter", "down": "Dimmer", "stop": "Stop dimming",
}
_HOLD_ACTIONS = ("", "up", "down", "scene", "on", "off")
_RELEASE_ACTIONS = ("", "stop", "scene", "on", "off")
_TAP_ACTIONS = ("", "scene", "cycle", "on", "off", "toggle", "up", "down")
_DAYS = tuple(WEEKDAY_BITS)  # mon..sun
_HHMM = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
_SCENE_ID = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
_SLOT_KEY = re.compile(r"^b\d+_(short_release|press|hold|long_release)$")
MAX_PERIODS = 3
_PKEYS = ("ws", "we", "m", "m_s", "m_p", "after", "then")  # one motion period's fields


@dataclass(frozen=True)
class Slot:
    key: str
    button: int
    gesture: str
    label: str  # "On" / "Input 1" / "Button 2"
    sub: str  # "button 1"
    event: str  # "Tap"
    hint: str
    actions: tuple[str, ...]
    primary: bool  # shown open; the rest sit under "More events"


def slots(kind: str, *, inputs: int = 1, devicemode: str = "") -> list[Slot]:
    """The bindable events of one device, shaped like the hardware (DESIGN.md "Programmers")."""
    out: list[Slot] = []

    def add(b: int, label: str, sub: str, gestures: Sequence[str], primary: Sequence[str]) -> None:
        for g in gestures:
            ev, hint = _GESTURES[g]
            acts = _HOLD_ACTIONS if g == "hold" else _RELEASE_ACTIONS if g == "long_release" else _TAP_ACTIONS
            out.append(Slot(f"b{b}_{g}", b, g, label, sub, ev, hint, acts, g in primary))

    every = ("short_release", "hold", "long_release", "press")
    if kind == "dimmer":
        for b, name in enumerate(("On", "Brighter", "Dimmer", "Off"), 1):
            add(b, name, f"button {b}", every, ("short_release", "hold"))
    elif kind == "dial":
        for b in range(1, 5):
            add(b, f"Button {b}", "tap dial", every, ("short_release", "hold"))
    elif kind == "wall":
        push = "pushbutton" in devicemode
        for b in range(1, inputs + 1):
            label = f"Input {b}" if inputs > 1 else "Switch"
            if push:
                add(b, label, "push button", every, ("short_release", "hold"))
            else:  # a rocker reports a press on every flip, either way
                out.append(Slot(f"b{b}_press", b, "press", label, "rocker", "Flip", "either direction",
                                _TAP_ACTIONS, True))
    return out


@dataclass
class Form:
    """The programmer's state, echoed back into the page so a reload keeps every choice."""

    g: str = ""
    vals: dict[str, str] = field(default_factory=dict)
    cyc: dict[str, list[str]] = field(default_factory=dict)
    days: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def v(self, k: str, default: str = "") -> str:
        return self.vals.get(k, default)

    def query(self) -> list[tuple[str, str]]:
        """The form as GET pairs (links between the programmer, the plan and the source editor)."""
        out = [("g", self.g)] if self.g else []
        out += [(k, v) for k, v in sorted(self.vals.items()) if v not in ("",)]
        out += [(k + "_c", s) for k, ss in sorted(self.cyc.items()) for s in ss]
        out += [("wd", d) for d in self.days]
        return out


def _one(q: Q, k: str, n: int = 40) -> str:
    v = q.get(k) or []
    return str(v[-1]).strip()[:n] if v else ""


def form_from(q: Q, slot_keys: Sequence[str]) -> Form:
    f = Form(g=_one(q, "g", 8))
    keys = ["ws", "we", "cr", "ring", "m", "m_s", "m_p", "dark", "only_off", "after", "then", "daylight"]
    keys += [f"p{k}_{x}" for k in range(1, MAX_PERIODS + 1) for x in _PKEYS]
    for k in slot_keys:
        keys += [k, f"{k}_s", f"{k}_p", f"{k}_t"]
        # cut ABOVE the 32-char id limit, so an over-long id is refused by `_SCENE_ID`, never shortened into a
        # different valid one
        cs = [str(x).strip()[:40] for x in (q.get(f"{k}_c") or [])[:64] if str(x).strip()]
        if cs:
            f.cyc[k] = cs  # the whole list: an 11th scene is refused by the 2..10 check
    for k in keys:
        v = _one(q, k)
        if v:
            f.vals[k] = v
    f.days = [d for d in _DAYS if d in {str(x) for x in (q.get("wd") or [])}]
    # a binding for an event this device does not report (e.g. input 2 of a single-rocker module) is
    # refused in words, never silently dropped or compiled
    for k in sorted(q):
        if _SLOT_KEY.match(k) and k not in slot_keys and _one(q, k):
            f.errors.append(f"{k}: this device does not report that event in its current mode")
    return f


# ------------------------------------------------------------------------- form -> source
def _int(f: Form, k: str, lo: int, hi: int, default: int, what: str) -> int:
    raw = f.v(k)
    if not raw:
        return default
    try:
        n = int(raw)
    except ValueError:
        f.errors.append(f"{what}: {raw!r} is not a whole number")
        return default
    if not lo <= n <= hi:
        f.errors.append(f"{what}: {n} is outside {lo}..{hi}")
        return max(lo, min(hi, n))
    return n


def _bri(pct: int) -> int:
    return max(1, min(254, round(pct * 254 / 100)))


def _scene(f: Form, k: str, what: str) -> str | None:
    s = f.v(k)
    if not s:
        f.errors.append(f"{what}: pick a scene")
        return None
    if not _SCENE_ID.match(s):
        f.errors.append(f"{what}: bad scene id")
        return None
    return s


def _window(f: Form, ws: str | None = None, we: str | None = None, what: str = "Time window") -> tuple[Restriction, ...]:
    ws, we = (f.v("ws") if ws is None else ws), (f.v("we") if we is None else we)
    if not ws and not we and not f.days:
        return ()
    if not ws or not we:
        f.errors.append(f"{what}: set both a start and an end, or neither")
        return ()
    if not _HHMM.match(ws) or not _HHMM.match(we):
        f.errors.append(f"{what}: times are HH:MM")
        return ()
    if ws == we:
        f.errors.append(f"{what}: start and end are the same minute")
        return ()
    if ws > we and f.days and len(f.days) < 7:
        # the bridge checks the weekday on the day the window STARTED (measured live)
        f.errors.append(f"{what}: a window that runs past midnight cannot also be limited to certain days. "
                        "The bridge counts the part after midnight as the day before, so 00:05 on Sunday would "
                        "count as Saturday. Pick every day, or end the window by 23:59")
        return ()
    return (TimeWindow(f"{ws}:00", f"{we}:00", tuple(f.days)),)


def _name(device_name: str, n: int = 18) -> str:
    # the compiler names each resource "<name> r<k>" / "<name> c<k>" within HUMAN_NAME_MAX (22) chars;
    # a stem of 18 leaves room for " r99"; a motion period's memory " v_p1" needs 17
    stem = re.sub(r"\s+", " ", device_name).strip()[:n].rstrip() or "Program"
    return stem


def auto_id(bridge_id: str, device_id: str) -> str:
    """One program per device: the automation id is a stable hash of (bridge, device)."""
    return "p" + hashlib.sha256(f"{bridge_id}/{device_id}".encode()).hexdigest()[:10]



def _slot_actions(f: Form, s: Slot, g: str) -> tuple[list[Action], list[tuple[Action, ...]]]:
    """(actions, cycle steps). Empty actions and steps = the slot does nothing."""
    a = f.v(s.key)
    what = f"{s.label} · {s.event}"
    if a not in s.actions:
        f.errors.append(f"{what}: {a!r} is not offered for this event")
        return [], []
    acts: list[Action] = []
    if a == "scene":
        sc = _scene(f, f"{s.key}_s", what)
        if sc:
            acts.append(RecallScene(g, sc))
    elif a == "cycle":
        ids = f.cyc.get(s.key, [])
        if not 2 <= len(ids) <= 10:
            f.errors.append(f"{what}: a cycle needs 2 to 10 scenes (has {len(ids)})")
            return [], []
        if any(not _SCENE_ID.match(x) for x in ids):
            f.errors.append(f"{what}: bad scene id in the cycle")
            return [], []
        return [], [(RecallScene(g, x),) for x in ids]
    elif a == "on":
        acts.append(SetGroup(g, on=True, bri=_bri(_int(f, f"{s.key}_p", 1, 100, 100, what))))
    elif a == "off":
        acts.append(SetGroup(g, on=False))
    elif a == "toggle":
        if _int(f, f"{s.key}_t", 0, 1440, 0, what):
            f.errors.append(f"{what}: a toggle cannot carry a countdown")
        return [Toggle(g)], []
    elif a in ("up", "down"):
        sign = 1 if a == "up" else -1
        if s.gesture == "hold":  # ramp while held; the release stops it (added by switch_automation)
            acts.append(StepGroup(g, bri_inc=sign * 254, transitiontime=50))
        else:
            acts.append(StepGroup(g, bri_inc=sign * _bri(_int(f, f"{s.key}_p", 1, 100, 20, what)), transitiontime=4))
    elif a == "stop":
        acts.append(StepGroup(g, bri_inc=0))
    mins = _int(f, f"{s.key}_t", 0, 1439, 0, what) if a in ("scene", "on") else 0
    if acts and mins:
        acts += [Wait(mins * 60), SetGroup(g, on=False)]
    return acts, []


def switch_automation(bridge_id: str, device_id: str, device_name: str, button_sensor: str,
                      rotary_sensor: str | None, sl: Sequence[Slot], f: Form) -> Automation | None:
    """The switch programmer's automation, or None (with `f.errors`) when the form is incomplete.
    Hold-to-dim gets a stop on the matching release unless that release already stops."""
    if not f.g:
        f.errors.append("Pick the room or zone this device controls")
        return None
    g = f.g
    window = _window(f)
    progs: list[Program] = []
    ramping = {s.button for s in sl if s.gesture == "hold" and f.v(s.key) in ("up", "down")}
    by_key = {s.key: s for s in sl}
    for s in sl:
        acts, steps = _slot_actions(f, s, g)
        trig = Button(button_sensor, s.button, s.gesture)  # type: ignore[arg-type]
        if s.gesture == "long_release":
            # The stop that ends hold-to-dim is NOT under the time window: a hold that starts inside the
            # window and is released after it must still stop the ramp. It gets its
            # own ungated program; whatever else the release does stays windowed.
            stops = [x for x in acts if isinstance(x, StepGroup) and x.bri_inc == 0]
            if stops or s.button in ramping:
                progs.append(Behavior(trig, (StepGroup(g, bri_inc=0),)))
                acts = [x for x in acts if x not in stops]
        if steps:
            reset = _int(f, "cr", 0, 86399, 0, "Cycle restart")
            progs.append(Cycle(trig, tuple(steps), window, reset or None))
        elif acts:
            progs.append(Behavior(trig, tuple(acts), window))
    # a hold that dims, on a switch whose release slot is not drawn (e.g. a rocker): nothing to add
    for b in ramping:
        if f"b{b}_long_release" not in by_key:
            f.errors.append(f"Button {b}: hold-to-dim needs a release event, which this input does not report")
    step = _int(f, "ring", 0, 100, 0, "Ring step")
    if rotary_sensor and step:
        inc = _bri(step)
        progs.append(Behavior(Rotary(rotary_sensor, True), (StepGroup(g, bri_inc=inc, transitiontime=4),), window))
        progs.append(Behavior(Rotary(rotary_sensor, False), (StepGroup(g, bri_inc=-inc, transitiontime=4),), window))
    if f.errors:
        return None
    if not progs:
        f.errors.append("Nothing is bound yet: pick an action for at least one event")
        return None
    try:
        return Automation(auto_id(bridge_id, device_id), _name(device_name), tuple(progs))
    except ModelError as e:
        f.errors.append(f"Not a valid program: {e}")
        return None


def _motion_one(bridge_id: str, device_id: str, device_name: str, presence_sensor: str,
                light_sensor: str | None, daylight_sensor: str | None, f: Form) -> Automation | None:
    """One period (today's programmer, unchanged for an old URL): see `motion_automation`."""
    if not f.g:
        f.errors.append("Pick the room or zone this sensor controls")
        return None
    g = f.g
    m = f.v("m", "scene")
    acts: list[Action] = []
    if m == "scene":
        sc = _scene(f, "m_s", "On motion")
        if sc:
            acts.append(RecallScene(g, sc))
    elif m == "on":
        acts.append(SetGroup(g, on=True, bri=_bri(_int(f, "m_p", 1, 100, 100, "On motion"))))
    elif m != "nothing":
        f.errors.append(f"On motion: {m!r} is not an action")
    window = _window(f)
    restr: list[Restriction] = list(window)
    # the whole program is checked, not each field: an option that has nothing to act on is refused in words,
    # never dropped
    if m == "nothing" and f.v("only_off") == "1":
        f.errors.append("The room is off: motion turns nothing on here, so there is no light of its own for the "
                        "no-motion timer to follow. Untick it, or pick what motion does")
    if m == "nothing" and f.v("dark") == "1":
        f.errors.append("Only when dark: motion turns nothing on here, so there is nothing to hold back. "
                        "Untick it, or pick what motion does")
    if f.v("dark") == "1":
        if light_sensor is None:
            f.errors.append("Only when dark: this sensor has no light-level entry on the bridge")
        else:
            restr.append(DarkIs(light_sensor, True))
    restr += _daylight(f, m == "nothing", daylight_sensor)
    # "only if the room is off" means motion never overrides a scene someone chose:
    # the no-motion timers then act only when THIS program lit the room. A memory flag `@a` is armed by
    # the motion action, cleared by the final off, and cleared when the room goes off any other way.
    after = _int(f, "after", 0, 1439, 0, "No motion for")
    armed = f.v("only_off") == "1" and bool(acts) and after > 0
    if f.v("only_off") == "1":
        restr.append(GroupIs(g, False))
    guard: tuple[Restriction, ...] = (FlagIs("@a", True),) if armed else ()
    if not acts:
        # motion does nothing: the no-motion timers ARE the program, so the time window gates them.
        # With a motion action they stay ungated, like the hold stop: light turned on
        # inside the window must still go off after it.
        guard = window
    arm: tuple[Action, ...] = (SetFlag("@a", True),) if armed else ()
    disarm: tuple[Action, ...] = (SetFlag("@a", False),) if armed else ()
    progs: list[Program] = []
    if acts:
        progs.append(Behavior(Presence(presence_sensor, True), (*acts, *arm), tuple(restr)))
    then = f.v("then", "off")
    if then not in ("off", "dim"):
        f.errors.append(f"Then: {then!r} is not offered")
    # motion does nothing + dim + a window: the off follows the DIM, not the clock. Only the
    # dim carries the window and sets `@d`; the off requires `@d` and clears it; motion returning or the room going
    # off clears it too. A dim started inside the window always gets its off; a dim the window held back never does.
    dimmed = not acts and then == "dim" and bool(window) and after > 0
    if after:
        secs = after * 60
        if then == "dim":
            mark: tuple[Action, ...] = (SetFlag("@d", True),) if dimmed else ()
            progs.append(Behavior(Presence(presence_sensor, False, secs), (SetGroup(g, bri=_bri(20)), *mark), guard))
            if secs + 30 > 86399:
                f.errors.append("No motion for: too long to add the 30 s warning")
            else:
                follow = (FlagIs("@d", True),) if dimmed else guard
                unmark: tuple[Action, ...] = (SetFlag("@d", False),) if dimmed else ()
                progs.append(Behavior(Presence(presence_sensor, False, secs + 30),
                                      (SetGroup(g, on=False), *disarm, *unmark), follow))
        else:
            progs.append(Behavior(Presence(presence_sensor, False, secs), (SetGroup(g, on=False), *disarm), guard))
    if armed:
        progs.append(Behavior(GroupPower(g, False), disarm, guard))  # turned off by hand: forget the claim
    if dimmed:
        progs.append(Behavior(Presence(presence_sensor, True), (SetFlag("@d", False),)))  # motion is back
        progs.append(Behavior(GroupPower(g, False), (SetFlag("@d", False),)))  # turned off any other way
    if f.errors:
        return None
    if not progs:
        f.errors.append("Nothing to do yet: pick what motion does, or an off-after delay")
        return None
    try:
        return Automation(auto_id(bridge_id, device_id), _name(device_name), tuple(progs),
                          virtuals=((Virtual("a", flag=True),) if armed else ()) +
                                   ((Virtual("d", flag=True),) if dimmed else ()))
    except ModelError as e:
        f.errors.append(f"Not a valid program: {e}")
        return None


# ------------------------------------------------------------------------- motion periods
_PERIOD_KEY = re.compile(r"^p[1-9]_")


def motion_periods(f: Form) -> list[dict[str, str]]:
    """The motion programmer's 1..3 periods in order, each `{ws, we, m, m_s, m_p, after, then}`.
    Period 1 also reads today's names (`ws`, `m`, ...); a `p1_` field wins over its old name. A period with no field
    set is absent, except period 1, which always exists (no window = all day)."""
    out = []
    for k in range(1, MAX_PERIODS + 1):
        p = {x: f.v(f"p{k}_{x}") for x in _PKEYS}
        if k == 1:
            p = {x: p[x] or f.v(x) for x in _PKEYS}
        if k == 1 or any(p.values()):
            out.append(p)
    return out


def _set_periods(f: Form, ps: Sequence[Mapping[str, str]]) -> None:
    for key in [key for key in f.vals if key in _PKEYS or _PERIOD_KEY.match(key)]:
        del f.vals[key]
    for k, p in enumerate(ps, 1):
        f.vals.update({f"p{k}_{x}": v for x, v in p.items() if v})


def motion_layout(f: Form, *, add: bool = False, rm: int = 0) -> None:
    """"Add a period" / "Remove period k": rewrite the form's periods as `p<k>_` fields, renumbered."""
    ps = motion_periods(f)
    if 1 <= rm <= len(ps) and len(ps) > 1:
        del ps[rm - 1]
    if add and len(ps) < MAX_PERIODS:
        ps.append({"m": "scene", "then": "off"})  # present on the page from now on
    _set_periods(f, ps)


def _single(f: Form, p: Mapping[str, str]) -> Form:
    """The one-period form under today's field names (shares `errors` with `f`)."""
    base = {k: v for k, v in f.vals.items() if k not in _PKEYS and not _PERIOD_KEY.match(k)}
    return Form(f.g, base | {x: v for x, v in p.items() if v}, f.cyc, f.days, f.errors)


def _daylight(f: Form, nothing: bool, daylight_sensor: str | None) -> list[Restriction]:
    """"only between sunset and sunrise" = the bridge's Daylight sensor reads false."""
    if f.v("daylight") != "1":
        return []
    if nothing:
        f.errors.append("Only between sunset and sunrise: motion turns nothing on here, so there is nothing to hold "
                        "back. Untick it, or pick what motion does")
        return []
    if daylight_sensor is None:
        f.errors.append("Only between sunset and sunrise: this bridge has no daylight sensor")
        return []
    return [DaylightIs(daylight_sensor, False)]


def _mins(hhmm: str) -> int:
    return int(hhmm[:2]) * 60 + int(hhmm[3:5])


def _segments(ws: str, we: str) -> list[tuple[int, int]]:
    """A window as half-open minute ranges of one day; one crossing midnight is two."""
    s, e = _mins(ws), _mins(we)
    return [(s, e)] if s < e else [(s, 1440), (0, e)]


def motion_automation(bridge_id: str, device_id: str, device_name: str, presence_sensor: str,
                      light_sensor: str | None, f: Form, daylight_sensor: str | None = None) -> Automation | None:
    """The motion programmer's automation, or None (with `f.errors`). One period compiles exactly as before.

    2..3 periods: every period needs a window and none may overlap (across midnight too). Period k's ON
    behaviour carries its window and sets memory flag `@p<k>` (clearing the other periods' flags, so only the period
    that lit the room last owns its off); its no-motion dim / off carry NO window, are gated by `@p<k>`, and clear it.
    Motion at 21:59 in a period ending 22:00 still turns off on time. Dark, daylight and room-off apply to every
    period. A flag costs one memory sensor, and only a period with a no-motion timer needs one."""
    ps = motion_periods(f)
    if len(ps) == 1:
        return _motion_one(bridge_id, device_id, device_name, presence_sensor, light_sensor, daylight_sensor,
                           _single(f, ps[0]))
    _set_periods(f, ps)
    if not f.g:
        f.errors.append("Pick the room or zone this sensor controls")
        return None
    g = f.g
    spans: list[tuple[int, str, str]] = []
    windows: list[tuple[Restriction, ...]] = []
    for k, p in enumerate(ps, 1):
        if not p["ws"] or not p["we"]:
            f.errors.append(f"Period {k}: with more than one period, every period needs a start and an end")
            windows.append(())
            continue
        n = len(f.errors)
        windows.append(_window(f, p["ws"], p["we"], f"Period {k}"))
        if len(f.errors) == n:
            spans.append((k, p["ws"], p["we"]))
    for i, (a, aws, awe) in enumerate(spans):
        for b, bws, bwe in spans[i + 1:]:
            if any(s1 < e2 and s2 < e1 for s1, e1 in _segments(aws, awe) for s2, e2 in _segments(bws, bwe)):
                f.errors.append(f"Periods {a} and {b} overlap ({aws}–{awe} and {bws}–{bwe}); "
                                "a minute may belong to one period only")
    common: list[Restriction] = []
    if f.v("dark") == "1":
        if light_sensor is None:
            f.errors.append("Only when dark: this sensor has no light-level entry on the bridge")
        else:
            common.append(DarkIs(light_sensor, True))
    common += _daylight(f, False, daylight_sensor)
    if f.v("only_off") == "1":
        common.append(GroupIs(g, False))
    plans: list[tuple[int, list[Action], int, str]] = []  # (k, motion actions, after s, then)
    for k, p in enumerate(ps, 1):
        what = f"Period {k}"
        m = p["m"] or "scene"
        acts: list[Action] = []
        if m == "scene":
            sc = _scene(f, f"p{k}_m_s", what)
            if sc:
                acts.append(RecallScene(g, sc))
        elif m == "on":
            acts.append(SetGroup(g, on=True, bri=_bri(_int(f, f"p{k}_m_p", 1, 100, 100, what))))
        elif m == "nothing":
            f.errors.append(f"{what}: pick what motion does. A period where motion does nothing is a gap between "
                            "periods: remove it instead")
        else:
            f.errors.append(f"{what}: {m!r} is not an action")
        after = _int(f, f"p{k}_after", 0, 1439, 0, f"{what} · no motion for")
        then = p["then"] or "off"
        if then not in ("off", "dim"):
            f.errors.append(f"{what} · then: {then!r} is not offered")
        if then == "dim" and after * 60 + 30 > 86399:
            f.errors.append(f"{what} · no motion for: too long to add the 30 s warning")
        plans.append((k, acts, after * 60, then))
    if f.errors:
        return None
    flagged = [k for k, _, secs, _ in plans if secs]
    progs: list[Program] = []
    for (k, acts, secs, then), window in zip(plans, windows, strict=True):
        flag = f"@p{k}"
        claim = (SetFlag(flag, True),) if secs else ()
        others = tuple(SetFlag(f"@p{j}", False) for j in flagged if j != k)
        progs.append(Behavior(Presence(presence_sensor, True), (*acts, *claim, *others), (*window, *common)))
        if not secs:
            continue
        mine = (FlagIs(flag, True),)
        if then == "dim":
            progs.append(Behavior(Presence(presence_sensor, False, secs), (SetGroup(g, bri=_bri(20)),), mine))
            progs.append(Behavior(Presence(presence_sensor, False, secs + 30),
                                  (SetGroup(g, on=False), SetFlag(flag, False)), mine))
        else:
            progs.append(Behavior(Presence(presence_sensor, False, secs), (SetGroup(g, on=False), SetFlag(flag, False)),
                                  mine))
    if f.v("only_off") == "1" and flagged:  # turned off by hand: forget every claim (as one period does with @a)
        progs.append(Behavior(GroupPower(g, False), tuple(SetFlag(f"@p{j}", False) for j in flagged)))
    try:
        return Automation(auto_id(bridge_id, device_id), _name(device_name, 17), tuple(progs),
                          virtuals=tuple(Virtual(f"p{k}", flag=True) for k in flagged))
    except ModelError as e:
        f.errors.append(f"Not a valid program: {e}")
        return None


def check_scenes(f: Form, fits: Mapping[str, bool]) -> None:
    """Every picked scene (recall, cycle step, motion) must light the target room: `fits[id]` is False for
    a scene that shares no light with it, e.g. one kept from the previous room.
    Unknown ids are left to the compiler (MISSING / FOREIGN_SCENE)."""
    picked = [(k, f.vals[k]) for k in sorted(f.vals) if k.endswith("_s")]
    picked += [(k + "_c", x) for k, xs in sorted(f.cyc.items()) for x in xs]
    for k, sid in picked:
        if fits.get(sid) is False:
            f.errors.append(f"{k}: that scene does not include any light in this room; pick one of its scenes")


# ------------------------------------------------------------------------- plain words
_REASONS: Mapping[str, str] = {
    "FOREIGN_ADDRESS": "it would change something Hue Bridge UI does not own",
    "FOREIGN_SCENE": "it recalls a scene another app made; Hue Bridge UI only recalls scenes it made itself "
                     "(duplicate the scene in Hue Bridge UI first)",
    "SCHEDULE_OP": "it writes a schedule, and Hue Bridge UI v0.1 never authors schedules",
    "RESOURCELINK_OP": "it writes a resourcelink, and Hue Bridge UI v0.1 never authors resourcelinks",
    "RECYCLE_TARGET": "it points at another app's auto-delete (recycle) resource",
    "LINK_FOREIGN": "its bundle would list something Hue Bridge UI does not own",
    "LINK_CAP": "it makes more resources than one bundle can list (64)",
    "CYCLE": "the rules could set each other off in a loop",
    "CYCLE_UNKNOWN": "a possible loop runs through a schedule whose effect Hue Bridge UI cannot read",
    "CAPACITY": "the bridge is too full: it would leave fewer free slots than the reserve kept for other apps",
    "ALLOWLIST": "it asks for a change outside what Hue Bridge UI is allowed to write",
    "NAME_LENGTH": "a name is too long for the bridge once Hue Bridge UI's tag is added",
    "MISSING": "something it refers to is not on the bridge",
    "UNSUPPORTED": "the bridge cannot do this the way it was asked",
    "RULE_LIMIT": "one rule would need more than 8 conditions or 8 actions",
    "ID_POISONED": "the bridge gave Hue Bridge UI an id that another app's rule still names (often a dead rule); "
                   "Hue Bridge UI stopped the install and removes what it made; anything it could not remove yet "
                   "stays listed as installed and is retried",
    "SCHEDULE_KEY_MISSING": "it runs at a clock time, and this bridge has no Hue Bridge UI schedule key (hue_bridge_ui#sched) yet",
}


def reason_words(code: str) -> str:
    return _REASONS.get(code, "the compiler refused it")


def _groups(names: Mapping[str, str], gid: str) -> str:
    return names.get(f"g{gid}", f"group {gid}")


_OPS = {"eq": "=", "gt": ">", "lt": "<"}
_DAYMASK = re.compile(r"^W(\d{1,3})/")


def _mem(parts: Sequence[str]) -> str:
    return parts[1].removeprefix("$ref:") if len(parts) > 1 else "?"


def _dur(v: str) -> str:
    m = re.match(r"^PT(\d\d):(\d\d):(\d\d)$", v)
    if not m:
        return v
    h, mi, se = (int(x) for x in m.groups())
    out = [f"{h} h" if h else "", f"{mi} min" if mi else "", f"{se} s" if se else ""]
    return " ".join(x for x in out if x) or "0 s"


def _window_text(v: str) -> str:
    days = ""
    m = _DAYMASK.match(v)
    if m:
        mask = int(m.group(1))
        days = " " + ",".join(d.capitalize() for d, bit in WEEKDAY_BITS.items() if mask & bit)
        v = v[m.end():]
    t = v.replace("T", "").split("/")
    return f"between {t[0][:5]}–{t[1][:5]}{days}" if len(t) == 2 else f"time {v}"


_AUTH_PREFIX = re.compile(r"^/api/[^/]+(?=/)")


def _rel(address: object) -> str:
    """A v1 address made resource-relative: `/api/<username>/groups/1/action` -> `/groups/1/action`, so a
    bridge credential in another app's rule never reaches a page."""
    return _AUTH_PREFIX.sub("", str(address))


def _subject(a: str, parts: Sequence[str], names: Mapping[str, str]) -> str:
    """What a condition address watches, in words (for "<x> changes")."""
    for suffix, word in (("/buttonevent", "button"), ("/presence", "motion"), ("/dark", "darkness"),
                         ("/daylight", "daylight"), ("/localtime", "the time"), ("/lightlevel", "light level")):
        if a.endswith(suffix):
            return word
    if a.endswith(("/any_on", "/all_on")) and parts[:1] == ["groups"] and len(parts) > 1:
        return f"{_groups(names, parts[1])} on/off"
    if a.endswith(("/status", "/flag")):
        return f"memory {_mem(parts)}"
    if a.endswith("/lastupdated") and parts[:1] == ["sensors"] and len(parts) > 1:
        return f"sensor {parts[1]}"
    return a or "something"


def _dx_implied(a: str, seen: set[str]) -> bool:
    """A `dx` is implied by another condition only on the SAME field (`any_on` changing is
    not described by `all_on` = false). The one pairing: a `dx` on `lastupdated` is implied by any condition on
    that resource (`/sensors/5/state/lastupdated` beside `/sensors/5/state/buttonevent` is the same event)."""
    return a in seen or (a.endswith("/lastupdated") and any(s.rsplit("/", 1)[0] == a.rsplit("/", 1)[0] for s in seen))


def describe_rule(body: Mapping[str, Any], names: Mapping[str, str]) -> str:
    """One rule in plain-ish words: 'when <conditions> → <actions>'. For display only."""
    conds: list[str] = []
    changes: list[tuple[str, str]] = []  # (address, words) of each dx condition
    seen: set[str] = set()  # addresses some other condition already describes
    for c in body.get("conditions") or []:
        if not isinstance(c, Mapping):
            continue
        a, op, v = _rel(c.get("address", "")), str(c.get("operator", "")), c.get("value")
        parts = a.strip("/").split("/")
        if op == "dx":
            # "on the change": implied by the trigger it pairs with, and said explicitly when it IS the trigger
            # (a dx-only rule is never "always")
            changes.append((a, f"{_subject(a, parts, names)} changes"))
            continue
        seen.add(a)
        if op == "ddx":
            conds.append(f"{_dur(str(v))} later")
            continue
        if op == "stable":
            conds.append(f"unchanged for {_dur(str(v))}")
            continue
        if a.endswith("/buttonevent") and op == "eq" and str(v).isdigit():
            n = int(str(v))
            ev = {0: "press", 1: "hold", 2: "tap", 3: "release after hold"}.get(n % 1000, f"event {n}")
            conds.append(f"button {n // 1000} {ev}")
        elif a.endswith("/presence"):
            conds.append("motion" if str(v) == "true" else "no motion")
        elif a.endswith("/dark"):
            conds.append("dark" if str(v) == "true" else "light out")
        elif a.endswith("/daylight"):
            conds.append("daylight" if str(v) == "true" else "no daylight")
        elif a.endswith("/any_on") and len(parts) > 1:
            if op == "eq":
                conds.append(f"{_groups(names, parts[1])} is {'on' if str(v) == 'true' else 'off'}")
        elif a.endswith("/localtime"):
            w = _window_text(str(v))
            if op == "not in":  # the bridge's negated window: true OUTSIDE the range
                w = w.replace("between ", "outside ", 1)
            elif op != "in":
                w = f"time {op} {v}"
            conds.append(w)
        elif a.endswith("/status") or a.endswith("/flag"):
            conds.append(f"memory {_mem(parts)} {_OPS.get(op, op)} {v}")
        elif op:
            conds.append(f"{a} {op} {v if v is not None else ''}".strip())
    acts: list[str] = []
    for x in body.get("actions") or []:
        if not isinstance(x, Mapping):
            continue
        a = _rel(x.get("address", ""))
        raw = x.get("body")
        b: Mapping[str, Any] = raw if isinstance(raw, Mapping) else {}
        parts = a.strip("/").split("/")
        tgt = _groups(names, parts[1]) if parts[:1] == ["groups"] and len(parts) > 1 else \
            names.get(f"l{parts[1]}", f"light {parts[1]}") if parts[:1] == ["lights"] and len(parts) > 1 else ""
        if tgt:
            if "scene" in b:
                acts.append(f"{tgt}: scene {names.get('s' + str(b['scene']), str(b['scene']))}")
            elif b.get("on") is False:
                acts.append(f"{tgt}: off")
            elif "bri_inc" in b:
                n = int(b["bri_inc"]) if isinstance(b["bri_inc"], int) else 0
                acts.append(f"{tgt}: stop dimming" if n == 0 else f"{tgt}: {'brighter' if n > 0 else 'dimmer'}")
            elif b.get("on") is True:
                pct = f" {round(int(b['bri']) * 100 / 254)}%" if isinstance(b.get("bri"), int) else ""
                acts.append(f"{tgt}: on{pct}")
            elif isinstance(b.get("bri"), int) and set(b) <= {"bri", "transitiontime"}:
                # `bri` without `on: true` leaves an off target off
                acts.append(f"{tgt}: brightness {round(int(b['bri']) * 100 / 254)}% if on")
            else:
                acts.append(f"{tgt}: {', '.join(sorted(map(str, b)))}")
        elif parts[:1] == ["sensors"]:
            val = next(iter(b.values()), None) if len(b) == 1 else json.dumps(dict(b), sort_keys=True)
            acts.append(f"memory {_mem(parts)} := {json.dumps(val) if isinstance(val, bool) else val}")
        else:
            acts.append(a)
    # a dx whose address no other condition names is the trigger itself: say it first
    conds = [w for addr, w in changes if not _dx_implied(addr, seen)] + conds
    return f"{' + '.join(conds) or 'always'} → {'; '.join(acts) or 'nothing'}"


def _pct_words(f: Form, k: str, default: int) -> str:
    try:
        return f"{int(f.v(k) or default)}%"
    except ValueError:
        return f"{default}%"


def _act_words(f: Form, s: Slot, room: str, scene_name: Mapping[str, str]) -> str:
    a = f.v(s.key)
    if a == "scene":
        w = f"{room} → {scene_name.get(f.v(s.key + '_s'), 'a scene (pick one)')}"
    elif a == "cycle":
        ids = f.cyc.get(s.key, [])
        w = f"{room} cycles " + (" → ".join(scene_name.get(x, x) for x in ids) if ids else "(pick 2+ scenes)")
    elif a == "on":
        w = f"{room} on at {_pct_words(f, s.key + '_p', 100)}"
    elif a == "off":
        w = f"{room} off"
    elif a == "toggle":
        w = f"{room} on or off"
    elif a in ("up", "down"):
        w = f"{room} {'brighter' if a == 'up' else 'dimmer'}" + (
            " while held; letting go stops" if s.gesture == "hold" else f" by {_pct_words(f, s.key + '_p', 20)}")
    elif a == "stop":
        w = "stop dimming"
    else:
        return ""
    t = f.v(s.key + "_t")
    if a in ("scene", "on") and t and t != "0":
        w += f", then off after {t} min"
    return w


def _window_words(f: Form) -> str:
    if not f.v("ws") or not f.v("we"):
        return ""
    days = ""
    if f.days and len(f.days) < 7:
        days = " on " + ", ".join(d.capitalize() for d in f.days)
    return f" Only between {f.v('ws')} and {f.v('we')} by the bridge clock{days}."


def switch_summary(sl: Sequence[Slot], f: Form, room: str, scene_name: Mapping[str, str],
                   has_ring: bool) -> str:
    parts = []
    for s in sl:
        w = _act_words(f, s, room, scene_name)
        if w:
            parts.append(f"{s.label} · {s.event.lower()}: {w}")
    if has_ring and f.v("ring") not in ("", "0"):
        parts.append(f"turning the ring: {room} brightness in {f.v('ring')}% steps")
    if not parts:
        return "Nothing is bound yet. Pick a room, then an action for any button event."
    return "; ".join(parts) + "." + _window_words(f)


def _motion_when(f: Form, room: str, dark_lux: int | None) -> str:
    conds = []
    if f.v("dark") == "1":
        conds.append(f"it is dark{f' (below about {dark_lux} lux)' if dark_lux else ''}")
    if f.v("daylight") == "1":
        conds.append("it is between sunset and sunrise")
    if f.v("only_off") == "1":
        conds.append(f"{room} is off")
    return f" when {' and '.join(conds)}" if conds else ""


def motion_summary(f: Form, room: str, scene_name: Mapping[str, str], dark_lux: int | None) -> str:
    ps = motion_periods(f)
    if len(ps) > 1:
        when = _motion_when(f, room, dark_lux)
        parts = []
        for p in ps:
            m = p["m"] or "scene"
            span = f"{p['ws'] or '?'}–{p['we'] or '?'}"
            act = (f"{room} → {scene_name.get(p['m_s'], 'a scene (pick one)')}" if m == "scene" else
                   f"{room} on at {p['m_p'] or '100'}%" if m == "on" else "nothing")
            w = f"{span} · motion{when}: {act}"
            if p["after"] and p["after"] != "0":
                w += (f"; no motion {p['after']} min: dim to 20%, then off 30 s later" if p["then"] == "dim"
                      else f"; no motion {p['after']} min: off")
            parts.append(w)
        return (". ".join(parts) + ". By the bridge clock. A period's off follows the light it turned on, even "
                "after the period ends.")
    return _motion_summary_one(_single(f, ps[0]), room, scene_name, dark_lux)


def _motion_summary_one(f: Form, room: str, scene_name: Mapping[str, str], dark_lux: int | None) -> str:
    m = f.v("m", "scene")
    when = _motion_when(f, room, dark_lux)
    if m == "scene":
        first = f"Motion{when}: {room} → {scene_name.get(f.v('m_s'), 'a scene (pick one)')}."
    elif m == "on":
        first = f"Motion{when}: {room} on at {_pct_words(f, 'm_p', 100)}."
    else:
        first = "Motion turns nothing on."
    after = f.v("after")
    if after and after != "0" and f.v("only_off") == "1" and m in ("scene", "on"):
        first += (" The timer only follows light this sensor turned on; switching the room off cancels it,"
                  " but the bridge cannot see a scene picked while it is on.")
    if after and after != "0":
        if f.v("then") == "dim":
            first += f" No motion for {after} min: dim {room} to 20%, then off 30 s later unless motion returns."
        else:
            first += f" No motion for {after} min: {room} off."
    return first + _window_words(f).replace("Only", "Motion only counts", 1) if _window_words(f) else first


# ------------------------------------------------------------------------- device context
def entry_of(entries: Sequence[tuple[str, Mapping[str, Any]]], typ: str) -> tuple[str, Mapping[str, Any]] | None:
    return next(((i, b) for i, b in entries if b.get("type") == typ), None)


def dark_lux(entries: Sequence[tuple[str, Mapping[str, Any]]]) -> int | None:
    """The light sensor's own dark threshold (`config.tholddark`, a lightlevel) as lux."""
    e = entry_of(entries, "ZLLLightLevel")
    t = (e[1].get("config") or {}).get("tholddark") if e else None
    return round(10 ** ((t - 1) / 10000)) if isinstance(t, int) and not isinstance(t, bool) else None


def device_rules(rules: Sequence[tuple[str, Mapping[str, Any]]], sensor_ids: Sequence[str]) -> list[tuple[str, Mapping[str, Any]]]:
    """Rules on the bridge with a condition on any of this device's sensor entries (who programs it today)."""
    want = tuple(f"/sensors/{s}/" for s in sensor_ids)
    out = []
    for rid, body in rules:
        conds = body.get("conditions") or []
        if any(isinstance(c, Mapping) and str(c.get("address", "")).startswith(want) for c in conds):
            out.append((rid, body))
    return sorted(out, key=lambda kv: (str(kv[1].get("name") or ""), int(kv[0]) if kv[0].isdigit() else 0))


def _window_of(body: Mapping[str, Any]) -> str:
    for a, op, v in _conds(body):
        if a.endswith("/localtime") and op in ("in", "not in"):
            w = _window_text(str(v))
            return w.replace("between ", "outside ", 1) if op == "not in" else w
    return "all day"


def motion_now(rows: Sequence[Mapping[str, Any]], presence_sensor: str) -> tuple[list[tuple[str, list[Mapping[str, Any]]]], bool]:
    """the ENABLED rules on a motion sensor's entries, grouped by their time window in words ("between
    07:00–22:00", "all day"), all-day first then by start; and whether ours and an enabled foreign rule both run on
    its presence entry. `rows` as for `switch_grid`."""
    groups: dict[str, list[Mapping[str, Any]]] = {}
    for r in rows:
        if r["status"] == "enabled":
            groups.setdefault(_window_of(r["body"]), []).append(r)
    order = sorted(groups, key=lambda w: (w != "all day", w.split(" ", 1)[-1]))
    pres = [r for r in rows if r["status"] == "enabled" and _on_sensor(r["body"], presence_sensor)]
    both = any(r["ours"] for r in pres) and any(not r["ours"] for r in pres)
    return [(w, groups[w]) for w in order], both


# ------------------------------------------------------------------------- physical inputs (grid)
def _conds(body: Mapping[str, Any]) -> list[tuple[str, str, object]]:
    """(resource-relative address, operator, value) of every well-formed condition."""
    return [(_rel(c.get("address", "")), str(c.get("operator", "")), c.get("value"))
            for c in body.get("conditions") or [] if isinstance(c, Mapping)]


def _button_events(body: Mapping[str, Any], sensor: str) -> tuple[int, int] | None:
    """The `buttonevent` values a rule can fire on, as one inclusive interval, or None when it reads no buttonevent
    on `sensor`. The rule's conditions are a conjunction: `eq` pins, `gt`/`lt` bound, and they intersect; any other
    operator (`dx`, `ddx`, ...) leaves the value open. An empty intersection never fires (lo > hi). A `dx` on the
    sensor's `lastupdated` fires on every press, so with no buttonevent condition it leaves the value open too,
    unless a `ddx`/`stable` on it makes the rule a delayed timer (a helper, not a press)."""
    lo, hi, seen = 0, 1 << 31, False
    conds = _conds(body)
    upd = f"/sensors/{sensor}/state/lastupdated"
    if any(a == upd and op == "dx" for a, op, _ in conds) and \
            not any(a == upd and op in ("ddx", "stable") for a, op, _ in conds):
        seen = True
    for a, op, v in conds:
        if a != f"/sensors/{sensor}/state/buttonevent":
            continue
        seen = True
        n = int(str(v)) if str(v).isdigit() else None
        if n is None:
            continue
        if op == "eq":
            lo, hi = max(lo, n), min(hi, n)
        elif op == "gt":
            lo = max(lo, n + 1)
        elif op == "lt":
            hi = min(hi, n - 1)
    return (lo, hi) if seen else None


def _on_sensor(body: Mapping[str, Any], sensor: str) -> bool:
    return any(a.startswith(f"/sensors/{sensor}/") for a, _, _ in _conds(body))


def conflicts(rules: Sequence[tuple[str, Mapping[str, Any]]], source: Automation) -> list[str]:
    """the ids of the rules in `rules` that also run on a physical input `source` binds.

    `rules` are the bridge's NON-ours rules (the caller judges ownership with); only `enabled` ones count. A
    binding on any gesture of button n conflicts with every rule whose condition reads that sensor's `buttonevent`
    at n000..n003 (or reads it with no single value); a ring binding with every rule on the rotary sensor; a
    motion binding with every rule on the presence sensor. The target group is not part of the test."""
    buttons: set[tuple[str, int]] = set()
    whole: set[str] = set()
    for p in source.programs:
        t = p.trigger
        if isinstance(t, Button):
            buttons.add((t.sensor, t.button))
        elif isinstance(t, (Rotary, Presence)):
            whole.add(t.sensor)
    out = []
    for rid, body in rules:
        if body.get("status") != "enabled":
            continue
        spans = {s: _button_events(body, s) for s, _ in buttons}
        hit = any(_on_sensor(body, s) for s in whole) or any(
            (sp := spans[s]) is not None and max(sp[0], n * 1000) <= min(sp[1], n * 1000 + 3) for s, n in buttons)
        if hit:
            out.append(rid)
    return sorted(out, key=lambda x: (int(x) if x.isdigit() else 0, x))


# the columns of the "what it does now" grid, per kind: (label, buttonevent % 1000)
_TAP, _HOLD, _LETGO, _PRESS = ("tap", 2), ("hold", 1), ("let go after hold", 3), ("press", 0)
_GRID_COLS: Mapping[str, tuple[tuple[str, int], ...]] = {
    "dimmer": (_TAP, _HOLD, _LETGO, _PRESS), "dial": (_TAP, _HOLD), "rocker": (("flip", 0),), "push": (_PRESS,),
}


@dataclass(frozen=True)
class GridRow:
    label: str  # "On" / "Input 1" / "Button 2" / "Ring"
    cells: tuple[tuple[Mapping[str, Any], ...], ...]  # one tuple of rule rows per column (the ring row has one)
    both_run: bool  # an ours rule and an enabled foreign rule on this physical input


@dataclass(frozen=True)
class Grid:
    cols: tuple[str, ...]
    rows: tuple[GridRow, ...]
    helpers: tuple[Mapping[str, Any], ...]  # rules on the device with no buttonevent / ring condition
    other: tuple[Mapping[str, Any], ...]  # buttonevent rules on an event this grid has no column for


def switch_grid(kind: str, inputs: int, devicemode: str, button_sensor: str, rotary_sensor: str | None,
                rows: Sequence[Mapping[str, Any]]) -> Grid:
    """"What it does now": button x gesture, every rule on that buttonevent, ours and foreign.

    `rows` are the device's rules as the page shows them: dicts with at least `body`, `status` and `ours` (bool).
    Disabled and `resourcedeleted` rules stay in their cell (the template dims them). A rule on several events
    sits in each matching cell."""
    key = "push" if kind == "wall" and "pushbutton" in devicemode else "rocker" if kind == "wall" else kind
    cols = _GRID_COLS.get(key, ())
    if kind == "dimmer":
        labels = ["On", "Brighter", "Dimmer", "Off"]
    elif kind == "dial":
        labels = [f"Button {n}" for n in range(1, 5)]
    else:
        labels = [f"Input {n}" if inputs > 1 else "Switch" for n in range(1, inputs + 1)]
    code_col = {code: i for i, (_, code) in enumerate(cols)}
    cells: list[list[list[Mapping[str, Any]]]] = [[[] for _ in cols] for _ in labels]
    ring: list[Mapping[str, Any]] = []
    helpers: list[Mapping[str, Any]] = []
    other: list[Mapping[str, Any]] = []
    for r in rows:
        body: Mapping[str, Any] = r["body"]
        span = _button_events(body, button_sensor)
        on_ring = rotary_sensor is not None and _on_sensor(body, rotary_sensor)
        placed = False
        if span is not None:  # every cell whose event the rule's buttonevent interval admits (a range: several)
            for i in range(len(labels)):
                for code, j in code_col.items():
                    if span[0] <= (i + 1) * 1000 + code <= span[1]:
                        cells[i][j].append(r)
                        placed = True
        if on_ring:
            ring.append(r)
        elif not placed:
            (other if span is not None else helpers).append(r)

    def both(rs: Sequence[Mapping[str, Any]]) -> bool:
        return any(x["ours"] and x["status"] == "enabled" for x in rs) and \
            any(not x["ours"] and x["status"] == "enabled" for x in rs)

    def on_input(n: int) -> list[Mapping[str, Any]]:
        """Every rule on button n at any event it emits (n000..n003), not just the visible columns (a dial shows tap/hold but also emits press and let-go)."""
        return [x for x in rows if (sp := _button_events(x["body"], button_sensor)) is not None
                and max(sp[0], n * 1000) <= min(sp[1], n * 1000 + 3)]

    grid_rows = [GridRow(lab, tuple(tuple(c) for c in row), both(on_input(i)))
                 for i, (lab, row) in enumerate(zip(labels, cells, strict=True), start=1)]
    if rotary_sensor is not None:
        grid_rows.append(GridRow("Ring", (tuple(ring),), both(ring)))
    return Grid(tuple(c for c, _ in cols), tuple(grid_rows), tuple(helpers), tuple(other))
