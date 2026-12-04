"""Sequence test helpers: a compiled sequence has a stage status sensor and an ARMED flag (the run state)."""
from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from hue_bridge_ui.core.address import Class


def _sensor(receipt: Any, typ: str) -> str:
    ops = getattr(receipt, "ops", receipt)
    found = [o.addr.id for o in ops if o.addr.cls is Class.sensors and
             ((getattr(o, "post_image", None) or getattr(o, "body", None) or {}).get("type") == typ)]
    assert len(found) == 1, found
    return found[0]


def stage(receipt: Any) -> str:
    return _sensor(receipt, "CLIPGenericStatus")


def armed(receipt: Any) -> str:
    return _sensor(receipt, "CLIPGenericFlag")


def switch(fire: Callable[[str, Mapping[str, Any]], Any], receipt: Any, running: bool) -> None:
    """Stand-in for a switch program: start = armed true + stage 1 (the entry rule's dx); stop = armed false only,
    as a switch does (the stage status is left wherever the last stage put it)."""
    if running:
        fire(armed(receipt), {"flag": True})
        fire(stage(receipt), {"status": 1})
    else:
        fire(armed(receipt), {"flag": False})
