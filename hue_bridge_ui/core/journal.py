"""Journal chain I/O (append-only, fsync'd, hash-chained JSONL): one implementation for Hue Bridge UI's
write journal (`hue_bridge_ui.writer.journal`) and the engine's own (`hue_bridge_ui.engine.store`).

The chain itself (record hash, `verify_chain`) is `hue_bridge_ui.core.receipts`; this module does the I/O:
append + fsync + directory fsync, torn-record truncation, single-instance flock, and the persistence
boundary guard (a payload carrying an `/api/<username>` path or a forbidden key is refused, never
redacted).
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import threading
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

from hue_bridge_ui.core.receipts import GENESIS_HASH, ChainError, JournalRecord, RecordKind, next_record, verify_chain

__all__ = ["Journal", "JournalLocked", "PersistRefused", "dumps", "fsync_dir", "guard", "mkdirs_durable"]

# an authenticated v1 path: `/api/<username>/` with a username-shaped segment (tokenised paths carry
# `key:<label>`, which has a colon and never matches)
_API_USERNAME = re.compile(r"/api/[A-Za-z0-9-]{20,}")


class PersistRefused(ValueError):
    """A payload bound for the journal or state.db carries a bridge credential (an `/api/<username>`
    path or a known key). Nothing is written."""


def _guard(text: str, forbid: frozenset[str] = frozenset()) -> None:
    """The persistence boundary: refuse, never redact."""
    if _API_USERNAME.search(text):
        raise PersistRefused("payload carries an /api/<username> path")
    for k in forbid:
        if k and k in text:
            raise PersistRefused("payload carries a bridge key")


def _dumps(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _rec_to_json(r: JournalRecord) -> str:
    return _dumps({"seq": r.seq, "kind": r.kind.value, "payload": r.payload, "prev_hash": r.prev_hash,
                   "hash": r.hash})


def _rec_from_json(line: str) -> JournalRecord:
    d = json.loads(line)
    return JournalRecord(int(d["seq"]), RecordKind(d["kind"]), d["payload"], d["prev_hash"], d["hash"])


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        n = os.write(fd, view)
        if n <= 0:
            raise OSError(f"short write: {len(data) - len(view)}/{len(data)} bytes")
        view = view[n:]


def _fsync_dir(path: Path) -> None:
    """Persist `path`'s directory entries (a new file or subdirectory inside it). On POSIX
    an fsync of a new file does not make its NAME durable; the containing directory must be
    fsync'd too."""
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _mkdirs_durable(d: Path) -> None:
    """`mkdir -p d`, then fsync the parent of every directory it created (outermost first)."""
    missing: list[Path] = []
    p = d
    while not p.exists():
        missing.append(p)
        p = p.parent
    d.mkdir(parents=True, exist_ok=True)
    for made in reversed(missing):
        _fsync_dir(made.parent)


class JournalLocked(RuntimeError):
    """Another writer/reconciler already holds this journal (single-instance)."""


class Journal:
    """One append-only file. Every append is written, flushed and fsync'd before it returns.

    `lock=True` (the writer) takes an exclusive `flock` on `<journal>.lock` for the object's
    life: one writer + reconciler per journal. The kernel drops it if the process dies (kill -9).
    """

    def __init__(self, path: Path | str, *, lock: bool = False, forbid: frozenset[str] = frozenset()) -> None:
        self.path = Path(path)
        self._forbid = frozenset(forbid)  # raw keys that must never be written (the writer's own)
        _mkdirs_durable(self.path.parent)
        self._lock = threading.Lock()
        self._last: JournalRecord | None = None
        self._lockfd: int | None = None
        if lock:
            fd = os.open(self.path.with_name(self.path.name + ".lock"), os.O_RDWR | os.O_CREAT, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                os.close(fd)
                raise JournalLocked(str(self.path)) from None
            self._lockfd = fd
        recs = list(self.records())
        if recs:
            try:
                verify_chain(recs)  # refuse to open a tampered journal
            except ChainError:
                self.close()
                raise
            self._last = recs[-1]

    def close(self) -> None:
        if self._lockfd is not None:
            os.close(self._lockfd)  # releases the flock
            self._lockfd = None

    def records(self) -> Iterator[JournalRecord]:
        if not self.path.exists():
            return
        with self.path.open(encoding="utf-8") as f:
            for line in f:
                if line.strip():
                    yield _rec_from_json(line)

    @property
    def head(self) -> tuple[int, str]:
        return (-1, GENESIS_HASH) if self._last is None else (self._last.seq, self._last.hash)

    def _check(self, line: str) -> None:
        """The persistence guard for one record; a subclass may resolve it elsewhere (the writer's check)."""
        _guard(line, self._forbid)

    def append(self, kind: RecordKind, payload: Mapping[str, Any]) -> JournalRecord:
        with self._lock:
            rec = next_record(self._last, kind, json.loads(_dumps(payload)))
            line = _rec_to_json(rec)
            self._check(line)  # before any byte is written: a refused record never exists
            data = (line + "\n").encode("utf-8")
            fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            try:
                start = os.lseek(fd, 0, os.SEEK_END)
                try:
                    _write_all(fd, data)  # os.write may write fewer bytes
                    os.fsync(fd)
                    if start == 0:
                        _fsync_dir(self.path.parent)  # a new journal's name is durable before we return
                except BaseException:
                    os.ftruncate(fd, start)  # never leave a torn record; the chain head is unchanged
                    raise
            finally:
                os.close(fd)
            self._last = rec  # only once the whole record is durable
            return rec


# public names for the projections built on this module (the writer's receipts db)
dumps = _dumps
guard = _guard
fsync_dir = _fsync_dir
mkdirs_durable = _mkdirs_durable
