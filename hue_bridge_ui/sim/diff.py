"""Behaviour diff: run two rule sets over the same event alphabet and list every divergent trace
(). Imports only `hue_bridge_ui.core` and `hue_bridge_ui.sim`.

    diff(world, original, compiled, switches, *, budget) -> DiffResult

`world`    a v1 dump (lights, groups, scenes, sensors, config) WITHOUT the rules under test
`original` `{rule id: body}` (the cluster's enabled rules) + `{sensor id: body}` (its memory sensors)
`compiled` the same for the program that replaces them (a plan's `$ref:` ids are fine)
`switches` `{sensor id: kind}` for the physical inputs the cluster binds (`switch` | `tap` | `rotary`)

The alphabet: per switch button, the gestures `short` (press, release), `hold` (press, 2 repeats,
long release) and `press` for a Tap; per rotary `cw` / `ccw`; per group the rules read, `on` / `off` from
outside (a restriction's truth value changing); plus `idle` (6 s with no input, so timers run out). Every sequence of 1..`max_len` symbols (default 3) is run from every initial truth value of the
groups the rules read: every light of those groups independently on or off (`_worlds`), so `any_on` and
`all_on` differ; at most one outside group flip per sequence, and after each symbol the observable state
(every light's on, bri, ct, xy, hue, sat, colormode) of both runs is compared. Group 0 (every light) is a
group like any other. A rule chain that loops (`RuleLoop`) on EITHER side is a divergence. Memory sensors are NOT observable: they are how each side keeps
its mode. Scene recall uses the actual member lightstates; unknown scene power refuses certification.
Action-target power is varied too. Observations include alert, every gesture event and timer deadline;
pending timers beyond the six-second settlement horizon refuse rather than silently compare equal.
Time-restricted programs also run at each restriction boundary and either side, over a full week.

Coverage floor: every ORIGINAL rule must fire at least once over the alphabet, else `coverage` lists the
ones that never did (the caller refuses `IMPORT_UNSUPPORTED:coverage`). Budget: more than `budget` engine
steps refuses `budget` (`IMPORT_UNSUPPORTED:budget`).
"""

from __future__ import annotations

import copy
import itertools
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from hue_bridge_ui.sim.rules import RuleLoop, Sim, _pt
from hue_bridge_ui.sim.supported import OBSERVED_LIGHT_KEYS, Unproven, bound_switches, quiescent, validate

__all__ = ["DEFAULT_BUDGET", "Divergence", "DiffResult", "Symbol", "Unproven", "alphabet", "diff", "mode_values", "scene_states"]

DEFAULT_BUDGET = 2_000_000  # engine steps per side: inputs + timer evaluations + rule fires
_OBS = tuple(sorted(OBSERVED_LIGHT_KEYS))
_GAP = 0.4  # seconds between the parts of one gesture and between symbols
_IDLE = 6.0
_CLOCK_RESOLUTION = 1.0  # localtime conditions are evaluated at whole seconds


@dataclass(frozen=True, slots=True)
class Symbol:
    name: str
    sensor: str  # the input sensor, or `groups/<id>` for an outside power change of a group
    events: tuple[tuple[float, Mapping[str, Any]], ...]  # (wait before, state written)


@dataclass(frozen=True, slots=True)
class Divergence:
    world: Mapping[str, Any]  # initial power per light (`l<id>`) and mode value per memory (`m<id>`)
    trace: tuple[str, ...]  # symbol names up to and including the divergent one
    light: str
    field: str
    original: Any
    compiled: Any


@dataclass(frozen=True, slots=True)
class DiffResult:
    divergent: tuple[Divergence, ...]
    coverage_missing: tuple[str, ...]  # original rule ids that never fired
    runs: int
    steps: int
    over_budget: bool = False
    fired_original: Mapping[str, int] = field(default_factory=dict)
    fired_compiled: Mapping[str, int] = field(default_factory=dict)


class _Budget(Exception):
    pass


def alphabet(switches: Mapping[str, str], buttons: Mapping[str, Sequence[int]],
             groups: Sequence[str] = ()) -> list[Symbol]:
    """The input symbols for `switches` (`{sensor: kind}`); `buttons` = the button numbers per switch;
    `groups` = the groups the rules read, each flipped on / off from outside (another app, a wall switch):
    a restriction's truth value changing mid-sequence."""
    out: list[Symbol] = []
    for sid in sorted(switches, key=_natural):
        kind = switches[sid]
        if kind == "rotary":
            out.append(Symbol(f"{sid}:cw", sid, ((0.0, {"expectedrotation": 60, "rotaryevent": 1}),)))
            out.append(Symbol(f"{sid}:ccw", sid, ((0.0, {"expectedrotation": -60, "rotaryevent": 1}),)))
            continue
        for b in sorted(buttons.get(sid, ())):
            if kind == "tap":
                from hue_bridge_ui.core.buttons import TAP_CODES
                if b in TAP_CODES:
                    out.append(Symbol(f"{sid}:b{b}:press", sid, ((0.0, {"buttonevent": TAP_CODES[b]}),)))
                continue
            base = b * 1000
            out.append(Symbol(f"{sid}:b{b}:short", sid, ((0.0, {"buttonevent": base}),
                                                          (_GAP, {"buttonevent": base + 2}))))
            out.append(Symbol(f"{sid}:b{b}:hold", sid, ((0.0, {"buttonevent": base}),
                                                         (0.8, {"buttonevent": base + 1}),
                                                         (1.0, {"buttonevent": base + 1}),
                                                         (_GAP, {"buttonevent": base + 3}))))
    for g in groups:
        out.append(Symbol(f"g{g}:on", f"groups/{g}", ((0.0, {"on": True}),)))
        out.append(Symbol(f"g{g}:off", f"groups/{g}", ((0.0, {"on": False}),)))
    out.append(Symbol("idle", "", ((_IDLE, {}),)))
    return out


def scene_states(dump: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """Actual per-member scene states. Unknown power cannot drive a sound group guard."""
    out: dict[str, dict[str, Any]] = {}
    for sid, sc in sorted((dump.get("scenes") or {}).items()):
        states = sc.get("lightstates") or {}
        members = {str(lid) for lid in sc.get("lights") or []}
        if any(not isinstance(states.get(lid, {}).get("on"), bool) for lid in members):
            raise Unproven("scene_power")
        out[sid] = {lid: dict(states[lid]) for lid in members}
    return out


def _natural(s: str) -> tuple[str, int, str]:
    head = s.rstrip("0123456789")
    tail = s[len(head):]
    return (head, int(tail), "") if tail else (s, -1, s)


def _groups_read(*rule_sets: Mapping[str, Mapping[str, Any]]) -> list[str]:
    out: set[str] = set()
    for rs in rule_sets:
        for r in rs.values():
            for c in r.get("conditions") or []:
                p = str(c.get("address", "")).strip("/").split("/")
                if len(p) == 4 and p[0] == "groups" and p[3] in ("any_on", "all_on"):
                    out.add(p[1])
    return sorted(out, key=_natural)


def _referenced(dump: Mapping[str, Any], *rule_sets: Mapping[str, Mapping[str, Any]]) -> dict[str, set[str]]:
    """The groups, lights, scenes and sensors the rules name (and the lights those groups/scenes hold): the
    only part of the bridge a run can read or change. Copying the rest per run is pure cost."""
    out: dict[str, set[str]] = {"groups": set(), "lights": set(), "scenes": set(), "sensors": set()}
    for rs in rule_sets:
        for r in rs.values():
            for c in list(r.get("conditions") or []) + list(r.get("actions") or []):
                p = str(c.get("address", "")).strip("/").split("/")
                if len(p) >= 2 and p[0] in out:
                    out[p[0]].add(p[1])
                sc = (c.get("body") or {}).get("scene") if isinstance(c.get("body"), Mapping) else None
                if sc is not None:
                    out["scenes"].add(str(sc))
    for gid in list(out["groups"]):
        out["lights"] |= _group_lights(dump, gid)
    for sid in list(out["scenes"]):
        out["lights"] |= {str(x) for x in ((dump.get("scenes") or {}).get(sid) or {}).get("lights") or []}
    return out


def _group_lights(dump: Mapping[str, Any], gid: str) -> set[str]:
    """A group's lights; group 0 (absent from /groups on a real bridge) is every light."""
    g = (dump.get("groups") or {}).get(gid)
    if g is None and gid == "0":
        return {str(x) for x in dump.get("lights") or {}}
    return {str(x) for x in (g or {}).get("lights") or []}


def _slice(dump: Mapping[str, Any], keep: Mapping[str, set[str]]) -> dict[str, Any]:
    out: dict[str, Any] = {"config": copy.deepcopy(dict(dump.get("config") or {}))}
    for cls in ("groups", "lights", "scenes", "sensors"):
        src = dump.get(cls) or {}
        out[cls] = {k: copy.deepcopy(src[k]) for k in sorted(keep[cls]) if k in src}
    return out


def _world(base: Mapping[str, Any], rules: Mapping[str, Mapping[str, Any]],
           sensors: Mapping[str, Mapping[str, Any]], world: Mapping[str, Any],
           scenes: Mapping[str, dict[str, Any]], mode_map: Mapping[str, str] | None) -> Sim:
    """`mode_map`: original memory id -> this side's id (None = this IS the original side). `base`,
    `rules`, `sensors` and `scenes` are pre-serialised (`_frozen`): a JSON round trip is the per-run copy."""
    dump = json.loads(base_json(base))
    dump["rules"] = {rid: {**r, "status": "enabled"} for rid, r in json.loads(base_json(rules)).items()}
    dump.setdefault("sensors", {}).update(json.loads(base_json(sensors)))
    for key, v in world.items():
        if not key.startswith("m"):
            continue
        target = key[1:] if mode_map is None else mode_map.get(key[1:])
        st = (dump["sensors"].get(target) or {}).get("state") if target is not None else None
        if isinstance(st, dict):
            st["flag" if isinstance(v, bool) else "status"] = v
    for key, v in world.items():
        if key.startswith("l"):
            light = dump.get("lights", {}).get(key[1:])
            if light is not None:
                light.setdefault("state", {})["on"] = v
    if "clock" in world:
        dump["config"]["localtime"] = world["clock"]
    return Sim(dump, json.loads(base_json(scenes)))


class _Frozen(dict[str, Any]):
    """A mapping that carries its own JSON text (computed once), so each run copies it by `json.loads`."""

    text: str


def _frozen(m: Mapping[str, Any]) -> _Frozen:
    f = _Frozen(m)
    f.text = json.dumps(m, sort_keys=True)
    return f


def base_json(m: Mapping[str, Any]) -> str:
    return m.text if isinstance(m, _Frozen) else json.dumps(m, sort_keys=True)


_LIGHTS_EXHAUSTIVE = 4  # up to this many lights in the groups read: every on/off combination
_ACTION_AXIS_MAX = 6  # action-target lights outside the guard set: every on/off combination, else refuse


def _action_axis(guard: Sequence[Mapping[str, Any]], targets: Sequence[str]) -> list[dict[str, Any]]:
    """The guard worlds x every on/off combination of the action-target lights the guards do not read. A
    SEPARATE axis, so adding targets never demotes an exhaustive guard enumeration (`world_bound` past the cap)."""
    if len(targets) > _ACTION_AXIS_MAX:
        raise Unproven("world_bound")
    combos = [dict(zip((f"l{t}" for t in targets), v, strict=True))
              for v in itertools.product((False, True), repeat=len(targets))]
    return [{**g, **c} for g in guard for c in combos]


def _worlds(group_lights: Mapping[str, Sequence[str]], modes: Mapping[str, Sequence[Any]]) -> list[dict[str, Any]]:
    """Initial worlds: the power of each light of the groups the rules read, set INDEPENDENTLY (so a group can
    be mixed: `any_on` true, `all_on` false), x every mode value of every memory sensor (`modes`).
    Up to `_LIGHTS_EXHAUSTIVE` lights: every combination. More: `world_bound` (certification never samples
    guard worlds). Keys: `l<light>` and `m<sensor>`."""
    lights = sorted({lid for ls in group_lights.values() for lid in ls}, key=_natural)
    if len(lights) > _LIGHTS_EXHAUSTIVE:
        raise Unproven("world_bound")  # guard set past the exhaustive bound
    ls = [dict(zip(lights, t, strict=True)) for t in itertools.product((False, True), repeat=len(lights))]
    mk = sorted(modes, key=_natural)
    out: list[dict[str, Any]] = []
    for world in ls:
        for vals in itertools.product(*(tuple(modes[m]) for m in mk)):
            out.append({**{f"l{k}": v for k, v in world.items()}, **{f"m{k}": v for k, v in zip(mk, vals, strict=True)}})
    return out


def mode_values(rules: Mapping[str, Mapping[str, Any]], sensors: Mapping[str, Mapping[str, Any]]) -> dict[str, tuple[Any, ...]]:
    """The values worth starting each memory sensor at: its current value plus every value an `eq` of these
    rules tests, and one value on each side of every `gt`/`lt` threshold (the "mode state" of the alphabet)."""
    out: dict[str, set[Any]] = {}
    for sid, b in sensors.items():
        st = b.get("state") or {}
        if "flag" in st:
            out[sid] = {False, True}
        elif "status" in st:
            out[sid] = {st.get("status")}
    for r in rules.values():
        for c in r.get("conditions") or []:
            p = str(c.get("address", "")).strip("/").split("/")
            if len(p) != 4 or p[0] != "sensors" or p[1] not in out or p[3] != "status":
                continue
            try:
                v = int(str(c.get("value")))
            except ValueError:
                continue
            op = c.get("operator")
            if op == "eq":
                out[p[1]].add(v)
            elif op == "lt":
                out[p[1]] |= {v - 1, v}
            elif op == "gt":
                out[p[1]] |= {v, v + 1}
    return {k: tuple(sorted(v, key=lambda x: (str(type(x)), x))) for k, v in out.items() if v != {None}}


def _sequences(syms: Sequence[Symbol], max_len: int) -> list[tuple[Symbol, ...]]:
    """Every sequence of 1..max_len symbols with at most ONE outside group flip, not idle-only."""
    out: list[tuple[Symbol, ...]] = []
    for n in range(1, max_len + 1):
        for seq in itertools.product(syms, repeat=n):
            if all(s.name == "idle" for s in seq) or sum(s.sensor.startswith("groups/") for s in seq) > 1:
                continue
            out.append(seq)
    return out


def _observe(sim: Sim) -> dict[str, dict[str, Any]]:
    return {lid: {f: json.dumps(lt.get("state", {}).get(f), sort_keys=True) for f in _OBS}
            for lid, lt in sorted(sim.dump.get("lights", {}).items())}


def _run(a: Sim, b: Sim, seq: Sequence[Symbol], counters: list[list[int]], budget: int,
         world: Mapping[str, Any]) -> Divergence | None:
    trace: list[str] = []
    first: Divergence | None = None

    def observe(location: str) -> None:
        nonlocal first
        if first is not None:
            return
        x, y = _observe(a), _observe(b)
        hit = next(((lid, f) for lid in sorted(x, key=_natural) for f in _OBS
                    if x[lid][f] != y.get(lid, {}).get(f)), None)
        if hit is not None:
            lid, f = hit
            first = Divergence(world, (*trace, location), lid, f, json.loads(x[lid][f]), json.loads(y[lid][f]))

    def advance(seconds: float, location: str) -> None:
        end = a.now + seconds
        while True:
            due = [t for sim in (a, b) for t in sim._deadlines() if a.now + 1e-9 < t <= end + 1e-9]
            target = min(due) if due else end
            for sim, counter in zip((a, b), counters, strict=True):
                _advance(sim, target - sim.now, counter, budget)
            observe(f"{location}:t={target:g}")
            if not due or target >= end - 1e-9:
                break

    for sym in seq:
        for index, (wait, state) in enumerate(sym.events):
            location = f"{sym.name}:event:{index}"
            advance(wait, location + ":wait")
            if state:
                for sim, counter in zip((a, b), counters, strict=True):
                    before = len(sim.fired)
                    if sym.sensor.startswith("groups/"):
                        sim.ext_group(sym.sensor.split("/", 1)[1], state)
                    else:
                        sim.ext_set(sym.sensor, state)
                    counter[0] += 1 + len(sim.fired) - before
                    if counter[0] > budget:
                        raise _Budget()
            observe(location)
        trace.append(sym.name)
        advance(_GAP, "gap")
    end = a.now + _IDLE
    # A pending timer beyond the declared six-second settlement is not certified.
    for sim in (a, b):
        if any(t > end + 1e-9 for t in sim._deadlines()):
            raise Unproven("timer_horizon")
    advance(_IDLE, "settle")
    for sim in (a, b):
        if any(t > sim.now + 1e-9 for t in sim._deadlines()):
            raise Unproven("timer_horizon")
    return first


def _advance(sim: Sim, seconds: float, counter: list[int], budget: int) -> None:
    before = len(sim.fired)
    counter[0] += sim.advance_exact(seconds)
    counter[0] += len(sim.fired) - before
    if counter[0] > budget:
        raise _Budget()


def _clocks(world: Mapping[str, Any], *rule_sets: Mapping[str, Mapping[str, Any]],
            gestures: Sequence[Symbol] = ()) -> list[str]:
    start = datetime.fromisoformat((world.get("config") or {}).get("localtime", "2026-10-31T12:00:00"))
    lengths = {sum(wait for wait, _ in s.events) for s in gestures if len(s.events) > 1}
    samples = {start}
    timers = sorted({_pt(str(c.get("value"))) for rs in rule_sets for r in rs.values()
                     for c in r.get("conditions") or [] if c.get("operator") in ("ddx", "stable")})
    # when, after a sample start, each gesture event lands (the moment a timer it restarts begins)
    offsets = {0.0} | {sum(wait for wait, _ in s.events[:i + 1]) for s in gestures for i in range(len(s.events))}
    for rs in rule_sets:
        for rule in rs.values():
            for cond in rule.get("conditions") or []:
                if cond.get("address") != "/config/localtime":
                    continue
                if any(s.name.endswith(":hold") and sum(wait for wait, _ in s.events) <= _CLOCK_RESOLUTION
                       for s in gestures):
                    raise Unproven("boundary_gesture")
                value = str(cond.get("value", ""))
                parts = value.split("/")
                if parts[0].startswith("W"):
                    parts = parts[1:]
                for index, boundary in enumerate(parts):
                    clock = datetime.strptime(boundary, "T%H:%M:%S").time()
                    # A full week also exercises day masks and wrapping windows.
                    for day in range(7):
                        point = datetime.combine(start.date() + timedelta(days=day), clock)
                        if index == 1:
                            point += timedelta(seconds=1)  # inclusive end; the exit is the next second
                        samples.update((point - timedelta(minutes=1), point, point + timedelta(minutes=1)))
                        samples.update(point - timedelta(seconds=offset) for offset in (1.0, *(n - 0.1 for n in lengths)))
                        # a timer T started at the sample start expires on this edge (entry or effective exit)
                        for t in timers:
                            if t > _IDLE:
                                raise Unproven("timer_window")
                            samples.update(point - timedelta(seconds=t + o) for o in offsets)
    return [s.isoformat(timespec="microseconds") for s in sorted(samples)]


def diff(world: Mapping[str, Any], original: tuple[Mapping[str, Mapping[str, Any]], Mapping[str, Mapping[str, Any]]],
         compiled: tuple[Mapping[str, Mapping[str, Any]], Mapping[str, Mapping[str, Any]]],
         switches: Mapping[str, str], buttons: Mapping[str, Sequence[int]], *, max_len: int = 3,
         budget: int = DEFAULT_BUDGET, mode_map: Mapping[str, str] | None = None) -> DiffResult:
    """`mode_map`: original memory sensor id -> the compiled side's id of the same memory (a mode the
    source keeps as a `Virtual`); a memory with no entry has no compiled counterpart."""
    o_rules, o_sensors = original
    c_rules, c_sensors = compiled
    validate(world, o_rules, o_sensors)
    validate(world, c_rules, c_sensors)
    bound_switches(world, switches)
    quiescent(world, (o_rules, o_sensors), (c_rules, c_sensors))
    groups = _groups_read(o_rules, c_rules)
    syms = alphabet(switches, buttons, groups)
    divergent: list[Divergence] = []
    fired_o: dict[str, int] = {r: 0 for r in o_rules}
    fired_c: dict[str, int] = {r: 0 for r in c_rules}
    counter = [0, 0]
    runs = 0
    keep = _referenced(world, o_rules, c_rules)
    base = _frozen(_slice(world, keep))
    scenes = _frozen(scene_states(base))
    o_rules, o_sensors = _frozen(o_rules), _frozen(o_sensors)
    c_rules, c_sensors = _frozen(c_rules), _frozen(c_sensors)
    seqs = _sequences(syms, max_len)
    power_groups = {g: sorted(_group_lights(base, g)) for g in groups}
    guard_lights = {lid for ls in power_groups.values() for lid in ls}
    targets = sorted(set(keep["lights"]) - guard_lights, key=_natural)
    clocks = _clocks(world, o_rules, c_rules, gestures=syms)
    worlds = [{**power, "clock": clock}
              for power in _action_axis(_worlds(power_groups, mode_values(o_rules, o_sensors)), targets)
              for clock in clocks]
    try:
        for on in worlds:
            for seq in seqs:
                a = _world(base, o_rules, o_sensors, on, scenes, None)
                b = _world(base, c_rules, c_sensors, on, scenes, mode_map or {})
                ca, cb = [counter[0]], [counter[1]]
                try:
                    hit = _run(a, b, seq, [ca, cb], budget, on)
                except RuleLoop:
                    hit = Divergence(on, tuple(s.name for s in seq), "*", "rule_loop", True, True)
                counter = [ca[0], cb[0]]
                runs += 1
                for _, rid in a.fired:
                    fired_o[rid] = fired_o.get(rid, 0) + 1
                for _, rid in b.fired:
                    fired_c[rid] = fired_c.get(rid, 0) + 1
                if hit is not None:
                    divergent.append(hit)
    except _Budget:
        return DiffResult(tuple(divergent), (), runs, max(counter), True, fired_o, fired_c)
    missing = tuple(sorted((r for r, n in fired_o.items() if n == 0), key=_natural))
    return DiffResult(tuple(divergent), missing, runs, max(counter), False, fired_o, fired_c)
