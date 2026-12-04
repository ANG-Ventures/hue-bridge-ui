"""The host-ops journal: own file, own chain, own enum, own projection.

Goldens freeze each record type's line and hash (a change to the encoding or the chain construction
breaks them). The rollback test proves a v0.1 reader cannot read one of these records, and that
the v0.1 journal + receipts store open untouched beside a populated `host_ops.jsonl`.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from hue_bridge_ui.core.address import Address, Class
from hue_bridge_ui.core.receipts import ChainError, OpKind, OpOutcome, Receipt, ReceiptOp, RecordKind
from hue_bridge_ui.core.tag import tag_for
from hue_bridge_ui.stream.journal import (
    HOST_OPS_FILE,
    HostJournal,
    HostKind,
    HostOpsStore,
    HostPersistRefused,
    pending_config_plans,
)
from hue_bridge_ui.core.journal import _rec_from_json
from hue_bridge_ui.writer.journal import Journal, ReceiptStore, receipt_to_json

CFG = "0d521b23-f55a-47cd-bf66-0de09f8318fb"
TAG = tag_for("rc_0000000000000001", 0)  # derived, never hand-built (single-definition lint)
B = "EC5EEDFFFEAF55DC"


def _receipt(kind: OpKind = OpKind.create, outcome: OpOutcome = OpOutcome.ok) -> Receipt:
    op = ReceiptOp(Address(Class.entertainment_configuration, CFG), kind, None,
                   {"metadata": {"name": "fx " + TAG}}, outcome, None, TAG)
    return Receipt("rc_0000000000000001", B, "fx:cfg", "2026-11-02T00:00:00", "ace", (op,))


INTENT = {"op_id": "op_0000000000000001", "residency": "host", "bridge_id": B, "lights": ["8", "23"],
          "spec": {"kind": "candle"}, "seed": 7, "principal": "ace", "receipt_id": None, "channel_map": {"8": 0, "23": 1},
          "pre_images": {"8": {"on": True, "bri": 100, "colormode": "xy", "xy": [0.4, 0.4], "ct": 300},
                         "23": {"on": False, "bri": 254, "colormode": "ct", "ct": 366}}}

# one golden per record type: (kind, payload, expected line hash at seq 0 from genesis)
GOLDENS: list[tuple[HostKind, dict[str, Any], str]] = [
    (HostKind.config_intent, {"receipt_id": "rc_0000000000000001", "op": 0, "kind": "create", "method": "POST",
                              "path": "/clip/v2/resource/entertainment_configuration", "body": {"type": "x"},
                              "pre_image": None, "tag": TAG},
     "36282d141f5d35b779b4d6accdcacfec0abc5a25103158a590b3b38a6a58afec"),
    (HostKind.config_receipt, {"receipt": receipt_to_json(_receipt())},
     "523f9c9fa3a39b547c4a58b76d0a46ebf1095f5230ee71cbf4bfe06f7d9c00cd"),
    (HostKind.effect_intent, INTENT, "1c3613e2f612a76e57f2054a59793b4241420644e46da0631f5cc30fe6f007de"),
    (HostKind.effect_state, {"op_id": "op_0000000000000001", "state": "activating"},
     "779d41210d65dba4cf4169809b3b67f319d9901b4d3f8446bb44cb9551f28890"),
    (HostKind.effect_restore, {"op_id": "op_0000000000000001", "light": "8", "write": {"on": True},
                               "readback": {"on": True}, "result": "ok"},
     "96c90e55fb9d74374d7638098dc24dce2fae79c8ef0874d551a0114728d53220"),
    (HostKind.effect_closed, {"op_id": "op_0000000000000001", "close_reason": "stopped", "restore": {"8": "ok"},
                              "frames_sent": 250},
     "a420d65452baa55541262e034e364b546e2f92c8b61658a97b0807494b28f897"),
]


def test_record_kinds_are_exactly_the_six_plus_the_separate_ack_kind() -> None:
    assert {k.value for k in HostKind} == {g[0].value for g in GOLDENS} | {"operator_ack", "restore_obligation"}
    assert HostKind.operator_ack not in {g[0] for g in GOLDENS}  # separate chain, never host_ops.jsonl
    assert HostKind.restore_obligation not in {g[0] for g in GOLDENS}  # restore_obligations.jsonl only
    # no host kind is a v0.1 kind, and no v0.1 kind leaks in here
    assert not {k.value for k in HostKind} & {k.value for k in RecordKind}


@pytest.mark.parametrize("kind,payload,want", GOLDENS, ids=[g[0].value for g in GOLDENS])
def test_golden_line(tmp_path: Path, kind: HostKind, payload: dict[str, Any], want: str) -> None:
    j = HostJournal(tmp_path / HOST_OPS_FILE)
    rec = j.append(kind, payload)
    j.close()
    line = (tmp_path / HOST_OPS_FILE).read_text().strip()
    assert json.loads(line) == {"seq": 0, "kind": kind.value, "payload": json.loads(json.dumps(payload)),
                                "prev_hash": "0" * 64, "hash": rec.hash}
    assert rec.hash == want, f"golden for {kind.value}: {rec.hash}"
    # the construction, restated by hand: sha256 over the sorted, compact JSON of (seq, kind, payload, prev_hash)
    doc = {"seq": 0, "kind": kind.value, "payload": json.loads(json.dumps(payload)), "prev_hash": "0" * 64}
    blob = json.dumps(doc, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    assert hashlib.sha256(blob).hexdigest() == want


def test_v01_reader_cannot_read_a_host_record_and_v01_stores_open_beside_it(tmp_path: Path) -> None:
    """Why the file is separate. The v0.1 reader (`RecordKind(d['kind'])`) raises on a host
    record, so host records must never enter the main journal; the main journal and its store
    still open and roll forward on a volume that holds a populated host_ops.jsonl."""
    jdir = tmp_path / "journal" / B
    hj = HostJournal(jdir / HOST_OPS_FILE)
    for kind, payload, _ in GOLDENS:
        hj.append(kind, payload)
    hj.close()
    with pytest.raises(ValueError):
        _rec_from_json((jdir / HOST_OPS_FILE).read_text().splitlines()[0])
    main = Journal(jdir / "journal.jsonl", lock=True)
    store = ReceiptStore(jdir / "receipts.db")
    assert store.roll_forward(main) == 0 and main.head == (-1, "0" * 64)
    main.close()
    store.close()


@pytest.fixture
def rig(tmp_path: Path) -> Iterator[tuple[HostJournal, HostOpsStore]]:
    j, s = HostJournal(tmp_path / HOST_OPS_FILE, forbid=frozenset({"x" * 40})), HostOpsStore(tmp_path / "state.db")
    try:
        yield j, s
    finally:
        s.close()
        j.close()


def _log(j: HostJournal, s: HostOpsStore, kind: HostKind, payload: dict[str, Any]) -> None:
    s.apply(j.append(kind, payload))


def test_effect_op_lifecycle_projection(tmp_path: Path, rig: tuple[HostJournal, HostOpsStore]) -> None:
    j, s = rig
    _log(j, s, HostKind.effect_intent, INTENT)
    assert s.live_lights(B) == frozenset()  # intent is not live yet
    _log(j, s, HostKind.effect_state, {"op_id": INTENT["op_id"], "state": "activating"})
    _log(j, s, HostKind.effect_state, {"op_id": INTENT["op_id"], "state": "running"})
    assert s.live_lights(B) == {"8", "23"}
    _log(j, s, HostKind.effect_state, {"op_id": INTENT["op_id"], "state": "reconnecting", "reconnects": 1})
    _log(j, s, HostKind.effect_state, {"op_id": INTENT["op_id"], "state": "running"})
    _log(j, s, HostKind.effect_state, {"op_id": INTENT["op_id"], "state": "stopping"})
    assert s.live_lights(B) == frozenset()
    for light in ("8", "23"):
        _log(j, s, HostKind.effect_restore, {"op_id": INTENT["op_id"], "light": light, "write": {}, "readback": {},
                                             "result": "ok"})
    _log(j, s, HostKind.effect_closed, {"op_id": INTENT["op_id"], "close_reason": "stopped", "restore": {},
                                        "frames_sent": 12})
    op = s.op(INTENT["op_id"])
    assert op is not None and op["state"] == "closed" and op["reconnects"] == 1 and op["frames_sent"] == 12
    assert op["restore"] == {"8": "ok", "23": "ok"} and s.open_ops() == []
    # rebuilt from the journal alone, the projection is identical
    s2 = HostOpsStore(tmp_path / "rebuilt.db")
    try:
        assert s2.roll_forward(j) == 9 and s2.op(INTENT["op_id"]) == op and s2.head == s.head
    finally:
        s2.close()


@pytest.mark.parametrize("bad", [
    [(HostKind.effect_state, {"op_id": "op_0000000000000001", "state": "running"})],        # intent -> running
    [(HostKind.effect_restore, {"op_id": "op_0000000000000001", "light": "8", "write": {}, "readback": {},
                                "result": "ok"})],                                         # restore while intent
    [(HostKind.effect_closed, {"op_id": "op_0000000000000001", "close_reason": "nope", "restore": {}})],
    [(HostKind.effect_closed, {"op_id": "op_0000000000000001", "close_reason": "stopped", "restore": {}}),
     (HostKind.effect_state, {"op_id": "op_0000000000000001", "state": "activating"})],     # after closed
    [(HostKind.effect_intent, INTENT)],                                                    # duplicate op id
    [(HostKind.effect_state, {"op_id": "op_unknown", "state": "activating"})],
])
def test_out_of_state_records_refused_and_not_applied(tmp_path: Path, rig: tuple[HostJournal, HostOpsStore], bad: list[tuple[HostKind, dict[str, Any]]]) -> None:
    j, s = rig
    _log(j, s, HostKind.effect_intent, INTENT)
    for kind, payload in bad[:-1]:
        _log(j, s, kind, payload)
    head = s.head
    with pytest.raises(ValueError):
        _log(j, s, *bad[-1])
    assert s.head == head  # rolled back


@pytest.mark.parametrize("payload", [
    {**INTENT, "op_id": "op_2", "pre_images": {"8": {}}},          # one pre-image per planned light
    {**INTENT, "op_id": "op_3", "lights": []},
    {**INTENT, "op_id": "op_4", "residency": "cloud"},
])
def test_intent_without_complete_pre_images_refused(tmp_path: Path, rig: tuple[HostJournal, HostOpsStore], payload: dict[str, Any]) -> None:
    j, s = rig
    with pytest.raises(ValueError):
        _log(j, s, HostKind.effect_intent, payload)
    assert s.open_ops() == []


def test_credentials_refused_before_any_byte(tmp_path: Path, rig: tuple[HostJournal, HostOpsStore]) -> None:
    j, s = rig
    with pytest.raises(HostPersistRefused):
        j.append(HostKind.effect_state, {"op_id": "x", "state": "x" * 40})
    with pytest.raises(HostPersistRefused):
        j.append(HostKind.config_intent, {"path": "/api/" + "A" * 40 + "/lights"})
    assert not (tmp_path / HOST_OPS_FILE).exists() or (tmp_path / HOST_OPS_FILE).read_text() == ""


def test_tampered_journal_refuses_open(tmp_path: Path, rig: tuple[HostJournal, HostOpsStore]) -> None:
    j, s = rig
    _log(j, s, HostKind.effect_intent, INTENT)
    _log(j, s, HostKind.effect_state, {"op_id": INTENT["op_id"], "state": "activating"})
    j.close()
    p = tmp_path / HOST_OPS_FILE
    lines = p.read_text().splitlines()
    d = json.loads(lines[1])
    d["payload"]["state"] = "running"
    p.write_text(lines[0] + "\n" + json.dumps(d) + "\n")
    with pytest.raises(ChainError):
        HostJournal(p)


def test_single_instance(tmp_path: Path) -> None:
    j = HostJournal(tmp_path / HOST_OPS_FILE)
    with pytest.raises(BlockingIOError):
        HostJournal(tmp_path / HOST_OPS_FILE)
    j.close()
    HostJournal(tmp_path / HOST_OPS_FILE).close()


def test_config_receipt_indexes_v2_creates_and_deletes(tmp_path: Path, rig: tuple[HostJournal, HostOpsStore]) -> None:
    j, s = rig
    _log(j, s, HostKind.config_intent, GOLDENS[0][1])
    assert list(pending_config_plans(j)) == ["rc_0000000000000001"]
    _log(j, s, HostKind.config_receipt, {"receipt": receipt_to_json(_receipt())})
    assert pending_config_plans(j) == {}
    got = s.lookup(B, Class.entertainment_configuration, CFG)
    assert got is not None and got.receipt_id == "rc_0000000000000001"
    gone = Receipt("rc_0000000000000002", B, "fx:cfg-gc", "2026-11-02T00:00:01", "ace",
                   (ReceiptOp(Address(Class.entertainment_configuration, CFG), OpKind.delete, None, None, OpOutcome.ok),))
    _log(j, s, HostKind.config_receipt, {"receipt": receipt_to_json(gone)})
    assert s.lookup(B, Class.entertainment_configuration, CFG) is None and s.created_rows() == []


# ---------------------------------------------------------------- record shape refusals
def test_closed_journal_refuses_append(tmp_path: Path) -> None:
    j1 = HostJournal(tmp_path / HOST_OPS_FILE)
    j1.append(HostKind.effect_state, {"op_id": "a", "state": "x"})
    j1.close()
    j2 = HostJournal(tmp_path / HOST_OPS_FILE)
    j2.append(HostKind.effect_state, {"op_id": "a", "state": "y"})
    with pytest.raises(ValueError, match="closed"):
        j1.append(HostKind.effect_state, {"op_id": "a", "state": "z"})
    assert [r.seq for r in j2.records()] == [0, 1]
    j2.close()


def test_unreadable_journal_releases_the_lock(tmp_path: Path) -> None:
    p = tmp_path / HOST_OPS_FILE
    p.write_text("{not json\n")
    with pytest.raises(ValueError):
        HostJournal(p)
    p.write_text("")
    HostJournal(p).close()  # the failed open did not leak its flock


def test_roll_forward_holds_the_store_lock(tmp_path: Path, rig: tuple[HostJournal, HostOpsStore]) -> None:
    """The head read, the batch selection and the commit happen under one lock: a concurrent apply cannot slip in
    between and be replayed again (which would move the head backwards)."""
    import threading
    j, s = rig
    j.append(HostKind.effect_intent, INTENT)
    entered = threading.Event()
    real = j.records

    def slow_records() -> Any:
        entered.set()
        threading.Event().wait(0.3)
        return real()
    j.records = slow_records  # type: ignore[method-assign]
    t = threading.Thread(target=s.roll_forward, args=(j,))
    t.start()
    entered.wait(2)
    got: list[Any] = []

    def try_lock() -> None:
        ok = s._lock.acquire(timeout=0.05)
        if ok:
            s._lock.release()
        got.append(ok)
    t2 = threading.Thread(target=try_lock)
    t2.start()
    t2.join()
    t.join()
    assert got == [False] and s.head[0] == 0


# ---------------------------------------------------------------- chain and projection refusals
def test_records_wait_for_an_append_in_progress(tmp_path: Path) -> None:
    import threading
    j = HostJournal(tmp_path / HOST_OPS_FILE)
    j.append(HostKind.effect_state, {"op_id": "a", "state": "x"})
    got: list[int] = []
    with j._lock:  # an append holds this lock from write to fsync (or truncation)
        t = threading.Thread(target=lambda: got.append(len(list(j.records()))))
        t.start()
        t.join(0.2)
        assert t.is_alive() and got == []
    t.join(2)
    assert got == [1]
    j.close()


def test_unterminated_tail_is_repaired_before_the_next_append(tmp_path: Path) -> None:
    p = tmp_path / HOST_OPS_FILE
    j = HostJournal(p)
    j.append(HostKind.effect_intent, INTENT)
    j.close()
    p.write_bytes(p.read_bytes().rstrip(b"\n"))
    j = HostJournal(p)
    j.append(HostKind.effect_state, {"op_id": INTENT["op_id"], "state": "activating"})
    j.close()
    j = HostJournal(p)
    assert [r.seq for r in j.records()] == [0, 1]
    j.close()


@pytest.mark.parametrize("sep", ["\u2028", "\u2029", "\u0085", "\x1c"])
def test_unicode_line_separators_in_a_payload_reopen(tmp_path: Path, sep: str) -> None:
    """Only `\\n` delimits a record; `str.splitlines` also splits on these."""
    p = tmp_path / HOST_OPS_FILE
    j = HostJournal(p)
    j.append(HostKind.config_intent, {"name": f"a{sep}b"})
    j.close()
    j = HostJournal(p)
    assert [r.payload["name"] for r in j.records()] == [f"a{sep}b"]
    j.close()


def test_host_journal_creates_its_directories_durably(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A new journal directory hierarchy is created through the core chain's durable mkdir (each new
    directory's parent fsynced), not a bare mkdir."""
    import hue_bridge_ui.stream.journal as sj
    made: list[Path] = []
    monkeypatch.setattr(sj, "mkdirs_durable", lambda d: made.append(d) or d.mkdir(parents=True, exist_ok=True))
    HostJournal(tmp_path / "a" / "b" / HOST_OPS_FILE).close()
    assert made == [tmp_path / "a" / "b"]


# ---------------------------------------------------------------- journal invariants (red first)
def test_apply_rechecks_the_record_hash(rig: tuple[HostJournal, HostOpsStore]) -> None:
    """A record whose payload no longer hashes to its `hash` is refused by `apply`, even when seq and prev_hash fit."""
    import dataclasses
    j, s = rig
    rec = j.append(HostKind.effect_intent, INTENT)
    forged = dataclasses.replace(rec, payload={**rec.payload, "lights": ["8", "23", "24"],
                                                "pre_images": {**INTENT["pre_images"], "24": {"on": False}}})
    with pytest.raises(ChainError):
        s.apply(forged)
    assert s.op(INTENT["op_id"]) is None and s.head == (-1, "0" * 64)


def test_rollback_truncation_is_fsynced(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A failed append truncates back to the last record AND fsyncs the truncation before raising."""
    import os as _os
    j = HostJournal(tmp_path / HOST_OPS_FILE)
    try:
        j.append(HostKind.effect_intent, INTENT)
        calls: list[str] = []
        real_fsync, real_trunc = _os.fsync, _os.ftruncate
        state = {"n": 0}

        def fsync(fd: int) -> None:
            state["n"] += 1
            calls.append("fsync")
            if state["n"] == 1:
                raise OSError("EIO on the record's fsync")
            real_fsync(fd)

        def ftruncate(fd: int, n: int) -> None:
            calls.append("ftruncate")
            real_trunc(fd, n)
        monkeypatch.setattr(_os, "fsync", fsync)
        monkeypatch.setattr(_os, "ftruncate", ftruncate)
        with pytest.raises(OSError):
            j.append(HostKind.effect_state, {"op_id": INTENT["op_id"], "state": "activating"})
        monkeypatch.undo()
        assert calls == ["fsync", "ftruncate", "fsync"]
        assert [r.seq for r in j.records()] == [0]
    finally:
        j.close()
