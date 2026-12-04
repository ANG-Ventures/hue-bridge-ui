"""The host-ops journal: `journal/host_ops.jsonl`, its own hash chain and enum.

Why a separate file: `hue_bridge_ui.core.receipts.RecordKind` is a closed enum and the main
journal's reader calls `RecordKind(d["kind"])`, so a v0.1 image raises on the first record kind it
does not know. Everything v0.2a adds is journaled HERE, a file no v0.1 code opens; the main
journal keeps only the four v0.1 kinds and v1 addresses, so the previous image still boots on
the same volume.

Record kinds (`HostKind`):

    config_intent   {receipt_id, op, kind, method, path, body, pre_image, tag, plan?}   before a v2 write
    config_receipt  {receipt: <receipt json>}         a closed v2 write plan (entertainment configuration)
    effect_intent   {op_id, residency, bridge_id, lights, spec, seed, principal,
                     pre_images, channel_map, receipt_id}, before activation
    effect_state    {op_id, state, reconnects?}                                         a state transition
    effect_restore  {op_id, light, write, readback, result}                             one restored light
    effect_closed   {op_id, close_reason, restore, frames_sent?, detail?}               the op's last record
    operator_ack    {op_id, light, bridge_id, by, why}     cell 6: an operator clears a failed restore from the stop-all
                    verdict. Written ONLY to `operator_acks.jsonl` (its own chain, `HostJournal`), never to
                    host_ops.jsonl: build 1's reader rejects a kind it does not know, and it must still boot.
    restore_obligation {event, op_id, light, bridge_id, pre_image, readback, principal}  a5d8: a failed light of a
                    CLOSED op (`opened` when the op closes, `restored` / `retry_failed` per in-server retry). Written
                    ONLY to `restore_obligations.jsonl`, for the same reason.

An op whose cleanup left only `failed` lights closes (the obligation is sticky, the op is not). Its
`effect_closed` keeps a build-1 `close_reason` (`failed`: build 1 rejects any other value) and carries
`restore_outcome: restore_failed`; this build projects that as close_reason `restore_failed`.

`HostOpsStore` is the `state.db` projection (tables `host_receipts`, `host_created`, `effect_ops`,
`host_ops_head`), rebuildable from the journal; it implements `core.receipts.ReceiptIndex` for
the v2 classes. Records are applied strictly in order; a malformed or out-of-state record raises
and applies nothing (an effect op never moves backwards, a closed op takes no further record).
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import sqlite3
import threading
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

from hue_bridge_ui.core.address import Class
from hue_bridge_ui.core.journal import mkdirs_durable
from hue_bridge_ui.core.receipts import GENESIS_HASH, ChainError, OpKind, OpOutcome, Receipt, ReceiptOp

__all__ = [
    "CLOSE_REASONS", "EFFECT_STATES", "HOST_OPS_FILE", "HostJournal", "HostKind", "HostOpsStore", "HostRecord",
    "HostPersistRefused", "LIVE_STATES", "RESTORE_FAILED", "RESTORE_RESULTS", "host_chain_hash", "verify_host_chain",
]

HOST_OPS_FILE = "host_ops.jsonl"


class HostKind(StrEnum):
    config_intent = "config_intent"
    config_receipt = "config_receipt"
    effect_intent = "effect_intent"
    effect_state = "effect_state"
    effect_restore = "effect_restore"
    effect_closed = "effect_closed"
    operator_ack = "operator_ack"
    restore_obligation = "restore_obligation"


# intent -> activating -> running <-> reconnecting -> stopping -> closed; -> preempted from running/reconnecting
EFFECT_STATES: frozenset[str] = frozenset({"intent", "activating", "running", "reconnecting", "stopping",
                                           "reconciling", "preempted", "closed"})
_NEXT: Mapping[str, frozenset[str]] = {
    "intent": frozenset({"activating", "stopping", "reconciling"}),
    "activating": frozenset({"running", "stopping", "reconciling"}),
    "running": frozenset({"reconnecting", "stopping", "preempted", "reconciling"}),
    "reconnecting": frozenset({"running", "stopping", "preempted", "reconciling"}),
    "stopping": frozenset({"reconciling"}),
    "reconciling": frozenset(),
    "preempted": frozenset(),
}
LIVE_STATES: frozenset[str] = frozenset({"activating", "running", "reconnecting"})  # interlock predicate
CLOSE_REASONS: frozenset[str] = frozenset({"stopped", "failed", "interrupted", "recovered", "preempted"})
RESTORE_RESULTS: frozenset[str] = frozenset({"ok", "failed", "skipped_stale", "preempted_not_restored"})
RESTORE_FAILED = "restore_failed"  # projected close_reason of an op closed with open restore obligations
_RESIDENCIES = frozenset({"host", "bridge"})
_API_USERNAME = re.compile(r"/api/[A-Za-z0-9-]{20,}")


def restore_result(previous: str | None, observed: str, *, cancelled_unsent: bool = False) -> str:
    """A failed restore is sticky until verified ok. Only a proven-unsent attempt can be cancelled;
    the sender must not mark cancellation when an earlier write remains unverified."""
    return "failed" if previous == "failed" and observed != "ok" and not cancelled_unsent else observed


def restore_terminal(result: str | None, *, acked: bool = False) -> bool:
    """Per-light verdict terminality, the ONE rule live cleanup retries and reconcile both follow. `ok` (verified
    restore) and `skipped_stale` (observed not ours, never written: a written light's failure is sticky, see
    `restore_result`) are done and never written again. `failed`, verified or not (`verified: false`), stays in the
    worklist until it reads back `ok` or an operator acks it (cell 6)."""
    return result in ("ok", "skipped_stale") or (result == "failed" and acked)


class HostPersistRefused(ValueError):
    """A host-ops payload carries a credential (an `/api/<username>` path, a bridge key or a clientkey)."""


@dataclass(frozen=True, slots=True)
class HostRecord:
    seq: int
    kind: HostKind
    payload: Mapping[str, Any]
    prev_hash: str
    hash: str


def _dumps(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def host_chain_hash(seq: int, kind: HostKind, payload: Mapping[str, Any], prev_hash: str) -> str:
    """sha256 over (seq, kind, payload, prev_hash): the main journal's construction, over this file's own enum."""
    blob = _dumps({"seq": seq, "kind": kind.value, "payload": payload, "prev_hash": prev_hash})
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def verify_host_chain(records: Iterable[HostRecord], *, start_hash: str = GENESIS_HASH, start_seq: int = 0) -> str:
    prev, expect = start_hash, start_seq
    for rec in records:
        if rec.seq != expect:
            raise ChainError(rec.seq, f"expected seq {expect}")
        if rec.prev_hash != prev:
            raise ChainError(rec.seq, "prev_hash does not match previous record")
        if host_chain_hash(rec.seq, rec.kind, rec.payload, rec.prev_hash) != rec.hash:
            raise ChainError(rec.seq, "record hash mismatch (tampered)")
        prev, expect = rec.hash, expect + 1
    return prev


def _guard(text: str, forbid: frozenset[str]) -> None:
    if _API_USERNAME.search(text):
        raise HostPersistRefused("payload carries an /api/<username> path")
    for k in forbid:
        if k and k in text:
            raise HostPersistRefused("payload carries a credential")


def _rec_from_json(line: str) -> HostRecord:
    d = json.loads(line)
    return HostRecord(int(d["seq"]), HostKind(d["kind"]), d["payload"], d["prev_hash"], d["hash"])


def _rec_to_json(r: HostRecord) -> str:
    return _dumps({"seq": r.seq, "kind": r.kind.value, "payload": r.payload, "prev_hash": r.prev_hash,
                   "hash": r.hash})


def _fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class HostJournal:
    """Append-only, fsync'd, hash-chained; single instance per file (`<file>.lock` flock)."""

    def __init__(self, path: Path | str, *, forbid: frozenset[str] = frozenset()) -> None:
        self.path = Path(path)
        self._forbid = frozenset(forbid)
        mkdirs_durable(self.path.parent)  # each new directory's parent fsynced (the core chain's rule)
        self._lock = threading.Lock()
        fd = os.open(self.path.with_name(self.path.name + ".lock"), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            raise
        self._lockfd: int | None = fd
        try:  # any unreadable record (torn JSON, unknown kind, broken chain) releases the flock
            recs = list(self.records())
            verify_host_chain(recs)
            self._terminate_tail()
        except BaseException:
            self.close()
            raise
        self._last: HostRecord | None = recs[-1] if recs else None

    def _terminate_tail(self) -> None:
        """A complete, verified last record that lost its newline (death between write and the separator) gets
        it back before any append, so the next record cannot be glued onto it."""
        if not self.path.exists() or self.path.stat().st_size == 0:
            return
        with self.path.open("rb") as f:
            f.seek(-1, os.SEEK_END)
            if f.read(1) == b"\n":
                return
        fd = os.open(self.path, os.O_WRONLY | os.O_APPEND)
        try:
            os.write(fd, b"\n")
            os.fsync(fd)
        finally:
            os.close(fd)

    def close(self) -> None:
        with self._lock:
            if self._lockfd is not None:
                os.close(self._lockfd)
                self._lockfd = None

    def records(self) -> Iterator[HostRecord]:
        with self._lock:  # a stable snapshot: never a record whose append is still writing or rolling back
            if not self.path.exists():
                return
            data = self.path.read_text(encoding="utf-8")
        for line in data.split("\n"):  # only `\n` delimits: splitlines() also splits on U+2028 etc.
            if line.strip():
                yield _rec_from_json(line)

    @property
    def head(self) -> tuple[int, str]:
        return (-1, GENESIS_HASH) if self._last is None else (self._last.seq, self._last.hash)

    def append(self, kind: HostKind, payload: Mapping[str, Any]) -> HostRecord:
        with self._lock:
            if self._lockfd is None:  # the flock is gone: another instance may own the file now
                raise ValueError(f"{self.path}: journal is closed")
            body = json.loads(_dumps(payload))
            seq = 0 if self._last is None else self._last.seq + 1
            prev = GENESIS_HASH if self._last is None else self._last.hash
            rec = HostRecord(seq, kind, body, prev, host_chain_hash(seq, kind, body, prev))
            line = _rec_to_json(rec)
            _guard(line, self._forbid)  # refused before any byte is written
            data = (line + "\n").encode("utf-8")
            fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            try:
                start = os.lseek(fd, 0, os.SEEK_END)
                try:
                    view = memoryview(data)
                    while view:
                        n = os.write(fd, view)
                        if n <= 0:
                            raise OSError("short write")
                        view = view[n:]
                    os.fsync(fd)
                    if start == 0:
                        _fsync_dir(self.path.parent)
                except BaseException:
                    os.ftruncate(fd, start)  # never a torn record
                    os.fsync(fd)  # and the rollback itself is durable before anyone is told the append failed
                    raise
            finally:
                os.close(fd)
            self._last = rec
            return rec


_SCHEMA = """
CREATE TABLE IF NOT EXISTS host_receipts (receipt_id TEXT PRIMARY KEY, bridge_id TEXT NOT NULL, body TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS host_created (bridge_id TEXT NOT NULL, cls TEXT NOT NULL, id TEXT NOT NULL,
  receipt_id TEXT NOT NULL, PRIMARY KEY (bridge_id, cls, id));
CREATE TABLE IF NOT EXISTS effect_ops (op_id TEXT PRIMARY KEY, bridge_id TEXT NOT NULL, residency TEXT NOT NULL,
  state TEXT NOT NULL, body TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS host_ops_head (k INTEGER PRIMARY KEY CHECK (k = 0), seq INTEGER NOT NULL,
  hash TEXT NOT NULL);
"""


def _str(p: Mapping[str, Any], k: str) -> str:
    v = p.get(k)
    if not isinstance(v, str) or not v:
        raise ValueError(f"{k}: a non-empty string")
    return v


class HostOpsStore:
    """The host-ops projection (tables inside `state.db`, beside the v0.1 receipts tables)."""

    def __init__(self, db_path: Path | str) -> None:
        from hue_bridge_ui.writer.journal import _projected, receipt_from_json  # codec + projection rule: writer owns receipts
        self._from_json, self._projected = receipt_from_json, _projected
        self._lock = threading.RLock()
        self._db = sqlite3.connect(str(db_path), check_same_thread=False, isolation_level=None)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.executescript(_SCHEMA)

    def close(self) -> None:
        self._db.close()

    @property
    def head(self) -> tuple[int, str]:
        with self._lock:
            row = self._db.execute("SELECT seq, hash FROM host_ops_head WHERE k=0").fetchone()
        return (-1, GENESIS_HASH) if row is None else (int(row[0]), str(row[1]))

    # -------------------------------------------------------------- ReceiptIndex (v2 classes)
    def lookup(self, bridge_id: str, cls: Class, id: str) -> Receipt | None:
        with self._lock:
            row = self._db.execute("SELECT r.body FROM host_created c JOIN host_receipts r USING (receipt_id) "
                                   "WHERE c.bridge_id=? AND c.cls=? AND c.id=?", (bridge_id, cls.value, id)).fetchone()
        return self._from_json(json.loads(row[0])) if row else None

    def receipt(self, receipt_id: str) -> Receipt | None:
        with self._lock:
            row = self._db.execute("SELECT body FROM host_receipts WHERE receipt_id=?", (receipt_id,)).fetchone()
        return self._from_json(json.loads(row[0])) if row else None

    def receipts(self, bridge_id: str) -> list[Receipt]:
        with self._lock:
            rows = list(self._db.execute("SELECT body FROM host_receipts WHERE bridge_id=? ORDER BY receipt_id",
                                         (bridge_id,)))
        return [self._from_json(json.loads(r[0])) for r in rows]

    def created_rows(self) -> list[tuple[str, str, str, str]]:
        with self._lock:
            return list(self._db.execute("SELECT bridge_id, cls, id, receipt_id FROM host_created ORDER BY 1,2,3"))

    # -------------------------------------------------------------- effect ops
    def op(self, op_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._db.execute("SELECT body FROM effect_ops WHERE op_id=?", (op_id,)).fetchone()
        return json.loads(row[0]) if row else None

    def open_ops(self, bridge_id: str | None = None) -> list[dict[str, Any]]:
        """Every op not `closed` (reconciler): incl. `preempted`, which still needs its close record."""
        with self._lock:
            rows = list(self._db.execute("SELECT body FROM effect_ops WHERE state != 'closed' "
                                         "AND (? IS NULL OR bridge_id = ?) ORDER BY op_id", (bridge_id, bridge_id)))
        return [json.loads(r[0]) for r in rows]

    def live_lights(self, bridge_id: str) -> frozenset[str]:
        """Lights driven by an op in a LIVE state (DirectControl and reverts refuse HOST_OP_ACTIVE)."""
        return frozenset(str(lid) for op in self.open_ops(bridge_id) if op["state"] in LIVE_STATES
                         for lid in op["lights"])

    # -------------------------------------------------------------- projection
    def _apply(self, rec: HostRecord) -> None:
        p = rec.payload
        if rec.kind is HostKind.config_intent:
            pass  # a plan's intent: pending until its config_receipt (crash recovery reads the journal)
        elif rec.kind is HostKind.config_receipt:
            body = p["receipt"]
            r = self._from_json(body)
            # a re-journaled receipt (`resolve_unknown`) projects only the ops that BECAME projectable, keyed on
            # (receipt_id, op index) as the v1 projection does: re-applying an earlier create would bring back a
            # row a later receipt's verified delete removed
            prev = self._db.execute("SELECT body FROM host_receipts WHERE receipt_id=?", (r.receipt_id,)).fetchone()
            seen = set() if prev is None else {j for j, o in enumerate(self._from_json(json.loads(prev[0])).ops)
                                              if self._projected(o)}
            self._db.execute("INSERT OR REPLACE INTO host_receipts VALUES (?,?,?)", (r.receipt_id, r.bridge_id,
                                                                                     _dumps(body)))
            for j, op in enumerate(r.ops):
                if not self._projected(op) or j in seen:
                    continue
                key = (r.bridge_id, op.addr.cls.value, op.addr.id)
                if op.kind is OpKind.create:
                    self._db.execute("INSERT OR REPLACE INTO host_created VALUES (?,?,?,?)", (*key, r.receipt_id))
                else:
                    self._db.execute("DELETE FROM host_created WHERE bridge_id=? AND cls=? AND id=?", key)
        elif rec.kind is HostKind.effect_intent:
            op_id = _str(p, "op_id")
            if self.op(op_id) is not None:
                raise ValueError(f"effect op {op_id} already exists")
            if p.get("residency") not in _RESIDENCIES:
                raise ValueError("residency: host|bridge")
            lights = p.get("lights")
            pre = p.get("pre_images")
            if not (isinstance(lights, list) and lights and all(isinstance(x, str) for x in lights)):
                raise ValueError("lights: a non-empty list of light ids")
            if not (isinstance(pre, dict) and set(pre) == set(lights)):
                raise ValueError("pre_images: exactly one per planned light")
            row = {**dict(p), "state": "intent", "reconnects": 0, "restore": {}, "close_reason": None}
            self._db.execute("INSERT INTO effect_ops VALUES (?,?,?,?,?)",
                             (op_id, _str(p, "bridge_id"), p["residency"], "intent", _dumps(row)))
        else:
            op_id = _str(p, "op_id")
            doc = self.op(op_id)
            if doc is None:
                raise ValueError(f"{rec.kind.value} for unknown effect op {op_id}")
            if doc["state"] == "closed":
                raise ValueError(f"effect op {op_id} is closed")
            if rec.kind is HostKind.effect_state:
                new = p.get("state")
                if new not in _NEXT.get(doc["state"], frozenset()):
                    raise ValueError(f"effect op {op_id}: {doc['state']} -> {new} is not a transition")
                doc["state"] = new
                if isinstance(p.get("reconnects"), int):
                    doc["reconnects"] = p["reconnects"]
                if isinstance(p.get("deferred_at"), (int, float)) and not isinstance(p["deferred_at"], bool):
                    doc["deferred_at"] = float(p["deferred_at"])  # a bridge sequence's switch-stop stamp
            elif rec.kind is HostKind.effect_restore:
                light, result = p.get("light"), p.get("result")
                if light not in doc["lights"] or result not in RESTORE_RESULTS:
                    raise ValueError(f"effect op {op_id}: restore of {light!r} as {result!r}")
                if doc["state"] not in ("stopping", "reconciling", "preempted"):
                    raise ValueError(f"effect op {op_id}: restore while {doc['state']}")
                doc["restore"][light] = restore_result(doc["restore"].get(light), result,
                                                        cancelled_unsent=p.get("cancelled_unsent") is True)
                unknown = [x for x in doc.get("unknown_owner", []) if x != light]  # the row's label (UI only)
                if p.get("outcome") == "unknown_owner" and doc["restore"][light] == "failed":
                    unknown.append(light)
                if unknown or "unknown_owner" in doc:
                    doc["unknown_owner"] = unknown
            else:  # effect_closed
                if p.get("close_reason") not in CLOSE_REASONS:
                    raise ValueError(f"close_reason {p.get('close_reason')!r}")
                doc["state"], doc["close_reason"] = "closed", p["close_reason"]
                if p.get("restore_outcome") == RESTORE_FAILED:  # build 1 reads close_reason only
                    doc["close_reason"] = RESTORE_FAILED
                if isinstance(p.get("restore"), dict):  # a light with no record of its own (one-record preemption)
                    for light, result in p["restore"].items():
                        if light in doc["lights"] and result in RESTORE_RESULTS:
                            doc["restore"][light] = restore_result(doc["restore"].get(light), result)
                if isinstance(p.get("holder"), str):
                    doc["holder"] = p["holder"]
                if isinstance(p.get("frames_sent"), int):
                    doc["frames_sent"] = p["frames_sent"]
            self._db.execute("UPDATE effect_ops SET state=?, body=? WHERE op_id=?", (doc["state"], _dumps(doc), op_id))
        self._db.execute("INSERT OR REPLACE INTO host_ops_head VALUES (0,?,?)", (rec.seq, rec.hash))

    def apply(self, rec: HostRecord) -> None:
        with self._lock:
            seq, h = self.head
            if rec.seq != seq + 1 or rec.prev_hash != h:
                raise ChainError(rec.seq, f"host projection head is {seq}; record {rec.seq} is not the next one")
            if host_chain_hash(rec.seq, rec.kind, rec.payload, rec.prev_hash) != rec.hash:
                raise ChainError(rec.seq, "record hash mismatch (payload is not the journaled one)")
            self._db.execute("BEGIN")
            try:
                self._apply(rec)
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise

    def roll_forward(self, journal: HostJournal) -> int:
        with self._lock:  # head read, batch selection and commit are one critical section
            seq, h = self.head
            recs = list(journal.records())
            if seq >= 0:
                at = next((r for r in recs if r.seq == seq), None)
                if at is None or at.hash != h:
                    raise ChainError(seq, "host projection head is not in this journal")
            pending = [r for r in recs if r.seq > seq]
            verify_host_chain(pending, start_hash=h, start_seq=seq + 1)
            self._db.execute("BEGIN")
            try:
                for r in pending:
                    self._apply(r)
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
        return len(pending)


def pending_config_plans(journal: HostJournal) -> dict[str, dict[int, Mapping[str, Any]]]:
    """v2 write plans with a `config_intent` and no `config_receipt` (the process died mid-plan). A later intent
    record for the same (receipt, op) supersedes the earlier one: a create's acknowledged `created_id`."""
    plans: dict[str, dict[int, Mapping[str, Any]]] = {}
    done: set[str] = set()
    for rec in journal.records():
        if rec.kind is HostKind.config_receipt:
            done.add(str(rec.payload["receipt"]["receipt_id"]))
        elif rec.kind is HostKind.config_intent:
            plans.setdefault(str(rec.payload["receipt_id"]), {})[int(rec.payload["op"])] = rec.payload
    return {k: v for k, v in plans.items() if k not in done}


__all__ += ["ReceiptOp", "pending_config_plans"]
