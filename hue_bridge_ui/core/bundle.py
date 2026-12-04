"""Resourcelink bundles. The only definition of the bundle shape.

Every install creates ONE resourcelink of ours as the last create of its plan, so another app lists the program as
one named unit. Its `links` are exactly the canonical addresses of every other resource the plan creates, its
`classid` is `HUE_BRIDGE_UI_BUNDLE_CLASSID` (10500, unused on all four bridges), `recycle` is false, and so are the
resources it links (deleting the bundle garbage-collects nothing).

Measured on a bridge: a link holds at most 64 entries (65 = error 11
"too many items in list", `rlink_cap`); deleting a linked rule drops its entry by the next read (`rlink_dangling`);
a link may name a resource another key created (`rlink_crosskey`), which is why a foreign bundle can name ours.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from hue_bridge_ui.core.address import Address, AddressError, Class, parse

__all__ = [
    "BUNDLE_DESCRIPTION_MAX", "BUNDLE_DESCRIPTION_PREFIX", "BUNDLE_LINK_CAP", "BUNDLE_TYPE", "HUE_BRIDGE_UI_BUNDLE_CLASSID",
    "bundle_body", "bundle_problems",
]

HUE_BRIDGE_UI_BUNDLE_CLASSID = 10500  #
BUNDLE_TYPE = "Link"
BUNDLE_LINK_CAP = 64  # per-link entry cap, measured (rlink_cap: 64 created, 65 refused)
BUNDLE_DESCRIPTION_MAX = 64  # v1 resourcelink `description`
BUNDLE_DESCRIPTION_PREFIX = "Hue Bridge UI automation "
_LINKED: frozenset[Class] = frozenset({Class.rules, Class.sensors, Class.schedules, Class.scenes})


def bundle_body(name: str, automation_id: str, links: list[str]) -> dict[str, Any]:
    """The resourcelink create body. `name` is the human part; the writer places the tag
    (truncating the human part, never the tag) like on every other created resource."""
    return {"name": name, "description": BUNDLE_DESCRIPTION_PREFIX + automation_id, "type": BUNDLE_TYPE,
            "classid": HUE_BRIDGE_UI_BUNDLE_CLASSID, "recycle": False, "links": list(links)}


def bundle_problems(body: Mapping[str, Any]) -> list[str]:
    """Why `body` is not a Hue Bridge UI bundle create body; `[]` = it is. Checked by the compiler and again by the
    writer on every resourcelink create (the shape is the only one Hue Bridge UI authors)."""
    out: list[str] = []
    if body.get("type") != BUNDLE_TYPE:
        out.append(f"type {body.get('type')!r} != {BUNDLE_TYPE!r}")
    if body.get("classid") != HUE_BRIDGE_UI_BUNDLE_CLASSID or isinstance(body.get("classid"), bool):
        out.append(f"classid {body.get('classid')!r} != {HUE_BRIDGE_UI_BUNDLE_CLASSID}")
    if body.get("recycle") is not False:
        out.append("recycle must be false")
    desc = body.get("description")
    if not isinstance(desc, str) or not desc.startswith(BUNDLE_DESCRIPTION_PREFIX) or len(desc) > BUNDLE_DESCRIPTION_MAX:
        out.append(f"description must be {BUNDLE_DESCRIPTION_PREFIX!r}<automation id>, <= {BUNDLE_DESCRIPTION_MAX}")
    links = body.get("links")
    if not isinstance(links, list) or not links:
        out.append("links must be a non-empty list")
        return out
    if len(links) > BUNDLE_LINK_CAP:
        out.append(f"{len(links)} links > cap {BUNDLE_LINK_CAP}")
    seen: set[str] = set()
    for i, x in enumerate(links):
        try:
            a: Address = parse(x) if isinstance(x, str) else parse("")
        except AddressError:
            out.append(f"links[{i}] {x!r} is not an address")
            continue
        if a.cls not in _LINKED or a.subpath:
            out.append(f"links[{i}] {x!r}: a bundle links rules, sensors, schedules and scenes only")
        if x in seen:
            out.append(f"links[{i}] {x!r} repeated")
        seen.add(x)
    return out
