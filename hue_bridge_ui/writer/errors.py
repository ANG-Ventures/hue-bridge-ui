"""Refusal and failure types of the write path. Every refusal carries a reason code.

`OWNERSHIP` is the code for anything forbids (foreign/claim/shared-structural
targets, embedded refs, reverse refs, bridges outside `writable_bridges`, an empty
allowlist, a cross-origin write). The others are not ownership questions.
"""

from __future__ import annotations

from enum import StrEnum

__all__ = ["Code", "WriteFailed", "WriteRefused", "WriteUnverified"]


class Code(StrEnum):
    OWNERSHIP = "OWNERSHIP"  # not ours to touch (incl. allowlist, cross-origin)
    CAPACITY = "CAPACITY"  # plan would leave a class under its reserve
    CONFIRM = "CONFIRM"  # delete / force without the typed confirmation
    SHAPE = "SHAPE"  # body/method/class not in the v0.1 allowlist
    DIVERGED = "DIVERGED"  # revert pre-flight: live state != post-image
    MISSING = "MISSING"  # target not on the bridge
    REFS = "REFS"  # refs() cannot parse the resource
    NOT_REVERTIBLE = "NOT_REVERTIBLE"  # receipt contains a delete
    EMBED_REFUSED = "EMBED_REFUSED"  # key-bearing text outside a schedule's located command
    DEPENDENCY = "DEPENDENCY"  # a delete whose resource another (ours) resource outside the plan still references
    HOST_OP_ACTIVE = "HOST_OP_ACTIVE"  # the light is driven by a live effect op
    SLOT_BUSY = "SLOT_BUSY"  # the bridge's entertainment slot is held by someone else


class WriteRefused(Exception):
    """Refused before anything was written. `bridge unchanged` is the contract."""

    def __init__(self, code: Code, reason: str, detail: str = "") -> None:
        super().__init__(f"{code}: {reason}" + (f" ({detail})" if detail else ""))
        self.code = code
        self.reason = reason
        self.detail = detail


class WriteFailed(Exception):
    """The bridge rejected an op mid-plan. Ops already applied are in the partial receipt."""

    def __init__(self, reason: str, receipt_id: str) -> None:
        super().__init__(f"{reason} (partial receipt {receipt_id})")
        self.reason = reason
        self.receipt_id = receipt_id


class WriteUnverified(WriteFailed):
    """The plan closed, but an op's outcome is not `ok` (a `lost_race`, an unverified readback) and
    the caller did not `allow` it (`execute()` is strict by default). The receipt is
    journaled; `receipt` is it, so the caller can see exactly which ops did not verify."""

    def __init__(self, reason: str, receipt_id: str, receipt: object) -> None:
        super().__init__(reason, receipt_id)
        self.receipt = receipt
