"""Journal (append-only, fsync'd, hash-chained JSONL) and the `state.db` receipts projection.

The journal is primary; `state.db` is a projection rebuilt from it. Records use
`hue_bridge_ui.core.receipts.next_record` / `verify_chain` (the chain lives in core; this module
only does the I/O). Record kinds:

    intent     {receipt_id, op, method, path, body, pre_image}         before each write
    outcome    {receipt_id, op, outcome, post_image, created_id}      after readback
    write_log  {receipt: <full receipt>, source_snapshot}             once per finished plan
    annotation {receipt_id, updates}                                 metadata on a closed receipt
                                                                     (receipts row only; never `created`)

`state.db` holds `receipts(receipt_id, bridge_id, body)`, `created(bridge_id, cls, id,
receipt_id)` and `journal_head(seq, hash)`. Recovery = restore a `VACUUM INTO` backup,
then `roll_forward()` from its `journal_head`, verifying the chain; a broken chain refuses.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

from hue_bridge_ui.core.address import Class, Resource, canonical, parse
from hue_bridge_ui.core.adopt import adopt_fingerprint
from hue_bridge_ui.core.journal import Journal as _ChainJournal
from hue_bridge_ui.core.journal import JournalLocked, PersistRefused
from hue_bridge_ui.core.journal import dumps as _dumps
from hue_bridge_ui.core.journal import guard as _guard
from hue_bridge_ui.core.receipts import (
    GENESIS_HASH,
    AdoptLeg,
    ChainError,
    JournalRecord,
    OpKind,
    OpOutcome,
    Receipt,
    ReceiptOp,
    RecordKind,
    landed_create,
    verify_chain,
)

__all__ = ["Journal", "JournalLocked", "PersistRefused", "ReceiptStore", "adopt_from_json", "adopt_to_json",
           "pending_plans", "receipt_from_json", "receipt_to_json"]


class Journal(_ChainJournal):
    """The writer's journal: the core chain, with its boundary guard resolved through THIS module's `_guard`
    at call time, as before the move (the mutation check disables it here)."""

    def _check(self, line: str) -> None:
        _guard(line, self._forbid)


def receipt_to_json(r: Receipt) -> dict[str, Any]:
    return {
        "receipt_id": r.receipt_id, "bridge_id": r.bridge_id, "automation_id": r.automation_id,
        "created_at": r.created_at, "principal": r.principal,
        "ops": [{"addr": canonical(o.addr), "kind": o.kind.value,
                 "pre_image": None if o.pre_image is None else dict(o.pre_image),
                 "post_image": None if o.post_image is None else dict(o.post_image),
                 "outcome": o.outcome.value,
                 **({} if o.written is None else {"written": sorted(o.written)}),
                 **({} if o.tag is None else {"tag": o.tag}),
                 **({} if o.adopt is None else {"adopt": adopt_to_json(o.adopt)})} for o in r.ops],
        "source_snapshot": dict(r.source_snapshot),
    }


def adopt_to_json(a: AdoptLeg) -> dict[str, Any]:
    return {"foreign_owner": a.foreign_owner, "import_id": a.import_id, "written_status": a.written_status}


def adopt_from_json(d: Mapping[str, Any] | None) -> AdoptLeg | None:
    if d is None:
        return None
    return AdoptLeg(d.get("foreign_owner"), str(d["import_id"]), d.get("written_status"))


def receipt_from_json(d: Mapping[str, Any]) -> Receipt:
    ops = tuple(ReceiptOp(parse(o["addr"]), OpKind(o["kind"]), o["pre_image"], o["post_image"],
                          OpOutcome(o["outcome"]),
                          None if o.get("written") is None else frozenset(o["written"]), o.get("tag"),
                          adopt_from_json(o.get("adopt")))
                for o in d["ops"])
    return Receipt(d["receipt_id"], d["bridge_id"], d["automation_id"], d["created_at"], d["principal"], ops,
                   d.get("source_snapshot") or {})


def _status_write(op: ReceiptOp) -> bool:
    """A verified `status` write on a rule/schedule: projected into the live binding's expected
    status, never into `created`."""
    return op.kind is OpKind.modify and op.outcome is OpOutcome.ok and op.addr.subpath == () \
        and op.addr.cls in (Class.rules, Class.schedules) and op.written is not None and "status" in op.written \
        and isinstance((op.post_image or {}).get("status"), str)


def _projected(op: ReceiptOp) -> bool:
    """An op the `created` / `adopted` index reflects: a create that landed (`ok`, or `lost_race` on its
    readback: it exists with its tag), a verified delete, a verified adopt or release."""
    return landed_create(op) or (op.kind in (OpKind.delete, OpKind.adopt, OpKind.release)
                                 and op.outcome is OpOutcome.ok)


_SCHEMA = """
CREATE TABLE IF NOT EXISTS receipts (receipt_id TEXT PRIMARY KEY, bridge_id TEXT NOT NULL, body TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS created (bridge_id TEXT NOT NULL, cls TEXT NOT NULL, id TEXT NOT NULL,
  receipt_id TEXT NOT NULL, PRIMARY KEY (bridge_id, cls, id));
CREATE TABLE IF NOT EXISTS journal_head (k INTEGER PRIMARY KEY CHECK (k = 0), seq INTEGER NOT NULL,
  hash TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS adopted (bridge_id TEXT NOT NULL, cls TEXT NOT NULL, id TEXT NOT NULL,
  receipt_id TEXT NOT NULL, op INTEGER NOT NULL, PRIMARY KEY (bridge_id, cls, id));
CREATE TABLE IF NOT EXISTS adopted_status (bridge_id TEXT NOT NULL, cls TEXT NOT NULL, id TEXT NOT NULL,
  status TEXT NOT NULL, PRIMARY KEY (bridge_id, cls, id));
CREATE TABLE IF NOT EXISTS imports (import_id TEXT PRIMARY KEY, bridge_id TEXT NOT NULL, state TEXT NOT NULL,
  body TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS projection_migrations (name TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS receipt_seq (receipt_id TEXT PRIMARY KEY, seq INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS status_mark (bridge_id TEXT NOT NULL, cls TEXT NOT NULL, id TEXT NOT NULL,
  seq INTEGER NOT NULL, op INTEGER NOT NULL, PRIMARY KEY (bridge_id, cls, id));
"""


class ReceiptStore:
    """The receipts projection in `state.db`; implements `core.receipts.ReceiptIndex`."""

    def __init__(self, db_path: Path | str, *, forbid: frozenset[str] = frozenset()) -> None:
        self.db_path = Path(db_path)
        self._forbid = frozenset(forbid)
        self._lock = threading.RLock()
        self._db = sqlite3.connect(str(db_path), check_same_thread=False, isolation_level=None)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.executescript(_SCHEMA)

    def close(self) -> None:
        self._db.close()

    # ------------------------------------------------------------------ ReceiptIndex
    def lookup(self, bridge_id: str, cls: Class, id: str) -> Receipt | None:
        with self._lock:
            row = self._db.execute("SELECT r.body FROM created c JOIN receipts r USING (receipt_id) "
                                   "WHERE c.bridge_id=? AND c.cls=? AND c.id=?", (bridge_id, cls.value, id)).fetchone()
        return receipt_from_json(json.loads(row[0])) if row else None

    # ------------------------------------------------------------------ AdoptionIndex
    def adoption(self, bridge_id: str, cls: Class, id: str) -> ReceiptOp | None:
        """The live `adopt` op for `(cls, id)` (projected from an `ok` adopt, removed by an `ok` release or a delete
        of the adopted original). Its `written_status` is the status our last verified write left;
        its pre-image stays the original one, which Restore restores."""
        with self._lock:
            row = self._db.execute("SELECT r.body, a.op, s.status FROM adopted a JOIN receipts r USING (receipt_id) "
                                   "LEFT JOIN adopted_status s ON s.bridge_id=a.bridge_id AND s.cls=a.cls AND s.id=a.id "
                                   "WHERE a.bridge_id=? AND a.cls=? AND a.id=?", (bridge_id, cls.value, id)).fetchone()
        if row is None:
            return None
        op = receipt_from_json(json.loads(row[0])).ops[int(row[1])]
        if row[2] is not None and op.adopt is not None:
            op = replace(op, adopt=replace(op.adopt, written_status=str(row[2])))
        return op

    def adopted_rows(self) -> list[tuple[str, str, str, str]]:
        with self._lock:
            return list(self._db.execute("SELECT bridge_id, cls, id, receipt_id FROM adopted ORDER BY 1,2,3"))

    # ------------------------------------------------------------------ import records
    def import_record(self, import_id: str) -> tuple[str, str, dict[str, Any]] | None:
        """`(bridge_id, state, body)` of an import record, or None."""
        with self._lock:
            row = self._db.execute("SELECT bridge_id, state, body FROM imports WHERE import_id=?",
                                   (import_id,)).fetchone()
        return None if row is None else (str(row[0]), str(row[1]), json.loads(row[2]))

    def imports(self) -> list[tuple[str, str, str]]:
        with self._lock:
            return list(self._db.execute("SELECT import_id, bridge_id, state FROM imports ORDER BY import_id"))

    def get(self, receipt_id: str) -> Receipt | None:
        with self._lock:
            row = self._db.execute("SELECT body FROM receipts WHERE receipt_id=?", (receipt_id,)).fetchone()
        return receipt_from_json(json.loads(row[0])) if row else None

    def all_rows(self) -> list[tuple[str, str, str]]:
        """`(receipt_id, bridge_id, body)` sorted: the byte-for-byte comparison surface."""
        with self._lock:
            return list(self._db.execute("SELECT receipt_id, bridge_id, body FROM receipts ORDER BY receipt_id"))

    def created_rows(self) -> list[tuple[str, str, str, str]]:
        with self._lock:
            return list(self._db.execute("SELECT bridge_id, cls, id, receipt_id FROM created ORDER BY 1,2,3"))

    @property
    def head(self) -> tuple[int, str]:
        with self._lock:
            row = self._db.execute("SELECT seq, hash FROM journal_head WHERE k=0").fetchone()
        return (-1, GENESIS_HASH) if row is None else (int(row[0]), str(row[1]))

    # ------------------------------------------------------------------ projection
    def _apply(self, rec: JournalRecord) -> None:
        _guard(_dumps(rec.payload), self._forbid)  # inside the transaction: refused = rolled back
        if rec.kind is RecordKind.annotation:
            # a metadata-only update: the receipts row's source_snapshot changes, the
            # `created` projection is NEVER touched, so a deleted create is not brought back
            row = self._db.execute("SELECT body FROM receipts WHERE receipt_id=?",
                                   (str(rec.payload["receipt_id"]),)).fetchone()
            if row is None:
                raise KeyError(f"annotation for unknown receipt {rec.payload['receipt_id']}")
            body = json.loads(row[0])
            body["source_snapshot"] = {**(body.get("source_snapshot") or {}), **dict(rec.payload["updates"])}
            self._db.execute("UPDATE receipts SET body=? WHERE receipt_id=?", (_dumps(body), body["receipt_id"]))
        if rec.kind is RecordKind.import_record:
            p = rec.payload
            prev = self._db.execute("SELECT body FROM imports WHERE import_id=?", (str(p["import_id"]),)).fetchone()
            body = {**(json.loads(prev[0]) if prev else {}), **dict(p.get("record") or {})}
            self._db.execute("INSERT OR REPLACE INTO imports VALUES (?,?,?,?)",
                             (str(p["import_id"]), str(p["bridge_id"]), str(p["state"]), _dumps(body)))
        if rec.kind is RecordKind.write_log:
            body = rec.payload["receipt"]
            r = receipt_from_json(body)
            prev_row = self._db.execute("SELECT body FROM receipts WHERE receipt_id=?", (r.receipt_id,)).fetchone()
            # a re-journaled receipt (resolve_unknown) projects only the ops that BECAME projected. An op
            # already projected was projected when it landed: re-projecting a create brings back a deleted
            # row, re-projecting a delete removes the row of whoever the bridge has
            # since given that id to. Dedup keys on (receipt_id, op index), NEVER on
            # the address: a create that resolves onto an id an
            # earlier op of the same receipt held is a different op and is projected
            prev_ops = () if prev_row is None else receipt_from_json(json.loads(prev_row[0])).ops
            seen = {j for j, o in enumerate(prev_ops) if _projected(o)}
            # a receipt's place in write order is the seq of its FIRST journaling (its plan's writes were sent before
            # it; a re-journal resolves them, it writes nothing). A receipt journaled before this table existed
            # has no row: it ranks before every recorded one (-1), so resolving it never outranks a newer write
            first = self._db.execute("SELECT seq FROM receipt_seq WHERE receipt_id=?", (r.receipt_id,)).fetchone()
            if first is None:
                order = -1 if prev_row is not None else rec.seq
                self._db.execute("INSERT INTO receipt_seq VALUES (?,?)", (r.receipt_id, order))
            else:
                order = int(first[0])
            self._db.execute("INSERT OR REPLACE INTO receipts VALUES (?,?,?)",
                             (r.receipt_id, r.bridge_id, _dumps(body)))
            for j, op in enumerate(r.ops):
                key = (r.bridge_id, op.addr.cls.value, op.addr.id)
                if _status_write(op):
                    # a verified status write on an adopted original is the binding's expected status
                    # from now on (the adopt's pre-image is kept for Restore). Ordered and idempotent:
                    # it projects only when it is NEWER, in (receipt order,
                    # op index), than the last write (or adopt) projected on this binding. A write that became verified
                    # on re-journaling projects; an older receipt resolving late, or a replayed snapshot, never moves it
                    mark = self._db.execute("SELECT seq, op FROM status_mark WHERE bridge_id=? AND cls=? AND id=?",
                                            key).fetchone()
                    if self._db.execute("SELECT 1 FROM adopted WHERE bridge_id=? AND cls=? AND id=?", key).fetchone() \
                            and (mark is None or (order, j) > (int(mark[0]), int(mark[1]))):
                        self._db.execute("INSERT OR REPLACE INTO adopted_status VALUES (?,?,?,?)",
                                         (*key, str((op.post_image or {})["status"])))
                        self._db.execute("INSERT OR REPLACE INTO status_mark VALUES (?,?,?,?,?)", (*key, order, j))
                    continue
                if not _projected(op) or j in seen:
                    continue
                if op.kind is OpKind.adopt:
                    self._db.execute("INSERT OR REPLACE INTO adopted VALUES (?,?,?,?,?)", (*key, r.receipt_id, j))
                    self._db.execute("DELETE FROM adopted_status WHERE bridge_id=? AND cls=? AND id=?", key)
                    # a status write older than the adopt never moves the binding it opened
                    self._db.execute("INSERT OR REPLACE INTO status_mark VALUES (?,?,?,?,?)", (*key, order, j))
                    continue
                if op.kind is OpKind.release:
                    self._unbind(key)
                    continue
                if op.kind is OpKind.create:
                    self._db.execute("INSERT OR REPLACE INTO created VALUES (?,?,?,?)", (*key, r.receipt_id))
                elif op.kind is OpKind.delete:
                    self._db.execute("DELETE FROM created WHERE bridge_id=? AND cls=? AND id=?", key)
                    if op.addr.subpath == () and self._deletes_original(key, op):
                        # a receipt-proven delete of the adopted original ends its binding, so an id
                        # the bridge reuses for our next create classifies by that create's receipt (history: the WAL)
                        self._unbind(key)
        self._db.execute("INSERT OR REPLACE INTO journal_head VALUES (0,?,?)", (rec.seq, rec.hash))

    def _unbind(self, key: tuple[str, str, str]) -> None:
        self._db.execute("DELETE FROM adopted WHERE bridge_id=? AND cls=? AND id=?", key)
        self._db.execute("DELETE FROM adopted_status WHERE bridge_id=? AND cls=? AND id=?", key)
        self._db.execute("DELETE FROM status_mark WHERE bridge_id=? AND cls=? AND id=?", key)

    def _deletes_original(self, key: tuple[str, str, str], op: ReceiptOp) -> bool:
        """The deleted pre-image IS the adopted original (fingerprint, status excluded): a reused id is no proof."""
        row = self._db.execute("SELECT r.body, a.op FROM adopted a JOIN receipts r USING (receipt_id) "
                               "WHERE a.bridge_id=? AND a.cls=? AND a.id=?", key).fetchone()
        if row is None or op.pre_image is None:
            return False
        held = receipt_from_json(json.loads(row[0])).ops[int(row[1])]
        if held.post_image is None:
            return False
        cls = Class(key[1])
        return adopt_fingerprint(Resource(cls, key[2], op.pre_image)) == \
            adopt_fingerprint(Resource(cls, key[2], held.post_image))

    def _backfill_order(self, applied: list[JournalRecord]) -> None:
        """A store projected before `receipt_seq`/`status_mark` existed: rebuild both from the
        journal records it already applied, so `mark is None` never stands for "no ordering". A legacy store (a
        receipt or binding with no row, or an older version's sentinel seq -1) has EVERY row rebuilt, sentinel marks
        included: two ordering schemes never mix. Each receipt ranks by its FIRST journaling; each open
        binding's mark and status come from the newest verified status write after its adopt, or the adopt itself
        when none exists. The paired repair has its own migration marker: complete ordering
        rows from the mark-only version do not prove the status was repaired."""
        paired = self._db.execute(
            "SELECT 1 FROM projection_migrations WHERE name='adopted_status_pair_v1'").fetchone()
        if paired is not None and self._db.execute(
                "SELECT 1 FROM receipts r LEFT JOIN receipt_seq q USING (receipt_id) WHERE q.seq IS NULL UNION ALL "
                "SELECT 1 FROM adopted a LEFT JOIN status_mark m ON m.bridge_id=a.bridge_id AND m.cls=a.cls "
                "AND m.id=a.id WHERE m.seq IS NULL UNION ALL SELECT 1 FROM receipt_seq WHERE seq < 0 UNION ALL "
                "SELECT 1 FROM status_mark WHERE seq < 0 LIMIT 1").fetchone() is None:
            return
        verify_chain(applied)
        # Replay every snapshot through the incremental projection, including verified writes followed by
        # unknown replays. Last-snapshot reduction loses that history.
        for table in ("receipts", "created", "adopted", "adopted_status", "receipt_seq", "status_mark",
                      "imports", "journal_head"):
            self._db.execute(f"DELETE FROM {table}")
        for rec in applied:
            self._apply(rec)
        self._db.execute("INSERT OR IGNORE INTO projection_migrations VALUES ('adopted_status_pair_v1')")

    def apply(self, rec: JournalRecord) -> None:
        """Apply ONE record that must be the next after this store's head (seq + 1, chained to the
        head's hash). Anything else raises `ChainError` and applies nothing: a record whose apply
        failed earlier is never skipped by a later one moving the head past it.
        The caller catches up with `roll_forward(journal)`."""
        with self._lock:
            seq, h = self.head
            if rec.seq != seq + 1 or rec.prev_hash != h:
                raise ChainError(rec.seq, f"projection head is {seq}; record {rec.seq} is not the next one")
            self._db.execute("BEGIN")
            try:
                self._apply(rec)
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise

    def roll_forward(self, journal: Journal) -> int:
        """Apply every journal record after this store's head, verifying the chain first.

        Raises `ChainError` (and applies nothing) if the chain does not verify from the head.
        """
        seq, h = self.head
        recs = list(journal.records())
        if seq >= 0:
            # the DB head must BE a record of this journal: a db from another
            # journal, or a journal truncated/replaced under it, refuses instead of rolling on
            at = next((r for r in recs if r.seq == seq), None)
            if at is None or at.hash != h:
                raise ChainError(seq, "state.db head is not in this journal" if at is None
                                 else "state.db head hash does not match the journal")
        pending = [r for r in recs if r.seq > seq]
        verify_chain(pending, start_hash=h, start_seq=seq + 1)
        with self._lock:
            self._db.execute("BEGIN")
            try:
                self._backfill_order([r for r in recs if r.seq <= seq])
                for r in pending:
                    self._apply(r)
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
        return len(pending)

    def backup(self, dest: Path | str) -> Path:
        """`VACUUM INTO`: a consistent single-file copy, journal head included."""
        d = Path(dest)
        d.parent.mkdir(parents=True, exist_ok=True)
        if d.exists():
            raise FileExistsError(d)
        with self._lock:
            self._db.execute("VACUUM INTO ?", (str(d),))
        return d


def pending_plans(journal: Journal) -> dict[str, dict[str, Any]]:
    """Plans with an `intent` but no `write_log` (the process died mid-plan).

    `{receipt_id: {"intents": {op: payload}, "outcomes": {op: payload}, "meta": {...}}}`.
    """
    plans: dict[str, dict[str, Any]] = {}
    done: set[str] = set()
    for rec in journal.records():
        p = rec.payload
        if rec.kind is RecordKind.write_log:
            done.add(str(p["receipt"]["receipt_id"]))
            continue
        if rec.kind in (RecordKind.annotation, RecordKind.import_record):
            continue  # metadata on a CLOSED receipt / an import's lifecycle; never opens a plan
        rid = str(p.get("receipt_id"))
        slot = plans.setdefault(rid, {"intents": {}, "outcomes": {}, "meta": {}})
        if rec.kind is RecordKind.intent:
            slot["intents"][int(p["op"])] = p
            # an intent journaled again (a device PUT resent after a whole refusal) re-arms the op: the
            # `rejected` outcome before it described the earlier send only
            slot["outcomes"].pop(int(p["op"]), None)
            if "plan" in p:
                slot["meta"] = p["plan"]
        elif rec.kind is RecordKind.outcome:
            slot["outcomes"][int(p["op"])] = p
    return {k: v for k, v in plans.items() if k not in done}


__all__ += ["ChainError"]
