"""The test fake bridge with the v1 rule engine on top (offline goldens).

The engine itself lives in `hue_bridge_ui.sim.rules` (moved there so the
importer's behaviour diff and these goldens run ONE engine). `RuleBridge` = the writable fake
bridge (`tests.fakebridge.FakeBridge`) + that engine on whatever a write changes, plus the v0.2
clock schedules (test-fake only; the importer's `Sim` has no schedules):

  * v0.2 clock schedules (`localtime` F1..F5, measured on a bridge): an enabled
    schedule runs its command when the sim clock crosses its due time; F2 and the last F4 fire leave it
    `disabled`; R-forms count from `starttime` (= create time); a jitter `A` shifts each fire by a
    deterministic offset in [-A, +A] (the window is two-sided, measured -28..+19 s);
  * a CLIP sensor's `lastupdated` and a schedule's `created`/`starttime` are bridge UTC.

`ext_set(sensor, state)` is the stand-in for a physical button/sensor (the CLIP trigger the live
tier fires with the canary key). A rule chain deeper than 64 raises `RuleLoop`.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from hue_bridge_ui.core.address import localtime_form
from hue_bridge_ui.sim.rules import Attr, RuleEngine, RuleLoop
from tests.fakebridge import FakeBridge

__all__ = ["RuleBridge", "RuleLoop"]


@dataclass
class RuleBridge(FakeBridge, RuleEngine):
    t0: datetime = field(default_factory=lambda: datetime(2026, 10, 31, 12, 0, 0))
    now: float = 0.0
    changed_at: dict[Attr, float] = field(default_factory=dict)
    ddx_done: dict[tuple[str, int], float] = field(default_factory=dict)
    fired: list[tuple[float, str]] = field(default_factory=list)  # (t, rule id)
    depth: int = 0
    held: dict[str, Any] = field(default_factory=dict)  # a disabled sensor's value (served as null)
    sched_t0: dict[str, float] = field(default_factory=dict)  # schedule id -> sim create time (R-form start)
    sched_fires: dict[str, list[float]] = field(default_factory=dict)  # schedule id -> sim fire times

    def __post_init__(self) -> None:
        self._init_engine()
        self.dump["config"]["UTC"] = self.utc()

    # ------------------------------------------------------------------ clock
    UTC_MINUS_LOCAL_S = 28800  # measured on a bridge (UTC minus local time)

    def utc(self) -> str:
        """Bridge UTC at the sim clock: schedule `created`/`starttime` and sensor `lastupdated` (as on a bridge)."""
        return (self.t0 + timedelta(seconds=self.now + self.UTC_MINUS_LOCAL_S)).strftime("%Y-%m-%dT%H:%M:%S")

    def _stamp(self) -> str:
        return self.utc()

    def advance(self, seconds: float, step: float = 0.1) -> None:
        end = self.now + seconds
        while self.now < end - 1e-9:
            prev = self.now
            self.now = min(end, self.now + step)
            self.dump["config"]["localtime"] = self.localtime()
            self.dump["config"]["UTC"] = self.utc()
            self._schedules(prev)
            self._timers()

    # ------------------------------------------------------------------ schedules
    def _offset(self, sid: str, n: int, jitter: int) -> float:
        if not jitter:
            return 0.0
        h = int(hashlib.sha256(f"{sid}/{n}".encode()).hexdigest()[:8], 16)
        return float(h % (2 * jitter + 1) - jitter)

    def _due(self, sid: str, sch: Mapping[str, Any], prev: float) -> bool:
        f = localtime_form(sch.get("localtime"))
        if f is None:
            return False
        n = len(self.sched_fires.get(sid, []))
        if f.form in ("F3", "F4"):
            assert f.every_s is not None
            t0 = self.sched_t0.get(sid, 0.0)
            # the k-th repeat is due at starttime + k * interval (a stopped scheduler skips, never catches up)
            for k in range(max(1, int((prev - t0) // f.every_s)), int((self.now - t0) // f.every_s) + 2):
                if f.times is not None and k > f.times:
                    return False
                due = t0 + k * f.every_s + self._offset(sid, k, f.jitter_s)
                if prev < due <= self.now:
                    return True
            return False
        if f.form == "F2":
            assert f.time is not None
            due_dt = datetime.strptime(f.time, "%Y-%m-%dT%H:%M:%S")
            due = (due_dt - self.t0).total_seconds() + self._offset(sid, 0, f.jitter_s)
            return n == 0 and prev < due <= self.now
        assert f.time is not None and f.mask is not None
        cur = self.t0 + timedelta(seconds=self.now)
        for day in (cur - timedelta(days=1), cur, cur + timedelta(days=1)):
            hh, mm, ss = (int(x) for x in f.time.split(":"))
            base = day.replace(hour=hh, minute=mm, second=ss, microsecond=0)
            due = (base - self.t0).total_seconds() + self._offset(sid, int(base.timestamp()), f.jitter_s)
            if prev < due <= self.now and f.mask & (64 >> base.weekday()):
                return True
        return False

    def _schedules(self, prev: float) -> None:
        for sid, sch in sorted(self.dump.get("schedules", {}).items(), key=lambda kv: int(kv[0])):
            if sch.get("status") != "enabled" or sid not in self.sched_t0:
                continue
            if not self._due(sid, sch, prev):
                continue
            self.sched_fires.setdefault(sid, []).append(self.now)
            f = localtime_form(sch.get("localtime"))
            if f is not None and (f.form == "F2" or (f.form == "F4" and len(self.sched_fires[sid]) >= (f.times or 0))):
                sch["status"] = "disabled"  # measured: F2 post-fire, F4 post-final
            cmd = sch.get("command") or {}
            parts = str(cmd.get("address", "")).split("/", 3)
            if cmd.get("method") == "PUT" and len(parts) == 4 and parts[1] == "api":
                # the bridge runs the command even when its username is no longer whitelisted
                # (measured on a bridge)
                self._evaluate(self._apply("/" + parts[3], dict(cmd.get("body") or {})))

    # ------------------------------------------------------------------ write surface
    def v1_write(self, method: str, path: str, body: Any) -> tuple[int, Any]:
        """The fake's write surface, then the rule engine on whatever the write changed."""
        key, rest = self._key_of(path)
        before = json.dumps({k: self.dump.get(k) for k in ("lights", "sensors")}, sort_keys=True)
        parts = rest.split("/")
        if key is not None and method == "PUT" and isinstance(body, dict) and len(parts) == 3 and \
                parts[1] in self.dump.get(parts[0], {}) and (
                (parts[0] == "sensors" and parts[2] in ("state", "config")) or
                (parts[0] in ("groups", "lights") and parts[2] in ("action", "state"))):
            self.writes.append((method, "/" + rest, body, key))
            changed = self._apply("/" + rest, dict(body))
            ok = [{"success": {f"/{rest}/{k}": v}} for k, v in body.items()]
            self._evaluate(changed)
            return 200, ok
        code, out = super().v1_write(method, path, body)
        if parts == ["schedules"] and method == "POST" and isinstance(out, list) and out and "success" in out[0]:
            sid = str(out[0]["success"]["id"])
            self.sched_t0[sid] = self.now
            self.sched_fires.pop(sid, None)
            sch = self.dump["schedules"][sid]
            sch["created"] = self.utc()
            if "starttime" in sch:
                sch["starttime"] = self.utc()
        if before != json.dumps({k: self.dump.get(k) for k in ("lights", "sensors")}, sort_keys=True):
            self._evaluate(set())
        return code, out

    def add_sensor(self, body: Mapping[str, Any]) -> str:
        """Plant a stand-in sensor as another client would (no receipt; foreign to Hue Bridge UI)."""
        sid = self._new_id("sensors")
        rec = json.loads(json.dumps(dict(body)))
        rec.setdefault("config", {"on": True, "reachable": True})
        st = rec.setdefault("state", {})
        st["lastupdated"] = "none"
        if rec.get("type") == "CLIPLightLevel":
            rec["config"].update({"tholddark": 16000, "tholdoffset": 7000})
            st.update({"lightlevel": 0, "dark": True, "daylight": False})
        self.dump["sensors"][sid] = rec
        return sid
