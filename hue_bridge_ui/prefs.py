"""Hue Bridge UI preferences (not bridge state): pinned rooms/zones for the Home favourites strip.

A pin is a Hue Bridge UI preference, NOT a bridge write (DESIGN.md "Favourites strip"). It lives in
its own table of the app's SQLite file (`HUE_BRIDGE_UI_DB`, under the data dir), which `ResourceCache`
never deletes from: `rebuild()` replaces `resources` rows only.

Pins are set from a room or zone page (`POST /api/write/pin/<bridge>/<group>`, the same write guard as every
other POST; it writes this table only, never a bridge, so it works on a read-only bridge) or from the CLI, on the
same store:

    python -m hue_bridge_ui pin add|rm <bridge-id>/<group-id>
    python -m hue_bridge_ui pin ls
"""

from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path

__all__ = ["PinStore"]

_SCHEMA = """
CREATE TABLE IF NOT EXISTS pins (
  bridge_id TEXT NOT NULL, group_id TEXT NOT NULL, pinned_at REAL NOT NULL,
  PRIMARY KEY (bridge_id, group_id));
"""


class PinStore:
    def __init__(self, db_path: Path | str) -> None:
        self._lock = threading.Lock()
        self._db = sqlite3.connect(str(db_path), check_same_thread=False, isolation_level=None)
        self._db.execute("PRAGMA busy_timeout=2000")
        self._db.executescript(_SCHEMA)

    def pins(self) -> list[tuple[str, str]]:
        """(bridge_id, group_id), oldest pin first."""
        with self._lock:
            return [(b, g) for b, g in self._db.execute(
                "SELECT bridge_id, group_id FROM pins ORDER BY pinned_at, bridge_id, group_id")]

    def add(self, bridge_id: str, group_id: str) -> None:
        with self._lock:
            self._db.execute("INSERT OR IGNORE INTO pins VALUES (?,?,?)",
                             (bridge_id.upper(), str(group_id), time.time()))

    def remove(self, bridge_id: str, group_id: str) -> bool:
        with self._lock:
            cur = self._db.execute("DELETE FROM pins WHERE bridge_id=? AND group_id=?",
                                   (bridge_id.upper(), str(group_id)))
            return cur.rowcount > 0

    def set(self, bridge_id: str, group_id: str, pinned: bool) -> None:
        """Pin or unpin (the room page's one button). Pinning an already pinned group keeps its place."""
        if pinned:
            self.add(bridge_id, group_id)
        else:
            self.remove(bridge_id, group_id)

    def close(self) -> None:
        self._db.close()
