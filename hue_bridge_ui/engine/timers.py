"""One-shot `PT` timer schedules on the engine: the household's only schedule form.

All 94 schedules on the four bridges are one-shot timers, `PThh:mm:ss` (88) or `PThh:mm:ssAhh:mm:ss` (6), armed by a
rule action `PUT /schedules/<id> {"status": "enabled"}` and commanding `PUT /api/<user>/sensors/<CLIP>/state`.

Persistence contract (shared with the importer, `hue_bridge_ui.importer.stage`): a schedule is a store record in
class `schedules`, its v1 body kept verbatim (`time` and/or `localtime`, `status`, `autodelete`, `command`), the
command's username an opaque `src:<hash>` alias, `_import.bridge` naming the source bridge. A CLIP sensor the
importer carries keeps `_owner = "<alias>@<bridge>"`, so the command runs as that principal (`command_principal`).
The engine adds two private keys: `_timer = {"gen", "due"}` (armed: due as unix seconds) and `_gen` (the last
generation armed). Both are dropped from every API render (`_` keys).

Timing labels: the countdown from the arming write and the post-fire `disabled` follow Hue's documented timer
semantics and the measured F2 one-shot end state; the `A` window is drawn
two-sided, as measured on the W-form (`f5_jitter`), never measured on a `PT` timer. Model-only, not bridge parity.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from typing import Any

__all__ = ["TIMER", "command_path", "command_principal", "timer_of"]

TIMER = re.compile(r"^PT(\d{2}):(\d{2}):(\d{2})(?:A(\d{2}):(\d{2}):(\d{2}))?$")
_API = re.compile(r"^/api/([^/]+)(/.*)$")


def timer_of(body: Mapping[str, Any]) -> tuple[int, int] | None:
    """(seconds, random window seconds) of a one-shot `PT` timer schedule; None for any other form."""
    text = body.get("localtime", body.get("time"))
    m = TIMER.match(text) if isinstance(text, str) else None
    if m is None:
        return None
    g = [int(x or 0) for x in m.groups()]
    return g[0] * 3600 + g[1] * 60 + g[2], g[3] * 3600 + g[4] * 60 + g[5]


def command_path(body: Mapping[str, Any]) -> tuple[str, str, Any, str] | None:
    """(method, engine path, body, username) of the schedule's command; None when it is not `/api/<user>/...`."""
    cmd = body.get("command")
    if not isinstance(cmd, Mapping):
        return None
    m = _API.match(str(cmd.get("address", "")))
    if m is None:
        return None
    return str(cmd.get("method") or "PUT"), m.group(2), cmd.get("body"), m.group(1)


def command_principal(body: Mapping[str, Any], user: str, by_username: Callable[[str], str | None]) -> str:
    """The key_id the command writes as: an imported alias is bridge-scoped (`<alias>@<bridge>`), as the
    importer scopes a CLIP sensor's `_owner`; an engine username resolves to its key_id; any other username is
    used as it is (a bridge runs a schedule whose username left the whitelist, measured)."""
    imp = body.get("_import")
    bridge = imp.get("bridge") if isinstance(imp, Mapping) else None
    if bridge and user.startswith("src:"):
        return f"{user}@{bridge}"
    return by_username(user) or user
