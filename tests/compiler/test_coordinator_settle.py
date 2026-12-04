"""Adoption settles a dead executor's admission intent PER ADMISSION, by the identity of the request it admitted,
never by freshness.
Origin: a run left a pending intent after its POST timed out, while host_ops.jsonl already held the
readback-settled `config_receipt`. Loopback only: a fake run dir and real hash-chained journals.
"""
from __future__ import annotations

import datetime
import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from hue_bridge_ui.core.receipts import RecordKind
from hue_bridge_ui.stream.journal import HOST_OPS_FILE, HostJournal, HostKind
from hue_bridge_ui.writer.journal import Journal
from tests.compiler.test_coordinator_adopt import NEW, OLD, _kill, _old_executor
from tests.harness import coordinator as c

CFG = "/clip/v2/resource/entertainment_configuration"
BODY_A = {"type": "entertainment_configuration", "metadata": {"name": "probe A ha:AAAAAA"}}
BODY_B = {"type": "entertainment_configuration", "metadata": {"name": "probe B ha:BBBBBB"}}
# journal field values, not requests sent: named so a call site does not read as one to tests/test_exemptions.py
POST, PUT = "POST", "PUT"


def _identity(writer: str, method: str, path: str, body: Any) -> dict[str, Any]:
    """The request identity an admission carries: writer, method, key-less path, sha256 of the canonical body."""
    blob = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return {"writer": writer, "method": method, "path": path, "body_sha256": hashlib.sha256(blob).hexdigest()}


A = _identity("v2", POST, CFG, BODY_A)
V1 = _identity("v1", PUT, "/lights/23/state", {"bri": 77})
V1_RID = "rc_1111111111111111"


def _now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z")


def _host(root: Path) -> HostJournal:
    return HostJournal(root / "rig-state" / "v02a-p0" / "journal" / HOST_OPS_FILE)


def _op(rid: str, i: int, kind: str, method: str, path: str, body: Any, tag: str | None) -> dict[str, Any]:
    return {"receipt_id": rid, "op": i, "kind": kind, "method": method, "path": path, "body": body,
            "pre_image": None, "tag": tag}


def _receipt(rid: str, ops: list[dict[str, Any]]) -> dict[str, Any]:
    return {"receipt": {"receipt_id": rid, "created_at": _now(), "ops": ops}}


def _v2_intent(root: Path, rid: str, body: dict[str, Any]) -> None:
    """A v2 create plan's intent: the writer journals it BEFORE the request the proxy then admits."""
    j = _host(root)
    try:
        j.append(HostKind.config_intent, _op(rid, 0, "create", POST, CFG, body, "ha:" + rid[-6:]))
    finally:
        j.close()


def _v2_receipt(root: Path, rid: str, outcome: str) -> None:
    j = _host(root)
    try:
        j.append(HostKind.config_receipt, _receipt(rid, [
            {"addr": CFG + "/1cd11c3d", "kind": "create", "pre_image": None, "post_image": None,
             "outcome": outcome, "tag": "ha:" + rid[-6:]}]))
    finally:
        j.close()


def _v2(root: Path, plans: list[tuple[str, dict[str, Any], str | None]]) -> None:
    """One v2 create plan per (receipt id, body, outcome); outcome None = the plan is still open (no receipt)."""
    for rid, body, outcome in plans:
        _v2_intent(root, rid, body)
        if outcome is not None:
            _v2_receipt(root, rid, outcome)


def _v1_intent(root: Path) -> None:
    """The shape: an admitted PUT /lights/23/state (intent BEFORE the request)."""
    j = Journal(root / "rig-state" / "seq" / "journal.jsonl")
    try:
        j.append(RecordKind.intent, {"receipt_id": V1_RID, "op": 0, "kind": "modify", "method": "PUT",
                                     "path": "/lights/23/state", "body": {"bri": 77}, "pre_image": {"bri": 254},
                                     "tag": None, "plan": {"automation_id": "x", "principal": "ace",
                                                           "source_snapshot": {}}})
    finally:
        j.close()


def _v1_close(root: Path, outcome: str) -> None:
    """Its outcome and the plan's closing receipt."""
    j = Journal(root / "rig-state" / "seq" / "journal.jsonl")
    try:
        j.append(RecordKind.outcome, {"receipt_id": V1_RID, "op": 0, "outcome": outcome, "post_image": None,
                                      "created_id": None})
        j.append(RecordKind.write_log, {"receipt": {
            "receipt_id": V1_RID, "bridge_id": c.BRIDGE, "automation_id": "x", "created_at": _now(),
            "principal": "ace", "source_snapshot": {}, "ops": [{"addr": "/lights/23/state", "kind": "modify",
                                                                "pre_image": {"bri": 254}, "post_image": None,
                                                                "outcome": outcome}]}})
    finally:
        j.close()


def _marks(root: Path) -> dict[str, int]:
    """Each live journal's byte length at admission, as `admitted()` records it (the occurrence)."""
    state = root / "rig-state"
    return {str(p.relative_to(state)): p.stat().st_size for p in sorted(state.rglob("*.jsonl"))} \
        if state.is_dir() else {}


def _pending(root: Path, request: dict[str, Any] | None) -> Path:
    """The dead executor's admission intent, as `admitted()` writes it (with the request it admitted)."""
    _kill(_old_executor(root, pending=True))
    p = root / OLD / "pending-x.json"
    c.save(p, {"run": OLD, "state": "admitted", **({"request": request, "marks": _marks(root)} if request else {})})
    return p


def _refused(root: Path, pending: Path, match: str) -> None:
    with pytest.raises(c.CoordinatorRefused, match=match):
        c.Ownership(root, NEW).adopt(OLD)
    assert pending.exists() and not (root / OLD / "settled-x.json").exists()
    assert json.loads((root / "active.json").read_text())["run"] == OLD
    assert not (root / OLD / "adopted").exists()


def test_adopt_settles_an_admission_by_its_own_receipt(tmp_path: Path) -> None:
    """(d) pending A + A's receipt with A's op `ok` -> settled, with A's receipt id in the evidence."""
    _v2(tmp_path, [("rc_bbbbbbbbbbbbbbbb", BODY_B, "ok")])
    _v2_intent(tmp_path, "rc_aaaaaaaaaaaaaaaa", BODY_A)
    pending = _pending(tmp_path, A)
    _v2_receipt(tmp_path, "rc_aaaaaaaaaaaaaaaa", "ok")
    c.Ownership(tmp_path, NEW).adopt(OLD)
    assert not pending.exists()
    settled = json.loads((tmp_path / OLD / "settled-x.json").read_text())
    assert settled["intent"] == "pending-x.json" and settled["settled_by"] == NEW and settled["request"] == A
    assert settled["settlement"] == {"writer": "v2", "journal": "v02a-p0/journal/" + HOST_OPS_FILE,
                                     "receipt_id": "rc_aaaaaaaaaaaaaaaa", "op": 0, "outcome": "ok"}
    [entry] = settled["journals"]
    assert entry["path"] == "v02a-p0/journal/" + HOST_OPS_FILE and len(entry["sha256"]) == 64
    active = json.loads((tmp_path / "active.json").read_text())
    assert active["run"] == NEW and active["adopts"] == OLD


def test_adopt_refuses_an_admission_only_an_unrelated_receipt_follows(tmp_path: Path) -> None:
    """(a) pending for request A; the journal holds only request B's NEWER receipt -> refused, the fence stays."""
    pending = _pending(tmp_path, A)
    _v2(tmp_path, [("rc_bbbbbbbbbbbbbbbb", BODY_B, "ok")])
    _refused(tmp_path, pending, "matches 0 journaled intents")


def test_adopt_refuses_an_admission_whose_op_outcome_is_unknown(tmp_path: Path) -> None:
    """(b) pending A + A's receipt, but A's op is `unknown` (an inconclusive readback): the POST may still land."""
    _v2_intent(tmp_path, "rc_aaaaaaaaaaaaaaaa", BODY_A)
    pending = _pending(tmp_path, A)
    _v2_receipt(tmp_path, "rc_aaaaaaaaaaaaaaaa", "unknown")
    _refused(tmp_path, pending, "outcome unknown is not settled")


def test_adopt_refuses_while_a_v2_plan_is_open(tmp_path: Path) -> None:
    """(c) an open v2 plan (intent, no receipt) beside A's own settled receipt -> refused."""
    _v2_intent(tmp_path, "rc_aaaaaaaaaaaaaaaa", BODY_A)
    pending = _pending(tmp_path, A)
    _v2(tmp_path, [("rc_cccccccccccccccc", BODY_B, None)])
    _v2_receipt(tmp_path, "rc_aaaaaaaaaaaaaaaa", "ok")
    _refused(tmp_path, pending, "v2 plan rc_cccccccccccccccc open")


def test_adopt_refuses_an_admission_whose_plan_never_journaled_an_intent(tmp_path: Path) -> None:
    """(c) the admitted request's plan was interrupted before any intent; another plan's receipt is newer."""
    pending = _pending(tmp_path, _identity("v2", POST, CFG, {"metadata": {"name": "never journaled"}}))
    _v2(tmp_path, [("rc_bbbbbbbbbbbbbbbb", BODY_B, "ok")])
    _refused(tmp_path, pending, "matches 0 journaled intents")


def test_adopt_refuses_an_admission_without_request_identity(tmp_path: Path) -> None:
    """An intent without its request (an older file, or a mutation no journal records) is never settled."""
    pending = _pending(tmp_path, None)
    _v2(tmp_path, [("rc_aaaaaaaaaaaaaaaa", BODY_A, "ok")])
    _refused(tmp_path, pending, "carries no request identity")


def test_adopt_refuses_a_v1_admission_whose_receipt_kept_the_op_unknown(tmp_path: Path) -> None:
    """A closed v1 plan is not a resolved mutation; its admitted PUT stayed `unknown`."""
    _v1_intent(tmp_path)
    pending = _pending(tmp_path, V1)
    _v1_close(tmp_path, "unknown")
    _refused(tmp_path, pending, "outcome unknown is not settled")


def test_adopt_settles_a_v1_admission_whose_op_landed(tmp_path: Path) -> None:
    _v1_intent(tmp_path)
    pending = _pending(tmp_path, V1)
    _v1_close(tmp_path, "ok")
    c.Ownership(tmp_path, NEW).adopt(OLD)
    assert not pending.exists()
    got = json.loads((tmp_path / OLD / "settled-x.json").read_text())["settlement"]
    assert got == {"writer": "v1", "journal": "seq/journal.jsonl", "receipt_id": V1_RID, "op": 0,
                   "outcome": "ok"}


def test_admitted_records_the_request_it_admits(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The intent file carries the request identity, so (a) is decidable after a death mid-request."""
    d = tmp_path / "run"
    d.mkdir()
    c.save(tmp_path / "active.json", {"run": "run", "ready": True})
    monkeypatch.setattr(c, "require_owner", lambda host, bridge: d)
    assert c.request_identity("v2", POST, CFG, BODY_A) == A
    _v2_intent(tmp_path, "rc_aaaaaaaaaaaaaaaa", BODY_A)  # the writer's intent precedes the request
    with c.admitted("192.0.2.201", c.BRIDGE, A):
        seen = [json.loads(p.read_text()) for p in d.glob("pending-*.json")]
    assert seen == [{"run": "run", "state": "admitted", "request": A, "marks": _marks(tmp_path)}]
    assert seen[0]["marks"] == {"v02a-p0/journal/" + HOST_OPS_FILE: (tmp_path / "rig-state" / "v02a-p0" / "journal" /
                                                                    HOST_OPS_FILE).stat().st_size}


# ---------------------------------------------------------------- the occurrence

def test_adopt_refuses_an_admission_settled_only_by_an_earlier_identical_request(tmp_path: Path) -> None:
    """Identity is contents, not occurrence. A was sent and receipted `ok`; the SAME body is
    admitted again with no new intent journaled -> the old receipt does not settle the new admission."""
    _v2(tmp_path, [("rc_aaaaaaaaaaaaaaaa", BODY_A, "ok")])
    pending = _pending(tmp_path, A)
    _refused(tmp_path, pending, "matches 0 journaled intents")


def test_adopt_settles_the_second_of_two_identical_requests_by_its_own_receipt(tmp_path: Path) -> None:
    """The same body sent twice: the admission of the second binds the second plan, never the first."""
    _v2(tmp_path, [("rc_aaaaaaaaaaaaaaaa", BODY_A, "unknown")])
    _v2_intent(tmp_path, "rc_dddddddddddddddd", BODY_A)
    pending = _pending(tmp_path, A)
    _v2_receipt(tmp_path, "rc_dddddddddddddddd", "ok")
    c.Ownership(tmp_path, NEW).adopt(OLD)
    assert not pending.exists()
    got = json.loads((tmp_path / OLD / "settled-x.json").read_text())["settlement"]
    assert got["receipt_id"] == "rc_dddddddddddddddd" and got["outcome"] == "ok"


def test_adopt_refuses_an_admission_with_no_journal_position(tmp_path: Path) -> None:
    """An older intent carries its request but not where the journals stood: its occurrence is unknowable."""
    _v2_intent(tmp_path, "rc_aaaaaaaaaaaaaaaa", BODY_A)
    pending = _pending(tmp_path, A)
    c.save(pending, {"run": OLD, "state": "admitted", "request": A})
    _v2_receipt(tmp_path, "rc_aaaaaaaaaaaaaaaa", "ok")
    _refused(tmp_path, pending, "no journal position")


def test_adopt_matches_the_receipt_op_of_the_admitted_intent_not_the_first_on_its_address(tmp_path: Path) -> None:
    """Two ops on ONE address in one plan; the first `ok`, the second `unknown`. The admission is
    the second's request -> refused (the first-match lookup read the first op's `ok`)."""
    rid, path = "rc_eeeeeeeeeeeeeeee", CFG + "/1cd11c3d"
    first, second = {"metadata": {"name": "one ha:EEEEEE"}}, {"metadata": {"name": "two ha:EEEEEE"}}
    j = _host(tmp_path)
    try:
        j.append(HostKind.config_intent, _op(rid, 0, "modify", PUT, path, first, None))
        j.append(HostKind.config_intent, _op(rid, 1, "modify", PUT, path, second, None))
    finally:
        j.close()
    pending = _pending(tmp_path, _identity("v2", PUT, path, second))
    j = _host(tmp_path)
    try:
        j.append(HostKind.config_receipt, _receipt(rid, [
            {"addr": path, "kind": "modify", "pre_image": None, "post_image": None, "outcome": o, "tag": None}
            for o in ("ok", "unknown")]))
    finally:
        j.close()
    _refused(tmp_path, pending, "outcome unknown is not settled")


def test_adopt_refuses_when_receipt_ops_cannot_be_aligned_with_the_plans_intents(tmp_path: Path) -> None:
    """A receipt that dropped one of two same-address ops (a recovered receipt skips some) cannot say which op
    its entry is: refused, never guessed."""
    rid, path = "rc_ffffffffffffffff", CFG + "/1cd11c3d"
    first, second = {"metadata": {"name": "one ha:FFFFFF"}}, {"metadata": {"name": "two ha:FFFFFF"}}
    j = _host(tmp_path)
    try:
        j.append(HostKind.config_intent, _op(rid, 0, "modify", PUT, path, first, None))
        j.append(HostKind.config_intent, _op(rid, 1, "modify", PUT, path, second, None))
    finally:
        j.close()
    pending = _pending(tmp_path, _identity("v2", PUT, path, second))
    j = _host(tmp_path)
    try:
        j.append(HostKind.config_receipt, _receipt(rid, [
            {"addr": path, "kind": "modify", "pre_image": None, "post_image": None, "outcome": "ok", "tag": None}]))
    finally:
        j.close()
    _refused(tmp_path, pending, "cannot be aligned")


def test_adopt_refuses_when_an_intent_is_rejournaled_after_its_receipt(tmp_path: Path) -> None:
    """An intent journaled AFTER its plan's receipt reopens the plan; the receipt no longer
    describes every op, so nothing settles on it."""
    _v2_intent(tmp_path, "rc_aaaaaaaaaaaaaaaa", BODY_A)
    pending = _pending(tmp_path, A)
    _v2_receipt(tmp_path, "rc_aaaaaaaaaaaaaaaa", "ok")
    _v2_intent(tmp_path, "rc_aaaaaaaaaaaaaaaa", BODY_A)
    _refused(tmp_path, pending, "v2 plan rc_aaaaaaaaaaaaaaaa open")
