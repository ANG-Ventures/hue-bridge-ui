"""Journal + receipts projection: roll-forward reproduces receipts
byte-for-byte, a tampered record is refused, and the `VACUUM INTO` restore drill."""

from __future__ import annotations

import json
import shutil
import sqlite3
from pathlib import Path

import pytest

from hue_bridge_ui.control import DirectControl
from hue_bridge_ui.core.address import Class
from hue_bridge_ui.core.receipts import ChainError
from tests._fixtures import DEV_BRIDGE
from hue_bridge_ui.writer.journal import Journal, ReceiptStore
from tests.writer.conftest import WRig

B = DEV_BRIDGE


def _work(rig: WRig) -> list[str]:
    dc = DirectControl({B: rig.w}, principal="ace")
    a = dc.create_scene(B, "j1", ["8"], {"8": {"on": True, "bri": 40, "xy": [0.4, 0.4]}})
    sid = a.ops[0].addr.id
    b = dc.recall_scene(B, "82", sid)
    c = dc.set_light(B, "8", on=True, bri=99)
    d = dc.edit_scene(B, sid, name="j1b")
    dc.revert(B, d.receipt_id)
    return [a.receipt_id, b.receipt_id, c.receipt_id, d.receipt_id]


def test_projection_from_journal_alone_is_byte_identical(wrig: WRig, tmp_path: Path) -> None:
    _work(wrig)
    live_rows, live_created = wrig.w.store.all_rows(), wrig.w.store.created_rows()
    assert len(live_rows) == 5
    fresh = ReceiptStore(tmp_path / "rebuilt.db")
    n = fresh.roll_forward(Journal(wrig.tmp / "journal" / "j.jsonl"))
    assert n == len(list(Journal(wrig.tmp / "journal" / "j.jsonl").records()))
    assert fresh.all_rows() == live_rows  # body column is the canonical JSON text: byte-for-byte
    assert fresh.created_rows() == live_created
    assert fresh.head == wrig.w.store.head


def test_restore_drill_vacuum_into_then_roll_forward(wrig: WRig, tmp_path: Path) -> None:
    """Backup mid-history, keep writing, lose state.db, restore into a scratch dir, roll forward."""
    dc = DirectControl({B: wrig.w}, principal="ace")
    dc.set_light(B, "8", on=True, bri=11)
    backup = wrig.w.store.backup(tmp_path / "backups" / "state-nightly.db")
    seq_at_backup = wrig.w.store.head[0]
    _work(wrig)
    final_rows = wrig.w.store.all_rows()
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    shutil.copy2(backup, scratch / "state.db")
    restored = ReceiptStore(scratch / "state.db")
    assert restored.head[0] == seq_at_backup and len(restored.all_rows()) == 1
    applied = restored.roll_forward(Journal(wrig.tmp / "journal" / "j.jsonl"))
    assert applied > 0
    assert restored.all_rows() == final_rows
    assert restored.head == wrig.w.store.head
    # and a writer opened on the restored db (the live writer is gone: state.db was "lost")
    # rolls forward 0 more and works
    restored.close()
    wrig.w.close()
    w2 = wrig.writer(db=scratch / "state.db")
    wrig.w = w2  # the fixture closes it
    assert w2.rolled_forward == 0
    _, cls, rid, _ = w2.store.created_rows()[0]
    assert w2.store.lookup(B, Class(cls), rid) is not None


def _tamper(path: Path, line_no: int, mutate: dict[str, object]) -> None:
    lines = path.read_text(encoding="utf-8").splitlines()
    rec = json.loads(lines[line_no])
    rec["payload"].update(mutate)
    lines[line_no] = json.dumps(rec, sort_keys=True, separators=(",", ":"))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_tampered_journal_record_refused_by_recovery(wrig: WRig, tmp_path: Path) -> None:
    _work(wrig)
    j = wrig.tmp / "journal" / "j.jsonl"
    copy = tmp_path / "j.jsonl"
    shutil.copy2(j, copy)
    lines = copy.read_text().splitlines()
    idx = next(i for i, ln in enumerate(lines) if json.loads(ln)["kind"] == "write_log")
    _tamper(copy, idx, {"receipt": {**json.loads(lines[idx])["payload"]["receipt"], "principal": "mallory"}})
    with pytest.raises(ChainError) as e:
        Journal(copy)  # opening a tampered journal refuses
    assert e.value.seq == idx
    # roll-forward into a fresh store refuses and applies NOTHING
    fresh = ReceiptStore(tmp_path / "fresh.db")

    class _Raw(Journal):
        def __init__(self, p: Path) -> None:  # bypass the open-time check to reach roll_forward's own
            self.path = p

    with pytest.raises(ChainError):
        fresh.roll_forward(_Raw(copy))
    assert fresh.all_rows() == [] and fresh.head[0] == -1


def test_writer_refuses_to_open_on_tampered_journal(wrig: WRig) -> None:
    _work(wrig)
    wrig.w.close()
    _tamper(wrig.tmp / "journal" / "j.jsonl", 0, {"path": "/lights/1/state"})
    with pytest.raises(ChainError):
        wrig.writer()
    wrig.w = _Closed()  # type: ignore[assignment]  # already closed above; fixture teardown is a no-op


class _Closed:
    def close(self) -> None:
        return None


def test_journal_lines_are_fsynced_appends(wrig: WRig) -> None:
    _work(wrig)
    j = wrig.tmp / "journal" / "j.jsonl"
    kinds = [json.loads(ln)["kind"] for ln in j.read_text().splitlines()]
    assert kinds.count("write_log") == 5
    # every op is intent then outcome, and each plan ends in its write_log
    assert kinds[:3] == ["intent", "outcome", "write_log"]
    assert oct(j.stat().st_mode & 0o777) == "0o600"


def test_receipts_db_has_no_raw_key_after_backup(wrig: WRig, tmp_path: Path) -> None:
    _work(wrig)
    bk = wrig.w.store.backup(tmp_path / "b.db")
    blob = bk.read_bytes()
    assert wrig.ours.encode() not in blob and b"key:web" in blob
    con = sqlite3.connect(bk)
    assert con.execute("SELECT count(*) FROM receipts").fetchone()[0] == 5


# ---- partial writes, unchecked head ---------------

def test_short_os_write_is_completed_not_torn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Os.write may write fewer bytes than asked. The record must still land whole."""
    import os

    from hue_bridge_ui.core.receipts import RecordKind
    real = os.write
    monkeypatch.setattr(os, "write", lambda fd, b: real(fd, bytes(b[:7])))  # 7 bytes per call
    j = Journal(tmp_path / "j.jsonl")
    j.append(RecordKind.intent, {"receipt_id": "rc_x", "op": 0, "body": {"bri": 1}})
    j.append(RecordKind.intent, {"receipt_id": "rc_x", "op": 1, "body": {"bri": 2}})
    monkeypatch.undo()
    assert [r.seq for r in Journal(tmp_path / "j.jsonl").records()] == [0, 1]


def test_failed_os_write_leaves_no_torn_record_and_head_unchanged(tmp_path: Path,
                                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    import os

    from hue_bridge_ui.core.receipts import RecordKind
    j = Journal(tmp_path / "j.jsonl")
    j.append(RecordKind.intent, {"receipt_id": "rc_x", "op": 0})
    head, size = j.head, (tmp_path / "j.jsonl").stat().st_size
    real, calls = os.write, [0]

    def flaky(fd: int, b: bytes) -> int:
        calls[0] += 1
        return real(fd, bytes(b[:5])) if calls[0] == 1 else 0  # 5 bytes, then the disk stops
    monkeypatch.setattr(os, "write", flaky)
    with pytest.raises(OSError, match="short write"):
        j.append(RecordKind.intent, {"receipt_id": "rc_x", "op": 1})
    monkeypatch.undo()
    assert j.head == head and (tmp_path / "j.jsonl").stat().st_size == size
    j.append(RecordKind.intent, {"receipt_id": "rc_x", "op": 1})  # the next append chains on cleanly
    assert [r.seq for r in Journal(tmp_path / "j.jsonl").records()] == [0, 1]


def test_roll_forward_refuses_a_db_head_not_in_the_journal(wrig: WRig, tmp_path: Path) -> None:
    """A state.db whose head comes from a different journal must not roll on."""
    from hue_bridge_ui.core.receipts import RecordKind
    _work(wrig)
    src = wrig.tmp / "journal" / "j.jsonl"
    db = ReceiptStore(tmp_path / "s.db")
    db.roll_forward(Journal(src))
    other = Journal(tmp_path / "other.jsonl")  # same length, different records
    for r in Journal(src).records():
        other.append(RecordKind(r.kind), {**r.payload, "_other": True})
    with pytest.raises(ChainError, match="head hash does not match"):
        db.roll_forward(other)
    short = Journal(tmp_path / "short.jsonl")
    short.append(RecordKind.intent, {"receipt_id": "rc_y", "op": 0})
    with pytest.raises(ChainError, match="head is not in this journal"):
        db.roll_forward(short)
    assert db.roll_forward(Journal(src)) == 0  # its own journal still rolls (nothing pending)
