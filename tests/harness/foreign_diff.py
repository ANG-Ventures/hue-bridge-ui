#!/usr/bin/env python3
"""Bridge-wide diff. ADVISORY in the proxy gate: it is
reported, never pass/fail, except for fenced canaries, where each planted family MUST show.

`foreign_diff(before, after, ctx, recorded)` compares two snapshots `{(cls, id): Resource}`
under `VOLATILE_V1[(cls, foreign_diff)]` (+ fields the recording proxy saw a foreign key write
this run), split by `ownership()`. `ours` resources are judged by receipts/revert, not here.
"""

from __future__ import annotations

import sys
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from hue_bridge_ui.core.address import Address, Class, Resource, canonical  # noqa: E402
from hue_bridge_ui.core.ownership import Ownership, OwnershipContext, classify  # noqa: E402
from hue_bridge_ui.core.volatility import Role, volatile_fields  # noqa: E402
from hue_bridge_ui.writer.diff import changed_paths  # noqa: E402

__all__ = ["Finding", "foreign_diff"]

Snapshot = Mapping[tuple[Class, str], Resource]


@dataclass(frozen=True, slots=True)
class Finding:
    addr: str
    ownership: Ownership
    paths: tuple[str, ...]

    def __str__(self) -> str:
        return f"{self.ownership.value:16} {self.addr} {','.join(self.paths)}"


def foreign_diff(before: Snapshot, after: Snapshot, ctx: OwnershipContext,
                 recorded: Iterable[tuple[Address, str]] = (), *,
                 skip: frozenset[Ownership] = frozenset({Ownership.ours, Ownership.ours_pending})) -> list[Finding]:
    rec = tuple(recorded)
    out: list[Finding] = []
    for key in sorted(set(before) | set(after), key=lambda k: (k[0].value, len(k[1]), k[1])):
        b, a = before.get(key), after.get(key)
        res = a or b
        assert res is not None
        own = classify(res, ctx).ownership
        if own in skip:
            continue
        ign = volatile_fields(res, Role.foreign_diff, rec)
        paths = changed_paths(None if b is None else b.body, None if a is None else a.body, ign)
        if paths:
            out.append(Finding(canonical(Address(key[0], key[1])), own, tuple(paths)))
    return out
