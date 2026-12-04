from __future__ import annotations

import dataclasses

import pytest

from hue_bridge_ui.core import receipts
from hue_bridge_ui.core.receipts import ChainError, JournalRecord, RecordKind, next_record, verify_chain


def _chain(n: int) -> list[JournalRecord]:
    out: list[JournalRecord] = []
    prev = None
    for i in range(n):
        prev = next_record(prev, RecordKind.intent if i % 2 == 0 else RecordKind.outcome,
                           {"step": i, "addr": f"/rules/{i}"})
        out.append(prev)
    return out


def test_valid_chain() -> None:
    recs = _chain(5)
    assert verify_chain(recs) == recs[-1].hash


def test_tampered_middle_payload_detected() -> None:
    recs = _chain(5)
    recs[2] = dataclasses.replace(recs[2], payload={"step": 2, "addr": "/rules/999"})
    with pytest.raises(ChainError) as e:
        verify_chain(recs)
    assert e.value.seq == 2


def test_rehashed_middle_breaks_the_link() -> None:
    recs = _chain(5)
    forged = next_record(recs[1], RecordKind.intent, {"step": 2, "addr": "/rules/999"})
    recs[2] = forged
    with pytest.raises(ChainError) as e:
        verify_chain(recs)
    assert e.value.seq == 3  # record 3's prev_hash no longer matches


def test_dropped_record_detected() -> None:
    recs = _chain(5)
    del recs[2]
    with pytest.raises(ChainError):
        verify_chain(recs)


def test_roll_forward_from_backup_hash() -> None:
    recs = _chain(6)
    assert verify_chain(recs[3:], start_hash=recs[2].hash, start_seq=3) == recs[-1].hash
    with pytest.raises(ChainError):
        verify_chain(recs[3:], start_hash=recs[1].hash, start_seq=3)


def test_no_writer_and_no_promotion_path() -> None:
    names = set(dir(receipts))
    assert not {n for n in names if "promot" in n.lower() or "write" in n.lower() or "append" in n.lower()}
