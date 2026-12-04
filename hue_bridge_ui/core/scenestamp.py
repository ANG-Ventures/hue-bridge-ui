"""The stamp a cached scene light-state read is valid for (`hue_bridge_ui.bridge.scenestates` writes it, `hue_bridge_ui.web.model`
checks it before painting, so a listing that shows an edit makes the old row unread at once)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

__all__ = ["scene_stamp"]


def scene_stamp(body: Mapping[str, Any]) -> str:
    """What must stay equal for a stored read to still describe the scene."""
    lights = body.get("lights")
    ids = ",".join(str(x) for x in lights) if isinstance(lights, list) else ""
    return f"{body.get('lastupdated')}|{body.get('version')}|{ids}"
