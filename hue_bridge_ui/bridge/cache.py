"""Resource cache keyed `(bridge_id, cls, id)` (the bridge is the source of truth).

In memory for reads, mirrored to SQLite so a restart can serve the last view
while the bridges are re-read; `rebuild()` replaces a bridge's rows wholesale
from a fresh read (startup and every resync). No journal, no receipts (those are the writer's).

Bodies stored here are already tokenised by the client; the cache never sees
a raw key. SSE light events are folded into the v1 light rows (`state.on`,
`state.bri`) and stamped with the event's `creationtime` + local receive time
so the liveness harness can measure read-path latency.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

__all__ = ["SCENE_PALETTES", "SCENE_STATES", "BridgeMeta", "ResourceCache", "V1_CLASSES", "bri_from_pct"]

V1_CLASSES = ("lights", "groups", "scenes", "rules", "schedules", "sensors", "resourcelinks")
# One row per scene: `{"stamp": <scene_stamp>, "lightstates": {...} | None}` from `GET /scenes/<id>` (the v1
# list omits lightstates). Not a v1 class, so `rebuild` never deletes it; `hue_bridge_ui.bridge.scenestates` keeps it.
SCENE_STATES = "scenelights"
# One row per v1 scene id: `{"stamp": <scene_stamp>, "palette": [entry, ...] | None}`, the CLIP v2 scene `palette`
# (dynamic / gallery scenes) from one `GET /clip/v2/resource/scene`. Kept by `hue_bridge_ui.bridge.scenestates` like
# SCENE_STATES; `rebuild` never deletes it.
SCENE_PALETTES = "scenepalettes"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS resources (
  bridge_id TEXT NOT NULL, cls TEXT NOT NULL, id TEXT NOT NULL,
  body TEXT NOT NULL, updated_at REAL NOT NULL,
  PRIMARY KEY (bridge_id, cls, id));
CREATE TABLE IF NOT EXISTS bridges (
  bridge_id TEXT PRIMARY KEY, meta TEXT NOT NULL, updated_at REAL NOT NULL);
"""


def bri_from_pct(pct: float) -> int:
    """v2 `dimming.brightness` (0-100) -> v1 `bri` (1-254).

    The bridge maps `pct = (bri - 1) / 253 * 100` (exact on every v1/v2 pair in the
    10-19 baseline: 128 -> 50.2, 203 -> 79.84, 235 -> 92.49, 1 -> 0.0, 254 -> 100.0).
    """
    return max(1, min(254, round(pct * 253 / 100) + 1))


@dataclass
class BridgeMeta:
    bridge_id: str
    name: str = ""
    ip: str = ""
    apiversion: str = ""
    reachable: bool = False
    last_poll_at: float | None = None
    last_poll_ok_at: float | None = None
    poll_failures: int = 0
    rebuilt_at: float | None = None
    capabilities: Mapping[str, Any] | None = None
    last_error: str = ""
    # tokenised whitelist key -> app name ("iConnectHue#iPhone"): lets the UI class rule owners
    owner_names: dict[str, str] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)


class ResourceCache:
    def __init__(self, db_path: Path | str, clock: Callable[[], float] = time.time) -> None:
        self._lock = threading.RLock()
        self.clock = clock
        self._mem: dict[tuple[str, str, str], dict[str, Any]] = {}
        self._updated: dict[tuple[str, str, str], float] = {}
        self.meta: dict[str, BridgeMeta] = {}
        self._db = sqlite3.connect(str(db_path), check_same_thread=False, isolation_level=None)
        # WAL + synchronous=NORMAL: commits stop forcing an fsync each (stalls measured on a VM
        # file share were fsyncs at ~100/s). Safe for a cache that rebuild() refills from the bridges.
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=NORMAL")
        self._db.executescript(_SCHEMA)

    # ------------------------------------------------------------------ load / rebuild
    def load_persisted(self) -> int:
        """Warm the in-memory view from SQLite (served until `rebuild` replaces it)."""
        with self._lock:
            n = 0
            for bid, cls, rid, body, ts in self._db.execute(
                    "SELECT bridge_id, cls, id, body, updated_at FROM resources"):
                self._mem[(bid, cls, rid)] = json.loads(body)
                self._updated[(bid, cls, rid)] = ts
                n += 1
            for bid, meta, _ts in self._db.execute("SELECT bridge_id, meta, updated_at FROM bridges"):
                m = BridgeMeta(**{k: v for k, v in json.loads(meta).items() if k in BridgeMeta.__dataclass_fields__})
                m.reachable = False  # nothing is reachable until re-read
                self.meta[bid] = m
            return n

    def forget(self, bridge_id: str) -> None:
        """Serve nothing for this bridge (a bridge refused at start shows no cached reads). Memory only:
        the persisted rows stay until a successful `rebuild` replaces them."""
        with self._lock:
            for k in [k for k in self._mem if k[0] == bridge_id]:
                del self._mem[k]
                self._updated.pop(k, None)

    def rebuild(self, bridge_id: str, dump: Mapping[str, Any], *,
                classes: Iterable[str] = V1_CLASSES) -> None:
        """Replace every row of `classes` for `bridge_id` with `dump` (a tokenised v1 read)."""
        now = self.clock()
        classes = tuple(classes)
        with self._lock:
            for key in [k for k in self._mem if k[0] == bridge_id and k[1] in classes]:
                del self._mem[key]
                self._updated.pop(key, None)
            rows = []
            for cls in classes:
                for rid, body in (dump.get(cls) or {}).items():
                    self._mem[(bridge_id, cls, str(rid))] = body
                    self._updated[(bridge_id, cls, str(rid))] = now
                    rows.append((bridge_id, cls, str(rid), json.dumps(body), now))
            self._db.execute("BEGIN")
            try:
                self._db.executemany(
                    f"DELETE FROM resources WHERE bridge_id=? AND cls IN ({','.join('?' * len(classes))})",
                    [(bridge_id, *classes)])
                self._db.executemany("INSERT INTO resources VALUES (?,?,?,?,?)", rows)
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
            m = self.meta.setdefault(bridge_id, BridgeMeta(bridge_id))
            m.rebuilt_at = now
            cfg = dump.get("config")
            if isinstance(cfg, Mapping):
                m.name = str(cfg.get("name", m.name))
                m.apiversion = str(cfg.get("apiversion", m.apiversion))
                wl = cfg.get("whitelist")
                if isinstance(wl, Mapping):
                    m.owner_names = {str(k): str(v.get("name", "")) for k, v in wl.items() if isinstance(v, Mapping)}
            self.save_meta(bridge_id)

    def save_meta(self, bridge_id: str) -> None:
        with self._lock:
            m = self.meta[bridge_id]
            self._db.execute("INSERT OR REPLACE INTO bridges VALUES (?,?,?)",
                             (bridge_id, json.dumps(m.as_dict()), self.clock()))

    # ------------------------------------------------------------------ SSE fold
    def apply_event(self, bridge_id: str, event: Mapping[str, Any]) -> int:
        """Fold one CLIP v2 event into the v1 light rows. Returns resources updated."""
        if event.get("type") != "update":
            return 0
        created = event.get("creationtime")
        now = self.clock()
        n = 0
        with self._lock:
            for item in event.get("data") or []:
                if not isinstance(item, Mapping) or item.get("type") != "light":
                    continue
                id_v1 = str(item.get("id_v1") or "")
                if not id_v1.startswith("/lights/"):
                    continue
                key = (bridge_id, "lights", id_v1.rsplit("/", 1)[1])
                body = self._mem.get(key)
                if body is None:
                    continue
                state = dict(body.get("state") or {})
                on = item.get("on")
                if isinstance(on, Mapping) and isinstance(on.get("on"), bool):
                    state["on"] = on["on"]
                dim = item.get("dimming")
                if isinstance(dim, Mapping) and isinstance(dim.get("brightness"), (int, float)):
                    state["bri"] = bri_from_pct(float(dim["brightness"]))
                    state["brightness_pct"] = float(dim["brightness"])
                # colour (a tile re-lights from the event, so colour folds too). v2 sends
                # `color.xy` and `color_temperature {mirek, mirek_valid}`; a valid mirek means the
                # light is in ct mode (its xy is then derived), otherwise an xy update means xy mode.
                col = item.get("color")
                xy = col.get("xy") if isinstance(col, Mapping) else None
                has_xy = isinstance(xy, Mapping) and all(
                    isinstance(xy.get(k), (int, float)) and not isinstance(xy.get(k), bool) for k in ("x", "y"))
                if has_xy:
                    assert isinstance(xy, Mapping)
                    state["xy"] = [float(xy["x"]), float(xy["y"])]
                ctm = item.get("color_temperature")
                mirek = ctm.get("mirek") if isinstance(ctm, Mapping) else None
                if isinstance(ctm, Mapping) and ctm.get("mirek_valid") is True and \
                        isinstance(mirek, int) and not isinstance(mirek, bool):
                    state["ct"] = mirek
                    if "colormode" in state:
                        state["colormode"] = "ct"
                elif has_xy and "colormode" in state:
                    state["colormode"] = "xy"
                new = dict(body)
                new["state"] = state
                new["_hue_bridge_ui"] = {"via": "sse", "event_id": event.get("id"),
                                  "creationtime": created, "received_at": now}
                self._mem[key] = new
                self._updated[key] = now
                self._db.execute("UPDATE resources SET body=?, updated_at=? WHERE bridge_id=? AND cls=? AND id=?",
                                 (json.dumps(new), now, *key))
                n += 1
        return n

    # ------------------------------------------------------------------ single rows (scene light-states)
    def upsert(self, bridge_id: str, cls: str, rid: str, body: Mapping[str, Any]) -> None:
        """Upsert one row (memory + SQLite). Used for classes `rebuild` never replaces, such as
        `SCENE_STATES`, which are read one resource at a time."""
        now = self.clock()
        row = dict(body)
        with self._lock:
            self._mem[(bridge_id, cls, rid)] = row
            self._updated[(bridge_id, cls, rid)] = now
            self._db.execute("INSERT OR REPLACE INTO resources VALUES (?,?,?,?,?)",
                             (bridge_id, cls, rid, json.dumps(row), now))

    def discard(self, bridge_id: str, cls: str, rid: str) -> None:
        with self._lock:
            self._mem.pop((bridge_id, cls, rid), None)
            self._updated.pop((bridge_id, cls, rid), None)
            self._db.execute("DELETE FROM resources WHERE bridge_id=? AND cls=? AND id=?", (bridge_id, cls, rid))

    # ------------------------------------------------------------------ reads
    def get(self, bridge_id: str, cls: str, rid: str) -> dict[str, Any] | None:
        with self._lock:
            return self._mem.get((bridge_id, cls, rid))

    def items(self, bridge_id: str, cls: str) -> list[tuple[str, dict[str, Any]]]:
        with self._lock:
            rows = [(k[2], v) for k, v in self._mem.items() if k[0] == bridge_id and k[1] == cls]
        return sorted(rows, key=lambda kv: (len(kv[0]), kv[0]))

    def bridge_ids(self) -> list[str]:
        with self._lock:
            return sorted({k[0] for k in self._mem} | set(self.meta))

    def age_s(self, bridge_id: str) -> float | None:
        with self._lock:
            ts = [v for k, v in self._updated.items() if k[0] == bridge_id]
        return round(self.clock() - max(ts), 3) if ts else None

    def snapshot(self, bridge_id: str, classes: Iterable[str] = ("lights", "groups")) -> dict[str, Any]:
        return {cls: dict(self.items(bridge_id, cls)) for cls in classes}

    def close(self) -> None:
        self._db.close()
