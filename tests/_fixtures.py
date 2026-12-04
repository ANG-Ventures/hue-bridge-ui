from __future__ import annotations

import json
from collections.abc import Mapping
from functools import cache
from pathlib import Path
from typing import Any

from tests.harness import rig_target as _rig_target

REPO = Path(__file__).resolve().parent.parent
FIXTURES = REPO / "tests" / "fixtures" / "house-a"
IPS = ("192.0.2.122", "192.0.2.193", "192.0.2.201", "192.0.2.93")
# The invented house's bridge ids (written by tools/reskin_fixtures.py; they sort in the same order as the bridges
# the dumps were captured from). Middle is the bridge the offline rigs write to.
FRONT, BACK, MIDDLE, BACKYARD = "EC5EEDFFFE1475F8", "EC5EEDFFFE1D90AC", "EC5EEDFFFEAF55DC", "EC5EEDFFFEB09B94"
# The bridge the rigs write to: the private live target in a `--mode=acceptance` session, the fixture's Middle in
# every offline one (tests/conftest.py forces it before this module is imported; tests/harness/rig_target.py).
DEV_BRIDGE = _rig_target.load().bridge
# the fixture house's deployment settings (Hue Bridge UI's own defaults are neutral: owner "owner", localhost only, no
# reserve exception). tests/conftest.py puts them in the process environment; `load(env)` callers merge them in.
HOUSE_ENV: Mapping[str, str] = {
    "HUE_BRIDGE_UI_OWNER": "ace",
    "HUE_BRIDGE_UI_PRINCIPALS": "ace,apollo",
    "HUE_BRIDGE_UI_ALLOWED_HOSTS": "ui.example,www.ui.example,hue",
    "HUE_BRIDGE_UI_RESERVE_EXCEPTION": f"{BACK}:rules:2",
}
# the fixture house's zone: engine tests write naive local times in it (Hue Bridge UI's own default is TZ, else UTC)
HOUSE_TZ = "America/Los_Angeles"


@cache
def load_v1(ip: str) -> Mapping[str, Any]:
    data: Mapping[str, Any] = json.loads((FIXTURES / ip / "v1_full.json").read_text(encoding="utf-8"))
    return data
