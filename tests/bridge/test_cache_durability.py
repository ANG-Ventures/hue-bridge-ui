"""state.db pragmas (decided 2026-10-26): WAL + synchronous=NORMAL. The placement half (/data is a named volume,
never a host bind mount) checks the private compose.yaml: tests/private/test_deploy_private.py."""
from __future__ import annotations

from pathlib import Path

from hue_bridge_ui.bridge.cache import ResourceCache


def test_cache_opens_in_wal_with_normal_sync(tmp_path: Path) -> None:
    c = ResourceCache(tmp_path / "c.db")
    assert c._db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert c._db.execute("PRAGMA synchronous").fetchone()[0] == 1   # NORMAL


def test_cache_still_round_trips_after_reopen(tmp_path: Path) -> None:
    p = tmp_path / "c.db"
    c = ResourceCache(p)
    c.rebuild("bridge-a", {"lights": {"1": {"name": "x"}}}, classes=("lights",))
    del c
    c2 = ResourceCache(p)
    assert c2.load_persisted() >= 1
    assert c2.get("bridge-a", "lights", "1") == {"name": "x"}
