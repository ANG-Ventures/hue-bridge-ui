"""The slot plan ratchet over the importer size table (`test_importer.EXPECTED`), and the reserve exception."""

from __future__ import annotations

from hue_bridge_ui.importer.ratchet import ratchet
from tests.importer.test_importer import EXPECTED

# "Free after (baseline)" (after step 1's zombie deletes)
FREE = {"192.0.2.193": 82, "192.0.2.122": 32, "192.0.2.93": 13, "192.0.2.201": 128}


def _sizes(ip: str) -> list[tuple[str, int, int]]:
    return [(n, v[0], v[1]) for (i, n), v in EXPECTED.items() if i == ip and isinstance(v, tuple)]


def test_back_ratchet_starts_without_the_exception() -> None:
    """Back has no importable cluster on the live baseline (every dimmer refuses `shared_memory`; decided
    2026-11-03), so its ratchet is empty and the reserve exception is never spent there. The Nightstand bundle on the closed
    fakebridge copy (18 -> 3, test_import_negatives) starts under the normal reserve: 3 <= 13 - 5."""
    assert _sizes("192.0.2.93") == []
    assert ratchet(FREE["192.0.2.93"], _sizes("192.0.2.93"), exception_reserve=2) == []
    steps = ratchet(FREE["192.0.2.93"], [("Jody’s Room Dimmer Nightstand", 18, 3)], exception_reserve=2)
    assert [(s.exception, s.compiled, s.free_after) for s in steps] == [(False, 3, 28)]


def test_baseline_ratchets_are_empty() -> None:
    # Hardened preview certifies 0/19; planning must not resurrect older, obsolete size claims.
    for ip, free in FREE.items():
        assert _sizes(ip) == []
        assert ratchet(free, _sizes(ip)) == []
    sizes = [("large", 20, 7), ("small", 12, 3), ("middle", 10, 5)]
    steps = ratchet(32, sizes)
    assert [s.compiled for s in steps] == [3, 5, 7]
    assert all(s.compiled <= s.free_before - 5 for s in steps)
    assert steps[-1].free_after == 32 + sum(o - c for _, o, c in sizes)


def test_exception_unlocks_only_the_first_step() -> None:
    sizes = [("a", 4, 3), ("b", 20, 3)]
    assert ratchet(5, sizes) == []  # 3 > 5 - 5
    steps = ratchet(5, sizes, exception_reserve=2)
    assert [(s.name, s.exception, s.reserve) for s in steps] == [("a", True, 2)]  # b: 3 > 6 - 5, no second use


def test_a_cluster_that_frees_more_lets_the_next_fit() -> None:
    steps = ratchet(8, [("big", 30, 6), ("small", 17, 3)])
    assert [(s.name, s.free_before, s.free_after) for s in steps] == [("small", 8, 22), ("big", 22, 46)]
