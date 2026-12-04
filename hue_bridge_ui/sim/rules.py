"""A v1 rule engine over a bridge dump, with a virtual clock (moved from
`tests/compiler/rulesim.py`). `hue_bridge_ui.sim` imports only `hue_bridge_ui.core` (import-linter row).

It evaluates the bridge's own rules after every state change, the way a Hue bridge does (API 1.78,
as measured on a test bridge and documented by the v1 rules reference):

  * a rule is evaluated when an attribute named in one of its conditions changes;
  * `dx` is true only for an attribute that changed in that very event;
  * `ddx PT…` is true once, when the attribute has stayed unchanged for the duration after a
    change (driven by `advance()`); `stable` likewise but checked on any evaluation;
  * `eq/gt/lt` compare the current value; `in` compares `/config/localtime` with
    `[W<mask>/]Thh:mm:ss/Thh:mm:ss` (wrapping midnight);
  * a CLIP sensor `state` write always bumps `lastupdated`; `status dx` fires only on a value
    change (measured on a test bridge, 2026-10-31);
  * rule actions apply instantly (no transitions); a group's `any_on`/`all_on` follow its lights.

`RuleEngine` is the engine as a mixin over `dump` / `lightstates` and the clock fields (the test
fake bridge `tests.compiler.rulesim.RuleBridge` mixes it into its write surface); `Sim` is the
standalone engine the importer's behaviour diff runs. A rule chain deeper than 64 raises `RuleLoop`.
"""

from __future__ import annotations

import functools
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from hue_bridge_ui.sim.supported import DEFAULT_TRANSITION, SPENT_ORIGIN, read_utc, timer_seconds

__all__ = ["Attr", "RuleEngine", "RuleLoop", "Sim"]

Attr = tuple[str, str, str]  # (cls, id, field)
_OFF_LIGHT_REFUSED = frozenset({"bri", "bri_inc", "ct", "ct_inc", "xy"})  # what an off light refuses (measured 10-26)


class RuleLoop(RuntimeError):
    pass


def _pt(v: str) -> float:
    return timer_seconds(v)


@functools.lru_cache(maxsize=4096)
def _attr(address: str) -> Attr | None:
    parts = address.strip("/").split("/")
    if len(parts) == 4 and parts[2] == "state":
        return (parts[0], parts[1], parts[3])
    if len(parts) == 4 and parts[0] == "sensors" and parts[2] == "config":
        return (parts[0], parts[1], parts[3])
    return None


def _as_str(v: Any) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    return str(v)


class RuleEngine:
    """The engine. The host class provides these attributes (dataclass fields in `Sim`)."""

    dump: dict[str, Any]
    lightstates: dict[str, dict[str, Any]]
    t0: datetime
    now: float
    changed_at: dict[Attr, float]
    ddx_done: dict[tuple[str, int], float]
    fired: list[tuple[float, str]]  # (t, rule id)
    depth: int
    held: dict[str, Any]  # a disabled sensor's value (served as null)

    def _init_engine(self) -> None:
        self.dump["config"]["localtime"] = self.localtime()
        for gid in self.dump.get("groups", {}):
            self._group_state(gid)

    # ------------------------------------------------------------------ clock
    def localtime(self) -> str:
        return (self.t0 + timedelta(seconds=self.now)).strftime("%Y-%m-%dT%H:%M:%S")

    def _stamp(self) -> str:
        """A CLIP sensor's `lastupdated` stamp (the test fake bridge stamps bridge UTC)."""
        return self.localtime()

    def advance(self, seconds: float, step: float = 0.1) -> None:
        end = self.now + seconds
        while self.now < end - 1e-9:
            self.now = min(end, self.now + step)
            self.dump["config"]["localtime"] = self.localtime()
            self._timers()

    def advance_exact(self, seconds: float) -> int:
        """`advance()` that jumps from one timer deadline to the next instead of ticking (same semantics:
        `_timers()` runs at every instant a `ddx`/`stable` delay can expire). Returns the evaluations run."""
        end = self.now + seconds
        n = 0
        while True:
            due = [t for t in self._deadlines() if self.now + 1e-9 < t <= end + 1e-9]
            if not due:
                break
            self.now = min(due)
            self.dump["config"]["localtime"] = self.localtime()
            self._timers()
            n += 1
        self.now = end
        self.dump["config"]["localtime"] = self.localtime()
        self._timers()
        return n + 1

    def _deadlines(self) -> list[float]:
        out = []
        for rid, r in self._rules():
            for i, c in enumerate(r.get("conditions") or []):
                if c.get("operator") not in ("ddx", "stable"):
                    continue
                a = _attr(str(c.get("address", "")))
                if a is None or a not in self.changed_at or self.ddx_done.get((rid, i)) == self.changed_at[a]:
                    continue
                out.append(self.changed_at[a] + _pt(str(c.get("value"))))
        return out

    # ------------------------------------------------------------------ reads
    def value(self, a: Attr) -> Any:
        cls, rid, fld = a
        res = self.dump.get(cls, {}).get(rid)
        if res is None:
            return None
        if cls == "sensors" and fld == "on":
            return (res.get("config") or {}).get("on")
        return (res.get("state") or {}).get(fld)

    # ------------------------------------------------------------------ evaluation
    def _cond(self, c: Mapping[str, Any], changed: set[Attr], key: tuple[str, int] | None, ddx_hit: bool) -> bool:
        op = c.get("operator")
        addr = str(c.get("address", ""))
        if addr == "/config/localtime":
            return op == "in" and self._in(str(c.get("value")))
        a = _attr(addr)
        if a is None:
            return False
        if op == "dx":
            return a in changed
        if op == "ddx":
            return ddx_hit
        if op == "stable":
            return a in self.changed_at and self.now - self.changed_at[a] + 1e-9 >= _pt(str(c.get("value")))
        v = self.value(a)
        w = str(c.get("value"))
        if op == "eq":
            return _as_str(v) == w
        try:
            if op == "gt":
                return float(v) > float(w)
            if op == "lt":
                return float(v) < float(w)
        except (TypeError, ValueError):
            return False
        return False

    def _in(self, value: str) -> bool:
        lt = self.t0 + timedelta(seconds=self.now)
        mask = None
        if value.startswith("W"):
            m, value = value[1:].split("/", 1)
            mask = int(m)
        a, b = (x.removeprefix("T") for x in value.split("/"))
        cur = lt.strftime("%H:%M:%S")
        inside = a <= cur <= b if a <= b else (cur >= a or cur <= b)
        if not inside or mask is None:
            return inside
        # the bridge tests the mask against the day the interval STARTED (measured on a test bridge, 2026-11-01
        # 00:03): after midnight in a wrapping window that is yesterday
        day = lt - timedelta(days=1) if a > b and cur <= b else lt
        return bool(mask & (64 >> day.weekday()))

    def _rules(self) -> list[tuple[str, dict[str, Any]]]:
        return [(rid, r) for rid, r in sorted(self.dump.get("rules", {}).items(), key=lambda kv: _rid_key(kv[0]))
                if r.get("status") == "enabled"]

    def _evaluate(self, changed: set[Attr]) -> None:
        if not changed:
            return
        self.depth += 1
        try:
            if self.depth > 64:
                raise RuleLoop("rule chain deeper than 64")
            hits = []
            for rid, r in self._rules():
                conds = r.get("conditions") or []
                named = {_attr(str(c.get("address", ""))) for c in conds}
                if not named & changed:
                    continue
                if any(c.get("operator") == "ddx" for c in conds):
                    continue  # a ddx rule fires from its timer only
                if all(self._cond(c, changed, None, False) for c in conds):
                    hits.append((rid, r))
            for rid, r in hits:
                self._run(rid, r)
        finally:
            self.depth -= 1

    def _timers(self) -> None:
        """Each rule whose delay expires at this instant runs in rule order, each judged after the previous
        one's effects (the frozen oracle's order, which the own engine matches: tests/engine/test_differential).
        Every delay of a rule that expires at this instant is judged TOGETHER, then all are spent: a rule with two
        `ddx` conditions expiring at once fires; at most one fire per rule per instant."""
        for rid, r in self._rules():
            conds = r.get("conditions") or []
            due: dict[int, float] = {}
            for i, c in enumerate(conds):
                # `ddx` fires once when its delay expires; so does `stable` (a modelling choice for foreign
                # rules only: the compiler never emits `stable`; the importer's physical calibration checks it)
                if c.get("operator") not in ("ddx", "stable"):
                    continue
                a = _attr(str(c.get("address", "")))
                if a is None or a not in self.changed_at:
                    continue
                t = self.changed_at[a]
                if self.now - t + 1e-9 < _pt(str(c.get("value"))) or self.ddx_done.get((rid, i)) == t:
                    continue
                due[i] = t
            if not due:
                continue
            self.ddx_done.update({(rid, i): t for i, t in due.items()})
            if all(self._cond(x, set(), (rid, j), j in due) for j, x in enumerate(conds)):
                self._run(rid, r)

    def _run(self, rid: str, r: dict[str, Any]) -> None:
        self.fired.append((self.now, rid))
        r["timestriggered"] = int(r.get("timestriggered", 0)) + 1
        r["lasttriggered"] = self.localtime()
        changed: set[Attr] = set()
        for act in r.get("actions") or []:
            changed |= self._apply(str(act["address"]), dict(act.get("body") or {}))
        self._evaluate(changed)

    # ------------------------------------------------------------------ effects
    def _touch(self, a: Attr) -> None:
        self.changed_at[a] = self.now

    def _set_sensor(self, sid: str, sub: str, body: Mapping[str, Any]) -> set[Attr]:
        res = self.dump["sensors"].get(sid)
        if res is None:
            return set()
        node = res.setdefault(sub, {})
        out: set[Attr] = set()
        for k, v in body.items():
            if node.get(k) != v:
                out.add(("sensors", sid, k))
            node[k] = v
        if sub == "config" and "on" in body and str(res.get("type", "")).startswith("CLIPGeneric"):
            # a disabled CLIP sensor reports its state value as null (measured on a test bridge, 2026-10-31)
            st = res.setdefault("state", {})
            key = "flag" if res.get("type") == "CLIPGenericFlag" else "status"
            if body["on"] is False:
                if sid not in self.held:  # a repeated disable keeps the value the first one saved
                    self.held[sid] = st.get(key)
                st[key] = None
            elif sid in self.held:
                st[key] = self.held.pop(sid)
        if sub == "state":
            if res.get("type") == "CLIPLightLevel" and "lightlevel" in body:
                cfg = res.get("config") or {}
                dark = int(body["lightlevel"]) < int(cfg.get("tholddark", 16000))
                day = int(body["lightlevel"]) >= int(cfg.get("tholddark", 16000)) + int(cfg.get("tholdoffset", 7000))
                for k, v in (("dark", dark), ("daylight", day)):
                    if node.get(k) != v:
                        out.add(("sensors", sid, k))
                    node[k] = v
            node["lastupdated"] = self._stamp()
            out.add(("sensors", sid, "lastupdated"))
        for a in out:
            self._touch(a)
        return out

    def _set_light(self, lid: str, body: Mapping[str, Any]) -> set[Attr]:
        light = self.dump["lights"].get(lid)
        if light is None:
            return set()
        st = light["state"]
        new = dict(st)
        if not st.get("on") and "on" not in body:
            # error 201 PER ATTRIBUTE on an off light: brightness/colour are dropped, the rest (alert) applies
            # (a body carrying `on` is accepted; measured 10-26)
            body = {k: v for k, v in body.items() if k not in _OFF_LIGHT_REFUSED}
        for k in ("on", "bri", "ct", "hue", "sat"):
            if k in body:
                new[k] = body[k]
        if "xy" in body:
            new["xy"] = list(body["xy"])
        if "bri_inc" in body:
            new["bri"] = max(1, min(254, int(st.get("bri", 1)) + int(body["bri_inc"])))
        if "ct_inc" in body:
            new["ct"] = max(153, min(500, int(st.get("ct", 366)) + int(body["ct_inc"])))
        if "xy" in body:
            new["colormode"] = "xy"
        elif "ct" in body or "ct_inc" in body:
            new["colormode"] = "ct"
        elif "hue" in body or "sat" in body:
            new["colormode"] = "hs"
        if "alert" in body:
            new["alert"] = body["alert"]
        transitions = dict(st.get("transitions") or {})
        for key in body.keys() & {"on", "bri", "bri_inc", "ct", "ct_inc", "xy", "hue", "sat"}:
            transitions[key.removesuffix("_inc")] = body.get("transitiontime", DEFAULT_TRANSITION)
        if transitions:
            new["transitions"] = transitions
        out = {("lights", lid, k) for k in new if new.get(k) != st.get(k)}
        light["state"] = new
        for a in out:
            self._touch(a)
        return out

    def _group_state(self, gid: str) -> set[Attr]:
        g = self.dump["groups"][gid]
        lights = [self.dump["lights"][x]["state"].get("on") for x in g.get("lights", []) if x in self.dump["lights"]]
        st = g.setdefault("state", {})
        out: set[Attr] = set()
        for k, v in (("any_on", any(lights)), ("all_on", bool(lights) and all(lights))):
            if st.get(k) != v:
                out.add(("groups", gid, k))
                self._touch(("groups", gid, k))
            st[k] = v
        return out

    def _regroup(self, touched: Iterable[str]) -> set[Attr]:
        ts = set(touched)
        out: set[Attr] = set()
        for gid, g in self.dump.get("groups", {}).items():
            if ts & set(g.get("lights", [])):
                out |= self._group_state(gid)
        return out

    def _apply(self, address: str, body: dict[str, Any]) -> set[Attr]:
        parts = address.strip("/").split("/")
        out: set[Attr] = set()
        if parts[0] == "sensors" and len(parts) == 3:
            return self._set_sensor(parts[1], parts[2], body)
        lids: list[str] = []
        if parts[0] == "groups" and parts[2:] == ["action"]:
            g = self.dump["groups"].get(parts[1])
            if g is None and parts[1] == "0":  # the bridge's virtual all-lights group, absent from /groups
                g = {"lights": sorted(self.dump.get("lights", {}))}
            if g is None:
                return out
            if "scene" in body:
                ls = self.lightstates.get(str(body["scene"]), {})
                for lid, st in ls.items():
                    out |= self._set_light(lid, st)
                    lids.append(lid)
            else:
                for lid in g.get("lights", []):
                    out |= self._set_light(lid, body)
                    lids.append(lid)
        elif parts[0] == "lights" and parts[2:] == ["state"]:
            out |= self._set_light(parts[1], body)
            lids.append(parts[1])
        return out | self._regroup(lids)

    # ------------------------------------------------------------------ external events
    def ext_set(self, sensor: str, state: Mapping[str, Any]) -> None:
        """A physical event (the CLIP stand-in), as the live tier's canary write produces it."""
        self._evaluate(self._set_sensor(sensor, "state", state))

    def ext_group(self, group: str, action: Mapping[str, Any]) -> None:
        """A group change from outside the rule set (another app, a wall switch)."""
        self._evaluate(self._apply(f"/groups/{group}/action", dict(action)))


def _rid_key(rid: str) -> tuple[int, str, int]:
    """Rules run in id order; a `$ref`/symbolic id (an uninstalled plan's rule) sorts after the numbers, in
    the plan's emit order: `$ref:r2` before `$ref:r10` (the writer creates them in that order)."""
    if rid.isdigit():
        return (int(rid), "", -1)
    m = re.match(r"^(.*?)(\d+)$", rid)
    return (1 << 30, m.group(1), int(m.group(2))) if m else (1 << 30, rid, -1)


@dataclass
class Sim(RuleEngine):
    """The standalone engine: a deep copy of `dump` (v1 shape) plus scene `lightstates`."""

    dump: dict[str, Any]
    lightstates: dict[str, dict[str, Any]] = field(default_factory=dict)
    t0: datetime = field(default_factory=lambda: datetime(2026, 10, 31, 12, 0, 0))
    now: float = 0.0
    changed_at: dict[Attr, float] = field(default_factory=dict)
    ddx_done: dict[tuple[str, int], float] = field(default_factory=dict)
    fired: list[tuple[float, str]] = field(default_factory=list)
    depth: int = 0
    held: dict[str, Any] = field(default_factory=dict)

    _cached: list[tuple[str, dict[str, Any]]] | None = None

    def __post_init__(self) -> None:
        self.dump.setdefault("config", {})
        if "localtime" in self.dump["config"]:
            self.t0 = datetime.fromisoformat(self.dump["config"]["localtime"])
        for cls in ("lights", "groups", "sensors", "rules"):
            self.dump.setdefault(cls, {})
        # group 0 is every light (Hue's virtual group, never listed in /groups): its any_on / all_on are
        # readable and its action reaches every light
        self.dump["groups"].setdefault("0", {"name": "all", "lights": sorted(self.dump["lights"])})
        # A snapshot carries no per-attribute change history, so no change time is read from `lastupdated`:
        # certification refuses unless every timed sensor is quiescent (`supported.quiescent`), and every attribute
        # then starts older than any timer with each one-shot spent. Timers restart only from inputs.
        if read_utc(self.dump["config"]) is not None:
            for sid, sensor in self.dump["sensors"].items():
                for key in [*(sensor.get("state") or {}), "on"]:
                    self.changed_at.setdefault(("sensors", sid, key), SPENT_ORIGIN)
            for rid, r in self._rules():
                for i, c in enumerate(r.get("conditions") or []):
                    a = _attr(str(c.get("address", ""))) if c.get("operator") in ("ddx", "stable") else None
                    if a is not None and a in self.changed_at:
                        self.ddx_done[(rid, i)] = self.changed_at[a]
        self._init_engine()

    def _rules(self) -> list[tuple[str, dict[str, Any]]]:
        """The rule set is fixed for a `Sim` run (nothing here adds, removes or re-enables a rule)."""
        if self._cached is None:
            self._cached = RuleEngine._rules(self)
        return self._cached
