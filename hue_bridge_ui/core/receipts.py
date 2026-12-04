"""Receipts, recovered claims and the hash-chained journal record.

This module holds types and the chain verifier only. There is deliberately
no journal writer and no promotion path from `RecoveredClaim` to `Receipt`:
receipts are written only by `BridgeWriter.execute` (not in this package).
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Protocol

from hue_bridge_ui.core.address import Address, Class, canonical

__all__ = [
    "GENESIS_HASH",
    "LANDED_CREATE",
    "AdoptLeg",
    "ChainError",
    "JournalRecord",
    "OpKind",
    "OpOutcome",
    "Receipt",
    "ReceiptIndex",
    "ReceiptOp",
    "RecordKind",
    "RecoveredClaim",
    "chain_hash",
    "landed_create",
    "is_sequence_receipt",
    "next_record",
    "verify_chain",
]


class OpKind(StrEnum):
    create = "create"
    modify = "modify"
    delete = "delete"
    # take responsibility for a foreign resource without owning it (an import's step 5),
    # optionally writing its `status`; `release` ends that responsibility (the revert of an adopt)
    adopt = "adopt"
    release = "release"


class OpOutcome(StrEnum):
    ok = "ok"
    lost_race = "lost_race"
    # crash recovery could not tell whether the op landed (live != intended on the written
    # fields): revert refuses it without a typed force
    unknown = "unknown"


# A create whose POST the bridge acknowledged with an id: verified (`ok`), or landed but its readback
# did not show the submitted body (`lost_race`). Either way the resource exists with
# the tag it was POSTed with, so it is this receipt's to identify (by live tag), clean up and revert.
LANDED_CREATE: frozenset[OpOutcome] = frozenset({OpOutcome.ok, OpOutcome.lost_race})


def landed_create(op: "ReceiptOp") -> bool:
    return op.kind is OpKind.create and op.outcome in LANDED_CREATE


@dataclass(frozen=True, slots=True)
class AdoptLeg:
    """What an `adopt` (or `release`) op records: the live owner token at adopt
    time (`None` for classes with no `owner` field), the import record it is bound to, and the `status` the
    adopt plan left on the resource (`None` = the adopt wrote no status)."""

    foreign_owner: str | None
    import_id: str
    written_status: str | None


@dataclass(frozen=True, slots=True)
class ReceiptOp:
    addr: Address
    kind: OpKind
    pre_image: Mapping[str, Any] | None
    post_image: Mapping[str, Any] | None
    outcome: OpOutcome
    # dotted fields (relative to the resource) this op wrote; None = the whole resource
    # (a create, a delete, or a receipt from before the mask existed). Revert pre-flight and
    # the inverse act on these fields only
    written: frozenset[str] | None = None
    # a create whose result is not yet known (`unknown`: response lost, or readback failed)
    # carries the tag it was POSTed with, so a later reconcile can find it on the bridge and
    # claim it (`ok`) or leave it unresolved
    tag: str | None = None
    # an `adopt` / `release` op only: the binding the `adopted` decision arm checks
    adopt: AdoptLeg | None = None


@dataclass(frozen=True, slots=True)
class Receipt:
    receipt_id: str
    bridge_id: str
    automation_id: str
    created_at: str
    principal: str
    ops: tuple[ReceiptOp, ...]
    source_snapshot: Mapping[str, Any] = field(default_factory=dict)

    def post_image_of(self, addr: Address) -> Mapping[str, Any] | None:
        """Post-image of the last `ok` op (or landed create) on the resource at
        `addr` (subpath ignored)."""
        want = canonical(addr.resource)
        found: Mapping[str, Any] | None = None
        for op in self.ops:
            if canonical(op.addr.resource) == want and (op.outcome is OpOutcome.ok or landed_create(op)):
                found = op.post_image
        return found


def is_sequence_receipt(receipt: Receipt) -> bool:
    """Sequence installs require their service's stop/restore lifecycle before removal."""
    return receipt.automation_id.startswith("auto:sequence:")


@dataclass(frozen=True, slots=True)
class RecoveredClaim:
    """A tagged resource with no receipt. Read-only forever in v0.1: no ops, no pre-images."""

    bridge_id: str
    addr: Address
    tag: str


class ReceiptIndex(Protocol):
    def lookup(self, bridge_id: str, cls: Class, id: str) -> Receipt | None:
        """The receipt whose ops created `(cls, id)` on `bridge_id`, if any."""
        ...


class RecordKind(StrEnum):
    intent = "intent"
    outcome = "outcome"
    write_log = "write_log"
    annotation = "annotation"  # {receipt_id, updates}: a source_snapshot field update; never ops
    engine = "engine"  # {ops}: one engine store transaction (hue_bridge_ui.engine.store); never in a writer journal
    import_record = "import_record"  # {import_id, bridge_id, state, record}: an import's lifecycle


GENESIS_HASH = "0" * 64


@dataclass(frozen=True, slots=True)
class JournalRecord:
    """One journal line. `hash` = sha256 over (seq, kind, payload, prev_hash)."""

    seq: int
    kind: RecordKind
    payload: Mapping[str, Any]
    prev_hash: str
    hash: str


class ChainError(ValueError):
    def __init__(self, seq: int, reason: str) -> None:
        super().__init__(f"journal chain broken at seq {seq}: {reason}")
        self.seq = seq
        self.reason = reason


def chain_hash(seq: int, kind: RecordKind, payload: Mapping[str, Any], prev_hash: str) -> str:
    doc = {"seq": seq, "kind": kind.value, "payload": payload, "prev_hash": prev_hash}
    blob = json.dumps(doc, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def next_record(prev: JournalRecord | None, kind: RecordKind, payload: Mapping[str, Any]) -> JournalRecord:
    """Pure constructor for the record that follows `prev` (no I/O)."""
    seq = 0 if prev is None else prev.seq + 1
    prev_hash = GENESIS_HASH if prev is None else prev.hash
    return JournalRecord(seq, kind, payload, prev_hash, chain_hash(seq, kind, payload, prev_hash))


def verify_chain(records: Iterable[JournalRecord], *, start_hash: str = GENESIS_HASH,
                 start_seq: int = 0) -> str:
    """Verify contiguity, linkage and every record hash. Returns the last hash.

    `start_hash`/`start_seq` let a roll-forward begin from a backup's last chain hash.
    Raises `ChainError` on the first bad record; recovery must refuse on it.
    """
    prev = start_hash
    expect_seq = start_seq
    seq_list: Sequence[JournalRecord] = list(records)
    for rec in seq_list:
        if rec.seq != expect_seq:
            raise ChainError(rec.seq, f"expected seq {expect_seq}")
        if rec.prev_hash != prev:
            raise ChainError(rec.seq, "prev_hash does not match previous record")
        if chain_hash(rec.seq, rec.kind, rec.payload, rec.prev_hash) != rec.hash:
            raise ChainError(rec.seq, "record hash mismatch (tampered)")
        prev = rec.hash
        expect_seq += 1
    return prev
