"""The slot plan's step 2: import-and-retire, one cluster at a time, smallest compiled first.

    plan = ratchet(free, sizes, reserve=5, exception_reserve=None)

`free`: the bridge's free rule slots now (after step 1's zombie deletes). `sizes`: per importable cluster
`(name, original rules, compiled rules)`, from the importer's size table. Each step installs `compiled` beside the
originals (so it needs `compiled <= free - reserve`) and, after Keep -> Retire, frees
`original - compiled`. A cluster that does not fit waits; the ratchet stops when nothing left fits.

`exception_reserve` (one bridge only): the FIRST step may use this lower reserve when it does not fit under
the normal one; never a later step (one plan id).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

__all__ = ["RatchetStep", "ratchet"]


@dataclass(frozen=True, slots=True)
class RatchetStep:
    name: str
    compiled: int
    original: int
    free_before: int
    free_after: int  # after Retire: free_before + original - compiled
    reserve: int  # the reserve this step's install was checked against
    exception: bool  # used


def ratchet(free: int, sizes: Sequence[tuple[str, int, int]], *, reserve: int = 5,
            exception_reserve: int | None = None) -> list[RatchetStep]:
    left = sorted(sizes, key=lambda s: (s[2], s[0]))
    out: list[RatchetStep] = []
    while left:
        hit = next(((s, reserve, False) for s in left if s[2] <= free - reserve), None)
        if hit is None and not out and exception_reserve is not None:
            hit = next(((s, exception_reserve, True) for s in left if s[2] <= free - exception_reserve), None)
        if hit is None:
            break
        (name, original, compiled), r, exc = hit
        after = free + original - compiled
        out.append(RatchetStep(name, compiled, original, free, after, r, exc))
        free = after
        left.remove(hit[0])
    return out
