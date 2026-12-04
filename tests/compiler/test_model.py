"""The automation source model: JSON round-trip, validation, and the model import seam."""

from __future__ import annotations

import ast
from datetime import datetime
from typing import Any

import pytest

from hue_bridge_ui.model.automation import (
    Automation, Behavior, Button, Cycle, Gesture, ModelError, Raw, SetGroup, TimeWindow, Virtual, Wait, from_json,
    to_json,
)
from tests._fixtures import REPO
from tests.compiler.harness import load_goldens, resolve


@pytest.mark.parametrize("g", load_goldens(), ids=lambda g: g["_file"])
def test_every_golden_source_round_trips(g: dict) -> None:  # type: ignore[type-arg]
    ids = {k: str(900 + i) for i, k in enumerate(g.get("standins") or {})}
    ids |= {f"scene:{k}": f"Sc{k}" for k in g.get("scenes") or {}}
    src = resolve(g["source"], ids, datetime(2026, 10, 31, 12, 0, 0))
    a = from_json(src)
    assert to_json(from_json(to_json(a))) == to_json(a)


@pytest.mark.parametrize("bad", [
    lambda: Button("1", 0),
    lambda: Button("1", 1, "double"),  # type: ignore[arg-type]
    lambda: TimeWindow("24:00:00", "01:00:00"),
    lambda: TimeWindow("01:00:00", "02:00:00", ("funday",)),
    lambda: SetGroup("82"),
    lambda: SetGroup("82", bri=0),
    lambda: Behavior(Button("1", 1), (Wait(3),)),
    lambda: Behavior(Button("1", 1), (Wait(3), SetGroup("82", on=True))),
    lambda: Cycle(Button("1", 1), ((SetGroup("82", on=True),),)),
    lambda: Virtual("gate"),
    lambda: Automation("x", "x", ()),
    lambda: Automation("x", "x", (Behavior(Button("1", 1), (SetGroup("82", on=True),)),),
                       virtuals=(Virtual("a"), Virtual("a"))),
])
def test_malformed_sources_are_refused(bad: object) -> None:
    with pytest.raises(ModelError):
        bad()  # type: ignore[operator]


def test_unknown_keys_and_kinds_are_refused() -> None:
    ok: dict[str, Any] = {"version": 1, "id": "x", "name": "x", "programs": [
        {"kind": "behavior", "trigger": {"kind": "button", "sensor": "1", "button": 1},
         "actions": [{"kind": "set_group", "group": "82", "on": True}]}]}
    from_json(ok)
    with pytest.raises(ModelError):
        from_json({**ok, "programs": [{**ok["programs"][0], "trigger": {"kind": "schedule", "at": "06:30"}}]})
    with pytest.raises(ModelError):
        from_json({**ok, "programs": [{**ok["programs"][0],
                                       "actions": [{"kind": "set_group", "group": "82", "on": True, "effect": "x"}]}]})


def test_gesture_codes() -> None:
    assert [g.code for g in Gesture] == [0, 1, 2, 3]


def test_raw_is_kept_as_data_not_trusted() -> None:
    r = Raw("/schedules/1", {"status": "enabled"})
    assert r.body == {"status": "enabled"}  # representable; the compiler refuses it (SCHEDULE_OP)


_FORBIDDEN = ("hue_bridge_ui.bridge", "hue_bridge_ui.writer", "hue_bridge_ui.backend.hue_v1_rules", "hue_bridge_ui.control")


def _imports(path: str) -> list[str]:
    out = []
    for node in ast.walk(ast.parse((REPO / path).read_text(encoding="utf-8"))):
        if isinstance(node, ast.ImportFrom) and node.module:
            out.append(node.module)
        elif isinstance(node, ast.Import):
            out += [a.name for a in node.names]
    return out


def test_model_and_backend_seam_import_no_bridge_writer_code() -> None:
    # model/ (and the seam web/ will import) never reach bridge/, writer/, backend/hue_v1_rules
    for f in ("hue_bridge_ui/model/automation.py", "hue_bridge_ui/model/__init__.py", "hue_bridge_ui/backend/__init__.py"):
        bad = [m for m in _imports(f) if m.startswith(_FORBIDDEN)]
        assert bad == [], (f, bad)


def test_model_seam_planted_violation_is_caught(tmp_path: object) -> None:
    src = "from hue_bridge_ui.writer.writer import BridgeWriter\n"
    tree = ast.parse(src)
    mods = [n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)]
    assert any(m and m.startswith(_FORBIDDEN) for m in mods)
