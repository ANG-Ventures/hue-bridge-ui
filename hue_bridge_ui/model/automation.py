"""The automation SOURCE ("Automation source"): what a user edits.

Typed, immutable data. The compiler (`hue_bridge_ui.backend.hue_v1_rules`) turns an `Automation`
into v1 rules + CLIP memory sensors; nothing here knows about bridges, addresses or
ownership (`model/` imports no bridge/writer/backend code).

Shape:
  Automation(name, programs, restrictions, gated)
    program = Behavior(trigger, actions, restrictions)       one trigger -> an action sequence
            | Cycle(trigger, steps, restrictions, reset_after_s)  successive activations walk steps

  triggers      Button (press/hold/short-release/long-release; hold synthesised for switches
                without native hold), Rotary, Presence, Dark, Daylight, GroupPower,
                VirtualValue, VirtualFlag. Sensor triggers take `after_s` = "true for N s"
                (compiled to `ddx`: countdowns, delayed off). Clock triggers (v0.2): At (time +
                weekdays), On (one date-time), Every (interval, optionally n times); each takes
                `random_s` (jitter) and compiles to a schedule of ours.
  restrictions  TimeWindow (bridge-local clock, weekday mask), GroupIs, PresenceIs, DarkIs,
                DaylightIs, VirtualIs, FlagIs. All AND-ed.
  actions       RecallScene, SetGroup, SetLight, StepGroup (relative bri/ct, incl. stop = 0),
                Toggle (true-state), FadeOff, Alert, EnableSensor, SetVirtual, SetFlag,
                RunAutomation (start/stop a gated automation), Wait (splits the sequence:
                later actions run N s after the earlier ones), Raw (generic editor escape:
                one v1 action, validated by the compiler like any other).

Schedules are authored only as the compiled shape of a clock trigger; a `Raw` action at a
schedule or a resourcelink is representable here only so the compiler can refuse it with a reason code.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, fields
from enum import IntEnum, StrEnum
from types import MappingProxyType
from typing import Any, TypeAlias, cast

from hue_bridge_ui.core.buttons import GESTURE_CODES

__all__ = [
    "SCHEMA_VERSION", "Action", "Alert", "At", "Automation", "Behavior", "Button", "Clock", "Cycle", "Dark", "DarkIs",
    "Daylight", "DaylightIs", "EnableSensor", "Every", "FadeOff", "FlagIs", "Gesture", "GroupIs", "GroupPower",
    "ModelError", "On", "Presence", "PresenceIs", "Program", "Raw", "RecallScene", "Restriction", "Rotary",
    "RunAutomation", "SetFlag", "SetGroup", "SetLight", "SetVirtual", "StepGroup", "TimeWindow", "Toggle",
    "Trigger", "Virtual", "VirtualFlag", "VirtualIs", "VirtualValue", "Wait", "WEEKDAY_BITS", "freeze_json", "from_json",
    "thaw_json", "to_json",
]

SCHEMA_VERSION = 1


class ModelError(ValueError):
    """The source is not well-formed (independent of any bridge)."""


class Gesture(StrEnum):
    """A button interaction phase. v1 encodes it as the last digits of `buttonevent`."""

    press = "press"  # x000 initial press
    hold = "hold"  # x001 hold (repeats ~1/s while held: "repeat")
    short_release = "short_release"  # x002
    long_release = "long_release"  # x003

    @property
    def code(self) -> int:
        return GESTURE_CODES[self.value]


class _Day(IntEnum):
    mon = 64
    tue = 32
    wed = 16
    thu = 8
    fri = 4
    sat = 2
    sun = 1


WEEKDAY_BITS: Mapping[str, int] = {d.name: d.value for d in _Day}
_HMS = re.compile(r"^([01]\d|2[0-3]):[0-5]\d:[0-5]\d$")
# a bridge id, or `@name` = a memory sensor this automation declares (`Automation.virtuals`)
_ID = re.compile(r"^@?[A-Za-z0-9_-]{1,32}$")
_VNAME = re.compile(r"^[a-z][a-z0-9_]{0,15}$")
# the `/api/<username>/` prefix of an authenticated v1 path (any username, ours or foreign)
_API_PREFIX = re.compile(r"^/api/[^/]*/")


def freeze_json(v: Any) -> Any:
    """A JSON value made immutable all the way down: objects -> read-only mappings over a fresh
    dict, arrays -> tuples. The ONE way a nested JSON value enters the model (nothing is shared
    with the caller's containers)."""
    if isinstance(v, Mapping):
        return MappingProxyType({str(k): freeze_json(x) for k, x in v.items()})
    if isinstance(v, (list, tuple)):
        return tuple(freeze_json(x) for x in v)
    return v


def thaw_json(v: Any) -> Any:
    """The inverse of `freeze_json`: a FRESH plain-JSON value (dicts, lists) nothing else holds.
    The ONE way a model value leaves the model."""
    if isinstance(v, Mapping):
        return {str(k): thaw_json(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [thaw_json(x) for x in v]
    return v


def _bool(what: str, v: object) -> bool:
    if not isinstance(v, bool):
        raise ModelError(f"{what} must be true/false, got {v!r}")
    return v


def _int(what: str, v: object) -> int:
    if isinstance(v, bool) or not isinstance(v, int):
        raise ModelError(f"{what} must be an integer, got {v!r}")
    return v


def _id(what: str, v: object) -> str:
    if not isinstance(v, str) or not _ID.match(v):
        raise ModelError(f"{what}: bad id {v!r}")
    return v


def _secs(what: str, v: object, *, lo: int = 1, hi: int = 86399) -> int:
    if isinstance(v, bool) or not isinstance(v, int) or not lo <= v <= hi:
        raise ModelError(f"{what}: seconds must be an int in [{lo}, {hi}], got {v!r}")
    return v


# ------------------------------------------------------------------------------- triggers
@dataclass(frozen=True, slots=True)
class Button:
    sensor: str
    button: int  # 1..4 (the thousands digit of buttonevent)
    gesture: Gesture = Gesture.short_release
    # None = infer from the device type; False = synthesise hold (1 s ddx + memory flag)
    native_hold: bool | None = None

    def __post_init__(self) -> None:
        _id("button.sensor", self.sensor)
        if isinstance(self.button, bool) or not isinstance(self.button, int) or not 1 <= self.button <= 9:
            raise ModelError(f"button number must be 1..9, got {self.button!r}")
        try:
            object.__setattr__(self, "gesture", Gesture(self.gesture))
        except ValueError:
            raise ModelError(f"unknown gesture {self.gesture!r}") from None


@dataclass(frozen=True, slots=True)
class Rotary:
    sensor: str
    clockwise: bool = True

    def __post_init__(self) -> None:
        _id("rotary.sensor", self.sensor)


@dataclass(frozen=True, slots=True)
class Presence:
    sensor: str
    present: bool = True
    after_s: int = 0  # 0 = on the change; N = still so N s later (ddx)

    def __post_init__(self) -> None:
        _id("presence.sensor", self.sensor)
        _secs("presence.after_s", self.after_s, lo=0)


@dataclass(frozen=True, slots=True)
class Dark:
    sensor: str
    dark: bool = True
    after_s: int = 0

    def __post_init__(self) -> None:
        _id("dark.sensor", self.sensor)
        _secs("dark.after_s", self.after_s, lo=0)


@dataclass(frozen=True, slots=True)
class Daylight:
    sensor: str
    daylight: bool = True
    after_s: int = 0

    def __post_init__(self) -> None:
        _id("daylight.sensor", self.sensor)
        _secs("daylight.after_s", self.after_s, lo=0)


@dataclass(frozen=True, slots=True)
class GroupPower:
    group: str
    on: bool = True

    def __post_init__(self) -> None:
        _id("group_power.group", self.group)


@dataclass(frozen=True, slots=True)
class VirtualValue:
    sensor: str
    value: int
    after_s: int = 0

    def __post_init__(self) -> None:
        _id("virtual.sensor", self.sensor)
        _secs("virtual.after_s", self.after_s, lo=0)


@dataclass(frozen=True, slots=True)
class VirtualFlag:
    sensor: str
    flag: bool = True
    after_s: int = 0

    def __post_init__(self) -> None:
        _id("flag.sensor", self.sensor)
        _secs("flag.after_s", self.after_s, lo=0)


# ------------------------------------------------------------------- clock triggers
# Times are bridge-local (the bridge's `config.timezone`); compiled to a v1 schedule.
MAX_RANDOM_S = 3600
MIN_INTERVAL_S = 60
MAX_INTERVAL_S = 359999  # PThh:mm:ss holds 99:59:59
_DATETIME = re.compile(r"^\d{4}-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])T([01]\d|2[0-3]):[0-5]\d:[0-5]\d$")


def _random(what: str, v: object) -> int:
    return _secs(f"{what}.random_s", v, lo=0, hi=MAX_RANDOM_S)


def _weekdays(days: Sequence[str]) -> tuple[str, ...]:
    out = tuple(days)
    for d in out:
        if d not in WEEKDAY_BITS:
            raise ModelError(f"unknown weekday {d!r}")
    if len(set(out)) != len(out):
        raise ModelError("duplicate weekday")
    return out


@dataclass(frozen=True, slots=True)
class At:
    """Every day (`weekdays == ()`) or on the given weekdays, at `time` (F1 `W<mask>/Thh:mm:ss`)."""

    time: str
    weekdays: tuple[str, ...] = ()
    random_s: int = 0  # > 0: fire anywhere in a window of this size around `time` (F5)

    def __post_init__(self) -> None:
        if not isinstance(self.time, str) or not _HMS.match(self.time):
            raise ModelError(f"at.time must be HH:MM:SS, got {self.time!r}")
        object.__setattr__(self, "weekdays", _weekdays(self.weekdays))
        _random("at", self.random_s)

    @property
    def mask(self) -> int:
        return sum(WEEKDAY_BITS[d] for d in self.weekdays) if self.weekdays else sum(WEEKDAY_BITS.values())


@dataclass(frozen=True, slots=True)
class On:
    """Once, at a bridge-local date and time (F2 `YYYY-MM-DDThh:mm:ss`)."""

    datetime: str
    random_s: int = 0

    def __post_init__(self) -> None:
        if not isinstance(self.datetime, str) or not _DATETIME.match(self.datetime):
            raise ModelError(f"on.datetime must be YYYY-MM-DDTHH:MM:SS, got {self.datetime!r}")
        _random("on", self.random_s)


@dataclass(frozen=True, slots=True)
class Every:
    """Every `interval_s` from install, forever (F3 `R/PT…`) or `times` times (F4 `Rnn/PT…`)."""

    interval_s: int
    times: int | None = None
    random_s: int = 0

    def __post_init__(self) -> None:
        _secs("every.interval_s", self.interval_s, lo=MIN_INTERVAL_S, hi=MAX_INTERVAL_S)
        if self.times is not None and not 1 <= self.times <= 99:
            raise ModelError(f"every.times must be 1..99, got {self.times!r}")
        _random("every", self.random_s)


Clock: TypeAlias = At | On | Every
Trigger: TypeAlias = Button | Rotary | Presence | Dark | Daylight | GroupPower | VirtualValue | VirtualFlag | Clock


# --------------------------------------------------------------------------- restrictions
@dataclass(frozen=True, slots=True)
class TimeWindow:
    """Bridge-local clock window `start..end` (may wrap midnight), optional weekday mask."""

    start: str
    end: str
    weekdays: tuple[str, ...] = ()  # () = every day

    def __post_init__(self) -> None:
        for v in (self.start, self.end):
            if not isinstance(v, str) or not _HMS.match(v):
                raise ModelError(f"time must be HH:MM:SS, got {v!r}")
        object.__setattr__(self, "weekdays", _weekdays(self.weekdays))

    @property
    def mask(self) -> int | None:
        return None if not self.weekdays else sum(WEEKDAY_BITS[d] for d in self.weekdays)


@dataclass(frozen=True, slots=True)
class GroupIs:
    group: str
    on: bool

    def __post_init__(self) -> None:
        _id("group_is.group", self.group)


@dataclass(frozen=True, slots=True)
class PresenceIs:
    sensor: str
    present: bool

    def __post_init__(self) -> None:
        _id("presence_is.sensor", self.sensor)


@dataclass(frozen=True, slots=True)
class DarkIs:
    sensor: str
    dark: bool

    def __post_init__(self) -> None:
        _id("dark_is.sensor", self.sensor)


@dataclass(frozen=True, slots=True)
class DaylightIs:
    sensor: str
    daylight: bool

    def __post_init__(self) -> None:
        _id("daylight_is.sensor", self.sensor)


@dataclass(frozen=True, slots=True)
class VirtualIs:
    sensor: str
    op: str  # eq | gt | lt
    value: int

    def __post_init__(self) -> None:
        _id("virtual_is.sensor", self.sensor)
        if self.op not in ("eq", "gt", "lt"):
            raise ModelError(f"virtual_is.op must be eq/gt/lt, got {self.op!r}")


@dataclass(frozen=True, slots=True)
class FlagIs:
    sensor: str
    flag: bool

    def __post_init__(self) -> None:
        _id("flag_is.sensor", self.sensor)


Restriction: TypeAlias = TimeWindow | GroupIs | PresenceIs | DarkIs | DaylightIs | VirtualIs | FlagIs


# -------------------------------------------------------------------------------- actions
def _bri(v: int | None) -> None:
    if v is not None and (isinstance(v, bool) or not isinstance(v, int) or not 1 <= v <= 254):
        raise ModelError(f"bri must be 1..254, got {v!r}")


def _tt(v: int | None) -> None:
    if v is not None and (isinstance(v, bool) or not isinstance(v, int) or not 0 <= v <= 65535):
        raise ModelError(f"transitiontime must be 0..65535 (x100 ms), got {v!r}")


@dataclass(frozen=True, slots=True)
class RecallScene:
    group: str
    scene: str
    transitiontime: int | None = None

    def __post_init__(self) -> None:
        _id("recall.group", self.group)
        _id("recall.scene", self.scene)
        _tt(self.transitiontime)


@dataclass(frozen=True, slots=True)
class SetGroup:
    group: str
    on: bool | None = None
    bri: int | None = None
    ct: int | None = None
    xy: tuple[float, float] | None = None
    hue: int | None = None
    sat: int | None = None
    transitiontime: int | None = None

    def __post_init__(self) -> None:
        _id("set_group.group", self.group)
        _light_fields(self)


@dataclass(frozen=True, slots=True)
class SetLight:
    light: str
    on: bool | None = None
    bri: int | None = None
    ct: int | None = None
    xy: tuple[float, float] | None = None
    hue: int | None = None
    sat: int | None = None
    transitiontime: int | None = None

    def __post_init__(self) -> None:
        _id("set_light.light", self.light)
        _light_fields(self)


def _light_fields(a: SetGroup | SetLight) -> None:
    _bri(a.bri)
    _tt(a.transitiontime)
    if a.ct is not None and (isinstance(a.ct, bool) or not 153 <= a.ct <= 500):
        raise ModelError(f"ct must be 153..500, got {a.ct!r}")
    if a.xy is not None:
        xy = tuple(a.xy)
        if len(xy) != 2 or not all(isinstance(v, (int, float)) and 0 <= v <= 1 for v in xy):
            raise ModelError(f"xy must be two floats in [0, 1], got {a.xy!r}")
        object.__setattr__(a, "xy", (float(xy[0]), float(xy[1])))
    if a.hue is not None and not 0 <= a.hue <= 65535:
        raise ModelError("hue must be 0..65535")
    if a.sat is not None and not 0 <= a.sat <= 254:
        raise ModelError("sat must be 0..254")
    if all(getattr(a, f) is None for f in ("on", "bri", "ct", "xy", "hue", "sat")):
        raise ModelError("set action without any attribute")


@dataclass(frozen=True, slots=True)
class StepGroup:
    """Relative change; `bri_inc=0` stops a running brightness transition."""

    group: str
    bri_inc: int | None = None
    ct_inc: int | None = None
    transitiontime: int | None = None

    def __post_init__(self) -> None:
        _id("step.group", self.group)
        _tt(self.transitiontime)
        if self.bri_inc is None and self.ct_inc is None:
            raise ModelError("step without bri_inc/ct_inc")
        if self.bri_inc is not None and not -254 <= self.bri_inc <= 254:
            raise ModelError("bri_inc must be -254..254")
        if self.ct_inc is not None and not -65534 <= self.ct_inc <= 65534:
            raise ModelError("ct_inc out of range")


@dataclass(frozen=True, slots=True)
class Toggle:
    """True-state toggle: reads the group's `any_on` (expands to two rules)."""

    group: str

    def __post_init__(self) -> None:
        _id("toggle.group", self.group)


@dataclass(frozen=True, slots=True)
class FadeOff:
    group: str
    seconds: int = 4

    def __post_init__(self) -> None:
        _id("fade_off.group", self.group)
        _secs("fade_off.seconds", self.seconds, lo=0, hi=6553)


@dataclass(frozen=True, slots=True)
class Alert:
    group: str
    long: bool = False

    def __post_init__(self) -> None:
        _id("alert.group", self.group)


@dataclass(frozen=True, slots=True)
class EnableSensor:
    sensor: str
    on: bool

    def __post_init__(self) -> None:
        _id("enable_sensor.sensor", self.sensor)


@dataclass(frozen=True, slots=True)
class SetVirtual:
    sensor: str
    value: int

    def __post_init__(self) -> None:
        _id("set_virtual.sensor", self.sensor)
        if isinstance(self.value, bool) or not isinstance(self.value, int):
            raise ModelError("set_virtual.value must be an int")


@dataclass(frozen=True, slots=True)
class SetFlag:
    sensor: str
    flag: bool

    def __post_init__(self) -> None:
        _id("set_flag.sensor", self.sensor)


@dataclass(frozen=True, slots=True)
class RunAutomation:
    """Start/stop a GATED automation of ours, named by its gate sensor id."""

    gate_sensor: str
    run: bool

    def __post_init__(self) -> None:
        _id("run.gate_sensor", self.gate_sensor)


@dataclass(frozen=True, slots=True)
class Wait:
    seconds: int

    def __post_init__(self) -> None:
        _secs("wait.seconds", self.seconds)


@dataclass(frozen=True, slots=True)
class Raw:
    """One v1 rule action as text (generic editor). Validated, never trusted."""

    address: str
    body: Mapping[str, Any]
    method: str = "PUT"

    def __post_init__(self) -> None:
        if not isinstance(self.address, str) or not isinstance(self.body, Mapping):
            raise ModelError("raw action needs an address string and a body object")
        # a pasted authenticated address (`/api/<username>/...`) loses its username HERE, so the
        # credential never reaches the source, its export, a snapshot, the journal or state.db
        object.__setattr__(self, "address", _API_PREFIX.sub("/", self.address, count=1))
        object.__setattr__(self, "body", freeze_json(self.body))


Action: TypeAlias = (RecallScene | SetGroup | SetLight | StepGroup | Toggle | FadeOff | Alert | EnableSensor
                     | SetVirtual | SetFlag | RunAutomation | Wait | Raw)


# ------------------------------------------------------------------------------- programs
@dataclass(frozen=True, slots=True)
class Behavior:
    trigger: Trigger
    actions: tuple[Action, ...]
    restrictions: tuple[Restriction, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "actions", tuple(self.actions))
        object.__setattr__(self, "restrictions", tuple(self.restrictions))
        if not self.actions or all(isinstance(a, Wait) for a in self.actions):
            raise ModelError("behavior without an action")
        if isinstance(self.actions[0], Wait) or isinstance(self.actions[-1], Wait):
            raise ModelError("a wait must sit between actions")


@dataclass(frozen=True, slots=True)
class Cycle:
    """Successive activations of `trigger` run steps[0], steps[1], ... and wrap."""

    trigger: Trigger
    steps: tuple[tuple[Action, ...], ...]
    restrictions: tuple[Restriction, ...] = ()
    reset_after_s: int | None = None  # idle this long -> the next activation starts at step 0

    def __post_init__(self) -> None:
        steps = tuple(tuple(s) for s in self.steps)
        object.__setattr__(self, "steps", steps)
        object.__setattr__(self, "restrictions", tuple(self.restrictions))
        if not 2 <= len(steps) <= 10:
            raise ModelError("a cycle has 2..10 steps")
        for s in steps:
            if not s or any(isinstance(a, (Wait, Toggle)) for a in s):
                raise ModelError("cycle steps need actions and take no wait/toggle")
        if self.reset_after_s is not None:
            _secs("cycle.reset_after_s", self.reset_after_s)


Program: TypeAlias = Behavior | Cycle


@dataclass(frozen=True, slots=True)
class Virtual:
    """A memory sensor the automation owns, referenced as `@name` (integer status or flag)."""

    name: str
    flag: bool = False  # False = CLIPGenericStatus (int), True = CLIPGenericFlag (bool)
    initial: int = 0

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not _VNAME.match(self.name) or self.name == "gate":
            raise ModelError(f"virtual name must match {_VNAME.pattern} and not be 'gate': {self.name!r}")
        _bool("virtual.flag", self.flag)
        if isinstance(self.initial, bool) or not isinstance(self.initial, int):
            raise ModelError("virtual.initial must be an int")


@dataclass(frozen=True, slots=True)
class Automation:
    id: str
    name: str
    programs: tuple[Program, ...]
    restrictions: tuple[Restriction, ...] = ()  # AND-ed onto every program
    gated: bool = False  # has a run/stop gate `@gate` (memory flag, starts running)
    virtuals: tuple[Virtual, ...] = ()
    version: int = field(default=SCHEMA_VERSION)

    def __post_init__(self) -> None:
        if not isinstance(self.id, str) or not _ID.match(self.id) or self.id.startswith("@"):
            raise ModelError(f"automation.id: bad id {self.id!r}")
        if not isinstance(self.name, str) or not self.name.strip():
            raise ModelError("automation needs a name")
        _bool("automation.gated", self.gated)
        object.__setattr__(self, "programs", tuple(self.programs))
        object.__setattr__(self, "restrictions", tuple(self.restrictions))
        object.__setattr__(self, "virtuals", tuple(self.virtuals))
        if not self.programs:
            raise ModelError("automation without programs")
        if isinstance(self.version, bool) or not isinstance(self.version, int) or self.version != SCHEMA_VERSION:
            raise ModelError(f"unknown source version {self.version}")
        names = [v.name for v in self.virtuals]
        if len(set(names)) != len(names):
            raise ModelError("duplicate virtual name")


# --------------------------------------------------------------------- strict booleans
def _strict_bools(cls: type[Any]) -> None:
    """Every `bool` / `bool | None` field of `cls` is checked at construction: a string or an int
    is a ModelError, never a truthiness the compiler would emit.
    Likewise every `int` / `int | None` field: a string, float, bool or (required) None is a
    ModelError, never a value the compiler stringifies or treats as zero. Ranges stay with each class."""
    req = [f.name for f in fields(cls) if f.type == "bool"]
    opt = [f.name for f in fields(cls) if f.type == "bool | None"]
    ireq = [f.name for f in fields(cls) if f.type == "int"]
    iopt = [f.name for f in fields(cls) if f.type == "int | None"]
    orig = cls.__post_init__

    def post(self: Any) -> None:
        for n in req:
            _bool(f"{cls.__name__}.{n}", getattr(self, n))
        for n in opt:
            if getattr(self, n) is not None:
                _bool(f"{cls.__name__}.{n}", getattr(self, n))
        for n in ireq:
            _int(f"{cls.__name__}.{n}", getattr(self, n))
        for n in iopt:
            if getattr(self, n) is not None:
                _int(f"{cls.__name__}.{n}", getattr(self, n))
        orig(self)
    cls.__post_init__ = post


# ------------------------------------------------------------------------- JSON round-trip
_KINDS: Mapping[str, type[Any]] = {
    "button": Button, "rotary": Rotary, "presence": Presence, "dark": Dark, "daylight": Daylight,
    "group_power": GroupPower, "virtual_value": VirtualValue, "virtual_flag": VirtualFlag,
    "at": At, "on": On, "every": Every,
    "time_window": TimeWindow, "group_is": GroupIs, "presence_is": PresenceIs, "dark_is": DarkIs,
    "daylight_is": DaylightIs, "virtual_is": VirtualIs, "flag_is": FlagIs,
    "recall_scene": RecallScene, "set_group": SetGroup, "set_light": SetLight, "step_group": StepGroup,
    "toggle": Toggle, "fade_off": FadeOff, "alert": Alert, "enable_sensor": EnableSensor,
    "set_virtual": SetVirtual, "set_flag": SetFlag, "run_automation": RunAutomation, "wait": Wait, "raw": Raw,
}
_KIND_OF: Mapping[type[Any], str] = {v: k for k, v in _KINDS.items()}
for _c in (*_KINDS.values(), Virtual, Automation):
    _strict_bools(_c)


def _leaf_to_json(obj: Any) -> dict[str, Any]:
    out: dict[str, Any] = {"kind": _KIND_OF[type(obj)]}
    for f in fields(obj):
        v = getattr(obj, f.name)
        if v is None or (f.name in ("after_s", "random_s") and v == 0) or (f.name == "weekdays" and not v):
            continue
        out[f.name] = v.value if isinstance(v, StrEnum) else thaw_json(v)
    return out


def _leaf_from_json(d: object, allowed: Sequence[type[Any]]) -> Any:
    if not isinstance(d, Mapping):
        raise ModelError(f"expected an object, got {d!r}")
    cls = _KINDS.get(str(d.get("kind")))
    if cls is None or cls not in allowed:
        raise ModelError(f"kind {d.get('kind')!r} not allowed here")
    names = {f.name for f in fields(cls)}
    extra = set(d) - names - {"kind"}
    if extra:
        raise ModelError(f"{d.get('kind')}: unknown keys {sorted(extra)}")
    kw = {k: (tuple(v) if isinstance(v, list) else v) for k, v in d.items() if k != "kind"}
    try:
        return cls(**kw)
    except TypeError as e:
        raise ModelError(f"{d.get('kind')}: {e}") from None


_TRIGGERS = (Button, Rotary, Presence, Dark, Daylight, GroupPower, VirtualValue, VirtualFlag, At, On, Every)
_RESTRICTIONS = (TimeWindow, GroupIs, PresenceIs, DarkIs, DaylightIs, VirtualIs, FlagIs)
_ACTIONS = (RecallScene, SetGroup, SetLight, StepGroup, Toggle, FadeOff, Alert, EnableSensor, SetVirtual, SetFlag,
            RunAutomation, Wait, Raw)


def to_json(a: Automation) -> dict[str, Any]:
    progs: list[dict[str, Any]] = []
    for p in a.programs:
        if isinstance(p, Behavior):
            progs.append({"kind": "behavior", "trigger": _leaf_to_json(p.trigger),
                          "actions": [_leaf_to_json(x) for x in p.actions],
                          "restrictions": [_leaf_to_json(x) for x in p.restrictions]})
        else:
            d: dict[str, Any] = {"kind": "cycle", "trigger": _leaf_to_json(p.trigger),
                                 "steps": [[_leaf_to_json(x) for x in s] for s in p.steps],
                                 "restrictions": [_leaf_to_json(x) for x in p.restrictions]}
            if p.reset_after_s is not None:
                d["reset_after_s"] = p.reset_after_s
            progs.append(d)
    return {"version": a.version, "id": a.id, "name": a.name, "gated": a.gated, "programs": progs,
            "restrictions": [_leaf_to_json(x) for x in a.restrictions],
            "virtuals": [{"name": v.name, "flag": v.flag, "initial": v.initial} for v in a.virtuals]}


# the keys each non-leaf object may carry (leaves are checked against their dataclass fields): an
# unknown key is refused at every level, never dropped (a misspelled
# `restrictions` silently made a windowed automation unrestricted)
_AUTOMATION_KEYS = frozenset({"version", "id", "name", "gated", "programs", "restrictions", "virtuals"})
_PROGRAM_KEYS: Mapping[str, frozenset[str]] = {
    "behavior": frozenset({"kind", "trigger", "actions", "restrictions"}),
    "cycle": frozenset({"kind", "trigger", "steps", "restrictions", "reset_after_s"}),
}


def _only(what: str, d: Mapping[str, Any], allowed: frozenset[str]) -> None:
    extra = set(d) - allowed
    if extra:
        raise ModelError(f"{what}: unknown keys {sorted(map(str, extra))}")


def from_json(d: object) -> Automation:
    if not isinstance(d, Mapping):
        raise ModelError("automation must be an object")
    _only("automation", d, _AUTOMATION_KEYS)
    progs: list[Program] = []
    for p in d.get("programs") or []:
        if not isinstance(p, Mapping):
            raise ModelError("program must be an object")
        allowed = _PROGRAM_KEYS.get(str(p.get("kind")))
        if allowed is None:
            raise ModelError(f"unknown program kind {p.get('kind')!r}")
        _only(str(p.get("kind")), p, allowed)
        restr = tuple(_leaf_from_json(x, _RESTRICTIONS) for x in p.get("restrictions") or [])
        trig = cast(Trigger, _leaf_from_json(p.get("trigger"), _TRIGGERS))
        if p.get("kind") == "behavior":
            progs.append(Behavior(trig, tuple(_leaf_from_json(x, _ACTIONS) for x in p.get("actions") or []), restr))
        elif p.get("kind") == "cycle":
            steps = tuple(tuple(_leaf_from_json(x, _ACTIONS) for x in s) for s in p.get("steps") or [])
            progs.append(Cycle(trig, steps, restr, p.get("reset_after_s")))
        else:
            raise ModelError(f"unknown program kind {p.get('kind')!r}")
    virts: list[Virtual] = []
    for v in d.get("virtuals") or []:
        if not isinstance(v, Mapping) or set(v) - {"name", "flag", "initial"}:
            raise ModelError(f"bad virtual {v!r}")
        virts.append(Virtual(v["name"] if "name" in v else "", v.get("flag", False), v.get("initial", 0)))
    if "id" not in d or "name" not in d:
        raise ModelError("automation needs an id and a name")
    return Automation(d["id"], d["name"], tuple(progs),
                      tuple(_leaf_from_json(x, _RESTRICTIONS) for x in d.get("restrictions") or []),
                      d.get("gated", False), tuple(virts), d.get("version", SCHEMA_VERSION))
