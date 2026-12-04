"""Field-level comparison of two resource bodies under a set of ignored dotted fields.

Used by revert pre-flight (live vs post-image), post-image checks and the bridge-wide
diff. Field *sets* come from `hue_bridge_ui.core.volatility`; this module only walks bodies.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from hue_bridge_ui.core.volatility import ignored

__all__ = ["changed_paths", "flatten"]


def flatten(body: Any, prefix: str = "") -> dict[str, Any]:
    """`{"a": {"b": 1}, "c": [1]}` -> `{"a.b": 1, "c": [1]}` (lists are leaves)."""
    out: dict[str, Any] = {}
    if isinstance(body, Mapping):
        if not body and prefix:
            out[prefix] = {}
        for k, v in body.items():
            out.update(flatten(v, f"{prefix}.{k}" if prefix else str(k)))
    else:
        out[prefix] = body
    return out


def changed_paths(before: Mapping[str, Any] | None, after: Mapping[str, Any] | None,
                  ignore: Iterable[str] = ()) -> list[str]:
    """Dotted paths whose value differs (added, removed or changed), minus ignored ones.

    A resource that exists on one side only yields `["<resource>"]`.
    """
    if before is None and after is None:
        return []
    if before is None or after is None:
        return ["<resource>"]
    ign = tuple(ignore)
    a, b = flatten(before), flatten(after)
    out = []
    for p in sorted(set(a) | set(b)):
        if p.startswith("_hue_bridge_ui"):
            continue
        if a.get(p, _MISSING) != b.get(p, _MISSING) and not ignored(p, ign):
            out.append(p)
    return out


class _Missing:
    def __repr__(self) -> str:
        return "<missing>"


_MISSING = _Missing()
