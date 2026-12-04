"""Engine test helpers. One interpreter: the repo venv."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from hue_bridge_ui.engine.clock import VirtualClock
from hue_bridge_ui.engine.core import Engine, EngineConfig, Principal
from tests.engine.fake_z2m import BENCH_PROFILE, LIGHT8, FakeBroker
from tests._fixtures import HOUSE_TZ

ENGINE_ID = "02A1B2C3D4E5F601"


@dataclass
class Rig:
    e: Engine
    zb: FakeBroker
    clock: VirtualClock
    web: Principal
    web_user: str
    canary: Principal
    canary_user: str
    state_dir: Path | None

    def settle(self, seconds: float = 0.0) -> None:
        """Deliver what is queued, then move virtual time (ticking every 0.1 s)."""
        self.e.pump()
        self.zb.flush_deferred()
        self.e.pump()
        if seconds:
            end = self.clock.now + seconds
            while self.clock.now < end - 1e-9:
                self.clock.now = min(end, self.clock.now + 0.1)
                self.zb.flush_deferred()
                self.e.pump()
                self.e.tick()

    def write(self, method: str, path: str, body: Any = None, who: Principal | None = None) -> Any:
        from hue_bridge_ui.engine.api import handle
        user = self.web_user if who is None or who == self.web else self.canary_user
        _, out, _ = handle(self.e, method, f"/api/{user}{path}", body)
        self.settle()
        return out


def make_rig(state_dir: Path | None, *, profile: str = BENCH_PROFILE, enabled: bool = True, late_grace_s: float = 30.0,
             zb: FakeBroker | None = None, connect: bool = True, clock: VirtualClock | None = None,
             daylight: Any = None) -> Rig:
    clock = clock or VirtualClock(tz=HOUSE_TZ)
    zb = zb or FakeBroker(profile=profile)
    zb.now = clock.monotonic
    cfg = EngineConfig(ENGINE_ID, enabled=enabled, late_grace_s=late_grace_s, light_ids={LIGHT8: "8"},
                       group_ids={"82": "82"}, daylight=daylight)
    e = Engine(cfg, state_dir=state_dir, clock=clock, transport=zb)
    web_kid, web_user = _key(e, "hue_bridge_ui#web")
    can_kid, can_user = _key(e, "hue_bridge_ui#canary")
    r = Rig(e, zb, clock, Principal(web_kid, "hue_bridge_ui#web"), web_user, Principal(can_kid, "hue_bridge_ui#canary"), can_user,
            state_dir)
    if connect:
        e.connect()
        r.settle(0.5)
        while e.gate() is not None and clock.now < 12:  # z2m-default: no retained light, baseline by /get
            r.settle(0.5)
    return r


def _key(e: Engine, devicetype: str) -> tuple[str, str]:
    for kid in e.keys.ids():
        if e.keys.devicetype(kid) == devicetype:
            return kid, e.keys._keys[kid]["username"]
    return e.keys.mint(devicetype)


@pytest.fixture
def rig(tmp_path: Path) -> Iterator[Rig]:
    r = make_rig(tmp_path / "engine")
    yield r
    r.e.store.close()


def pytest_terminal_summary(terminalreporter: Any) -> None:
    """The differential suite's acceptance line: its example count and divergences."""
    import sys
    mod = next((m for n, m in list(sys.modules.items()) if n.endswith("test_differential") and hasattr(m, "RUN")),
               None)
    if mod is None or not mod.RUN["examples"]:
        return
    terminalreporter.write_line(f"T3: {mod.RUN['examples']} examples ({mod.RUN['compiled']} compiled), "
                                f"{len(mod.DIVERGENCES)} divergences")
