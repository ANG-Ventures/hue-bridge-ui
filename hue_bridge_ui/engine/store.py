"""The engine's store: `engine.db` + `engine-journal/`.

Every engine resource (rules, CLIP and physical sensors, scenes + lightstates, resourcelinks), the
id counters (one per class, never reused), the light/group id maps and the runtime state the
restart rule needs (`changed_at` of named attributes, `ddx_done`, suppressed rules) live in an
in-memory model mutated only through `Txn`. A `Txn` is journaled (one hash-chained, fsync'd record
via `hue_bridge_ui.core.journal`, the same chain code as Hue Bridge UI's write journal) and then projected
into `engine.db`. On open the projection rolls forward from the journal; a tampered journal or a
journal behind the recorded off-box head refuses to start.

`state_dir=None` is an in-memory store (no journal, no db): the differential test's engine.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from hue_bridge_ui.core.journal import Journal, dumps
from hue_bridge_ui.core.receipts import ChainError, RecordKind, verify_chain

__all__ = ["CLASSES", "OWNED", "Store", "StoreRefused", "Txn"]

CLASSES = ("lights", "groups", "sensors", "rules", "scenes", "schedules", "resourcelinks")
OWNED = ("rules", "scenes", "resourcelinks", "sensors")  # classes whose resources carry `_owner` (a key_id)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS res (cls TEXT NOT NULL, id TEXT NOT NULL, body TEXT NOT NULL, PRIMARY KEY (cls, id));
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS head (k INTEGER PRIMARY KEY CHECK (k = 0), seq INTEGER NOT NULL, hash TEXT NOT NULL);
"""


class StoreRefused(RuntimeError):
    """The store cannot be opened safely (tampered journal, journal behind its recorded head)."""


def _copy(v: Any) -> Any:
    return json.loads(json.dumps(v))


class Txn:
    """A batch of changes, applied to the model at once and journaled as ONE record on commit."""

    def __init__(self, store: Store) -> None:
        self._s = store
        self.ops: list[dict[str, Any]] = []

    def write(self, cls: str, rid: str, body: Mapping[str, Any]) -> None:
        live = body if isinstance(body, dict) else dict(body)
        self._s.res.setdefault(cls, {})[rid] = live  # the model keeps the caller's object (no copy)
        if self._s.durable:
            self.ops.append({"op": "put", "cls": cls, "id": rid, "body": _copy(live)})

    def remove(self, cls: str, rid: str) -> None:
        self._s.res.get(cls, {}).pop(rid, None)
        if self._s.durable:
            self.ops.append({"op": "del", "cls": cls, "id": rid})

    def meta(self, k: str, v: Any) -> None:
        if v is None:
            self._s.meta.pop(k, None)
        else:
            self._s.meta[k] = _copy(v) if self._s.durable else v
        if self._s.durable:
            self.ops.append({"op": "meta", "k": k, "v": _copy(v)})


class Store:
    def __init__(self, state_dir: Path | None, *, forbid: frozenset[str] = frozenset()) -> None:
        self.res: dict[str, dict[str, dict[str, Any]]] = {c: {} for c in (*CLASSES, "_lightstates")}
        self.meta: dict[str, Any] = {}
        self.state_dir = state_dir
        self._journal: Journal | None = None
        self._db: sqlite3.Connection | None = None
        self._txn: Txn | None = None
        self.on_abort: list[Callable[[], None]] = []
        if state_dir is None:
            return
        state_dir.mkdir(parents=True, exist_ok=True)
        try:
            self._journal = Journal(state_dir / "engine-journal" / "journal.jsonl", lock=True, forbid=forbid)
        except ChainError as e:
            raise StoreRefused(f"engine journal chain broken: {e}") from None
        try:
            self._db = sqlite3.connect(str(state_dir / "engine.db"), check_same_thread=False, isolation_level=None)
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.executescript(_SCHEMA)
            self._check_recorded_head()
            self._load()
            self._roll_forward()
        except BaseException:
            self.close()  # a refused open must not keep the journal flock (or engine.db) for the process's life
            raise

    @property
    def durable(self) -> bool:
        return self.state_dir is not None

    # ------------------------------------------------------------------ open
    def _check_recorded_head(self) -> None:
        """the nightly backup records the chain head next to its copy; a journal behind it refuses."""
        assert self.state_dir is not None and self._journal is not None
        rec = self.state_dir / "backup-head.json"
        if not rec.exists():
            return
        want = json.loads(rec.read_text(encoding="utf-8"))
        seq, h = self._journal.head
        if seq < int(want["seq"]):
            raise StoreRefused(f"engine journal head {seq} is behind the recorded off-box head {want['seq']}")
        if seq == int(want["seq"]) and h != want["hash"]:
            raise StoreRefused("engine journal head hash differs from the recorded off-box head")

    def _load(self) -> None:
        assert self._db is not None
        for cls, rid, body in self._db.execute("SELECT cls, id, body FROM res"):
            self.res.setdefault(cls, {})[rid] = json.loads(body)
        for k, v in self._db.execute("SELECT k, v FROM meta"):
            self.meta[k] = json.loads(v)

    def _db_head(self) -> tuple[int, str]:
        assert self._db is not None
        row = self._db.execute("SELECT seq, hash FROM head WHERE k=0").fetchone()
        return (-1, "0" * 64) if row is None else (int(row[0]), str(row[1]))

    def _roll_forward(self) -> None:
        assert self._journal is not None
        seq, h = self._db_head()
        all_recs = list(self._journal.records())
        if seq >= 0:
            # the database's head must be a record IN the journal (same seq, same hash): a db ahead of a truncated
            # journal, or one that diverged from it, can never be rebuilt from the journal again
            at = next((r for r in all_recs if r.seq == seq), None)
            if at is None or at.hash != h:
                raise StoreRefused(f"engine.db head {seq} is not in the journal (journal head {self._journal.head[0]})")
        recs = [r for r in all_recs if r.seq > seq]
        if not recs:
            return
        try:
            verify_chain(recs, start_hash=h, start_seq=seq + 1)
        except ChainError as e:
            raise StoreRefused(f"engine.db does not chain onto the journal: {e}") from None
        for r in recs:
            self._project(r.seq, r.hash, r.payload["ops"], into_model=True)

    def _project(self, seq: int, h: str, ops: list[dict[str, Any]], *, into_model: bool) -> None:
        assert self._db is not None
        self._db.execute("BEGIN")
        try:
            for o in ops:
                if o["op"] == "put":
                    self._db.execute("INSERT OR REPLACE INTO res VALUES (?,?,?)", (o["cls"], o["id"], dumps(o["body"])))
                    if into_model:
                        self.res.setdefault(o["cls"], {})[o["id"]] = _copy(o["body"])
                elif o["op"] == "del":
                    self._db.execute("DELETE FROM res WHERE cls=? AND id=?", (o["cls"], o["id"]))
                    if into_model:
                        self.res.get(o["cls"], {}).pop(o["id"], None)
                else:
                    if o["v"] is None:
                        self._db.execute("DELETE FROM meta WHERE k=?", (o["k"],))
                        if into_model:
                            self.meta.pop(o["k"], None)
                    else:
                        self._db.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (o["k"], dumps(o["v"])))
                        if into_model:
                            self.meta[o["k"]] = _copy(o["v"])
            self._db.execute("INSERT OR REPLACE INTO head VALUES (0,?,?)", (seq, h))
            self._db.execute("COMMIT")
        except BaseException:
            self._db.execute("ROLLBACK")
            raise

    # ------------------------------------------------------------------ writes
    @contextmanager
    def txn(self) -> Iterator[Txn]:
        """Nested calls join the outer transaction. The outermost one journals on exit."""
        if self._txn is not None:
            yield self._txn
            return
        t = Txn(self)
        self._txn = t
        snap = None if self.durable else (_copy(self.res), _copy(self.meta))  # in-memory: nothing to reload from
        try:
            yield t
        except BaseException:
            self._txn = None
            self._abort(snap)
            raise
        self._txn = None
        if t.ops and self._journal is not None:
            rec = self._journal.append(RecordKind.engine, {"ops": t.ops})
            self._project(rec.seq, rec.hash, t.ops, into_model=False)

    def _abort(self, snap: tuple[Any, Any] | None) -> None:
        """A transaction raised before it journaled: the model returns to the committed projection (engine.db,
        or the snapshot taken at the start for an in-memory store), so memory never holds what a restart would
        not. The engine drops its derived caches (`on_abort`)."""
        for c in list(self.res):
            self.res[c].clear()
        self.meta.clear()
        if self._db is not None:
            self._load()
        elif snap is not None:
            for c, v in snap[0].items():
                self.res.setdefault(c, {}).update(v)
            self.meta.update(snap[1])
        for cb in self.on_abort:
            cb()

    def next_id(self, cls: str) -> str:
        """The next id of `cls`: one monotonic counter per class, never reused."""
        n = int(self.meta.get(f"ctr:{cls}", 0)) + 1
        with self.txn() as t:
            t.meta(f"ctr:{cls}", n)
        return str(n)

    def reserve_id(self, cls: str, rid: str) -> None:
        """Keep the counter past an id assigned from a map (a light's or group's carried-over v1 id)."""
        if rid.isdigit() and int(rid) > int(self.meta.get(f"ctr:{cls}", 0)):
            with self.txn() as t:
                t.meta(f"ctr:{cls}", int(rid))

    # ------------------------------------------------------------------ durability
    @property
    def head(self) -> tuple[int, str]:
        return (-1, "0" * 64) if self._journal is None else self._journal.head

    def backup(self, dest: Path) -> Path:
        """`VACUUM INTO` copy + the chain head recorded next to it (and in the state dir)."""
        assert self._db is not None and self.state_dir is not None
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.exists():
            dest.unlink()
        self._db.execute("VACUUM INTO ?", (str(dest),))
        seq, h = self.head
        head = json.dumps({"seq": seq, "hash": h})
        dest.with_name(dest.name + ".head.json").write_text(head, encoding="utf-8")
        (self.state_dir / "backup-head.json").write_text(head, encoding="utf-8")
        return dest

    def close(self) -> None:
        if self._db is not None:
            self._db.close()
            self._db = None
        if self._journal is not None:
            self._journal.close()
            self._journal = None
