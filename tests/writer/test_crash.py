"""kill -9 at each WAL boundary: a REAL child process is SIGKILLed at boundary k, then
a fresh BridgeWriter opens the same journal and reconciles. Every boundary has a declared outcome.

The plan is 2 creates + 1 modify (sensor, rule reading it, sensor rename). Boundaries, per op:
  before_intent | after_intent (request not sent) | after_send (bridge applied, no outcome) |
  after_outcome; plus after the last outcome (no write_log).  4 x 3 + 1 = 13 kill points.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from hue_bridge_ui.core.address import Class
from hue_bridge_ui.core.receipts import OpKind, OpOutcome
from hue_bridge_ui.writer.journal import Journal, pending_plans
from tests._fixtures import REPO
from tests.writer.conftest import WRig

B = "EC5EEDFFFEAF55DC"
BOUNDARIES = [(op, b) for op in range(3) for b in ("before_intent", "after_intent", "after_send", "after_outcome")] \
    + [(2, "before_write_log")]

CHILD = textwrap.dedent('''
    import os, signal, sys
    sys.path.insert(0, {repo!r})
    from pathlib import Path
    from hue_bridge_ui.core.address import Address, Class
    from hue_bridge_ui.core.receipts import OpKind, RecordKind
    from hue_bridge_ui.writer import writer as wm
    from hue_bridge_ui.writer.allowlist import Allowlist
    from hue_bridge_ui.writer.writer import BridgeWriter, Op, Plan

    KILL_OP, KILL_AT = {op}, {at!r}
    state = {{"op": -1}}
    die = lambda: os.kill(os.getpid(), signal.SIGKILL)

    w = BridgeWriter.open("127.0.0.1", {bid!r}, Path({key!r}), journal=Path({journal!r}), db=Path({db!r}),
                          allowlist=Allowlist(frozenset({{{bid!r}}}), frozenset({{{bid!r}}})),
                          ca_path=Path({ca!r}), port={port})
    orig_log, orig_send = w._log, w._session.send

    def log(kind, payload):
        op = int(payload.get("op", -1)) if kind is not RecordKind.write_log else 99
        if kind is RecordKind.intent and op == KILL_OP and KILL_AT == "before_intent":
            die()
        if kind is RecordKind.write_log and KILL_AT == "before_write_log":
            die()
        orig_log(kind, payload)
        if kind is RecordKind.intent:
            state["op"] = op
            if op == KILL_OP and KILL_AT == "after_intent":
                die()
        if kind is RecordKind.outcome and op == KILL_OP and KILL_AT == "after_outcome":
            die()

    def send(method, path, body=None):
        out = orig_send(method, path, body)
        if state["op"] == KILL_OP and KILL_AT == "after_send":
            die()
        return out

    w._log, w._session.send = log, send
    mem = {{"name": "kill mem", "type": "CLIPGenericStatus", "modelid": "HueBridgeUIMemory", "swversion": "1.0",
           "uniqueid": "hue-bridge-ui-kill", "manufacturername": "hue_bridge_ui", "state": {{"status": 0}}}}
    rule = {{"name": "kill rule", "status": "disabled",
            "conditions": [{{"address": "/sensors/$ref:m/state/status", "operator": "eq", "value": "1"}}],
            "actions": [{{"address": "/lights/8/state", "method": "PUT", "body": {{"on": True}}}}]}}
    w.execute(Plan({bid!r}, "kill", (Op(OpKind.create, Address(Class.sensors, "$ref:m"), mem),
                                     Op(OpKind.create, Address(Class.rules, "$ref:r"), rule),
                                     Op(OpKind.modify, Address(Class.sensors, "$ref:m"), {{"name": "kill mem b"}}, expect_tag=None))),
              principal="ace")
    print("COMPLETED")
''')


def _ours(rig: WRig) -> dict[str, list[str]]:
    return {"sensors": [k for k, v in rig.fb.dump["sensors"].items() if v.get("uniqueid") == "hue-bridge-ui-kill"],
            "rules": [k for k, v in rig.fb.dump["rules"].items() if str(v.get("name", "")).startswith("kill rule")]}


@pytest.mark.parametrize("op,at", BOUNDARIES, ids=[f"op{o}-{b}" for o, b in BOUNDARIES])
def test_kill9_at_wal_boundary_has_declared_outcome(wrig: WRig, op: int, at: str) -> None:
    wrig.w.close()  # the child must take the journal lock
    j, db = wrig.tmp / "journal" / "j.jsonl", wrig.tmp / "state.db"
    src = CHILD.format(repo=str(REPO), op=op, at=at, bid=B, key=str(wrig.keyfile), journal=str(j), db=str(db),
                       ca=str(wrig.pki.ca), port=wrig.port)
    p = subprocess.run([sys.executable, "-c", src], capture_output=True, text=True, timeout=60)
    assert p.returncode == -signal.SIGKILL, (p.returncode, p.stdout, p.stderr[-2000:])
    assert "COMPLETED" not in p.stdout
    before = _ours(wrig)
    pend = pending_plans(Journal(j))
    expect_pending = not (op == 0 and at == "before_intent")
    assert bool(pend) is expect_pending, pend
    # reopen: the kernel dropped the dead child's flock; the reconciler closes the plan
    wrig.w = wrig.writer()
    rec = wrig.w.recovered
    assert not pending_plans(Journal(j))
    if not expect_pending:
        assert rec == [] and before == {"sensors": [], "rules": []}
        return
    (r,) = rec
    assert r.source_snapshot.get("recovered") is True
    landed = {(o.kind, o.addr.cls) for o in r.ops if o.outcome is OpOutcome.ok}
    # declared outcome: the receipt holds exactly what is on the bridge, no more, no less
    assert ((OpKind.create, Class.sensors) in landed) == bool(before["sensors"])
    assert ((OpKind.create, Class.rules) in landed) == bool(before["rules"])
    mod_applied = bool(before["sensors"]) and wrig.fb.dump["sensors"][before["sensors"][0]]["name"].startswith(
        "kill mem b")
    mods = [o for o in r.ops if o.kind is OpKind.modify]
    # an intent-only modify is `ok` only when the bridge shows it; otherwise `unknown`
    if mod_applied:
        assert (OpKind.modify, Class.sensors) in landed
    elif mods:
        assert [o.outcome for o in mods] == [OpOutcome.unknown], mods
    # and the recovered receipt reverts to nothing left behind (an empty one has nothing to revert)
    if not r.ops:
        assert before == {"sensors": [], "rules": []}
        return
    if any(o.outcome is OpOutcome.unknown for o in r.ops):
        from hue_bridge_ui.writer.errors import Code, WriteRefused
        with pytest.raises(WriteRefused) as e:
            wrig.w.revert(r.receipt_id, principal="ace")
        assert e.value.reason == "receipt_outcome_unknown"
        assert e.value.code is Code.DIVERGED
        if not wrig.w.inverse(r, include_unknown=True).ops:
            # only creates that are still unresolved (never landed): kept as `unknown` with their
            # tag for a later reconcile, nothing on the bridge to undo
            assert all(o.kind is OpKind.create and o.tag for o in r.ops if o.outcome is OpOutcome.unknown)
            assert before == {"sensors": [], "rules": []}
            return
        wrig.w.revert(r.receipt_id, principal="ace", force=True, confirm=f"force {r.receipt_id}")
    else:
        wrig.w.revert(r.receipt_id, principal="ace")
    assert _ours(wrig) == {"sensors": [], "rules": []}


def test_second_writer_on_same_journal_refused(wrig: WRig) -> None:
    from hue_bridge_ui.writer.journal import JournalLocked
    with pytest.raises(JournalLocked):
        wrig.writer()


def test_kill_points_count() -> None:
    assert len(BOUNDARIES) == 13
    assert json.dumps(BOUNDARIES)
    assert os.name == "posix"


TWO_CREATES = textwrap.dedent('''
    import os, signal, sys
    sys.path.insert(0, {repo!r})
    from pathlib import Path
    from hue_bridge_ui.core.address import Address, Class
    from hue_bridge_ui.core.receipts import OpKind
    from hue_bridge_ui.writer.allowlist import Allowlist
    from hue_bridge_ui.writer.writer import BridgeWriter, Op, Plan

    w = BridgeWriter.open("127.0.0.1", {bid!r}, Path({key!r}), journal=Path({journal!r}), db=Path({db!r}),
                          allowlist=Allowlist(frozenset({{{bid!r}}}), frozenset({{{bid!r}}})),
                          ca_path=Path({ca!r}), port={port})
    orig_send, n = w._session.send, [0]

    def send(method, path, body=None):
        out = orig_send(method, path, body)
        n[0] += 1
        if n[0] == 2:  # the second POST landed; its outcome is never journaled
            os.kill(os.getpid(), signal.SIGKILL)
        return out

    w._session.send = send
    mem = lambda u: {{"name": "twin", "type": "CLIPGenericStatus", "modelid": "HUE_BRIDGE_UI", "swversion": "1.0",
                      "uniqueid": u, "manufacturername": "hue_bridge_ui", "state": {{"status": 0}}}}
    w.execute(Plan({bid!r}, "twins", (Op(OpKind.create, Address(Class.sensors, "$ref:a"), mem("hue-bridge-ui-twin-a")),
                                      Op(OpKind.create, Address(Class.sensors, "$ref:b"), mem("hue-bridge-ui-twin-b")))),
              principal="ace")
    print("COMPLETED")
''')


def test_kill_between_second_same_class_create_and_its_outcome_recovers_both(wrig: WRig) -> None:
    """Two CLIP sensor creates in one plan. With one tag per plan the
    reconciler saw two tagged sensors for op 1 and recovered neither; per-op tags tell them apart."""
    wrig.w.close()
    j, db = wrig.tmp / "journal" / "j.jsonl", wrig.tmp / "state.db"
    src = TWO_CREATES.format(repo=str(REPO), bid=B, key=str(wrig.keyfile), journal=str(j), db=str(db),
                             ca=str(wrig.pki.ca), port=wrig.port)
    p = subprocess.run([sys.executable, "-c", src], capture_output=True, text=True, timeout=60)
    assert p.returncode == -signal.SIGKILL, (p.returncode, p.stdout, p.stderr[-2000:])
    twins = sorted(k for k, v in wrig.fb.dump["sensors"].items() if str(v.get("uniqueid", "")).startswith("hue-bridge-ui-twin"))
    assert len(twins) == 2  # both POSTs really landed
    alerts: list[tuple[str, str, str]] = []
    from hue_bridge_ui.writer.allowlist import Allowlist
    from tests._fixtures import DEV_BRIDGE
    from hue_bridge_ui.writer.writer import BridgeWriter
    wrig.w = BridgeWriter.open("127.0.0.1", DEV_BRIDGE, wrig.keyfile, journal=j, db=db,
                               allowlist=Allowlist(frozenset({DEV_BRIDGE}), frozenset({DEV_BRIDGE})),
                               ca_path=wrig.pki.ca, port=wrig.port, alert=lambda *a: alerts.append(a))
    (r,) = wrig.w.recovered
    assert sorted(o.addr.id for o in r.ops if o.outcome is OpOutcome.ok) == twins
    assert not [a for a in alerts if a[0] == "recovery_ambiguous"], alerts
    wrig.w.revert(r.receipt_id, principal="ace")
    assert not [k for k, v in wrig.fb.dump["sensors"].items() if str(v.get("uniqueid", "")).startswith("hue-bridge-ui-twin")]


def test_interrupted_rename_overtaken_by_another_client_is_not_attributed(wrig: WRig) -> None:
    """Journal a sensor rename A -> B, crash before sending it, another client
    renames the sensor to C. Recovery must not record C as our post-image, and revert must not
    turn C back into A without a typed force."""
    from hue_bridge_ui.writer.errors import Code, WriteRefused
    wrig.w.close()
    j, db = wrig.tmp / "journal" / "j.jsonl", wrig.tmp / "state.db"
    src = CHILD.format(repo=str(REPO), op=2, at="after_intent", bid=B, key=str(wrig.keyfile), journal=str(j),
                       db=str(db), ca=str(wrig.pki.ca), port=wrig.port)
    p = subprocess.run([sys.executable, "-c", src], capture_output=True, text=True, timeout=60)
    assert p.returncode == -signal.SIGKILL, (p.returncode, p.stderr[-2000:])
    (sid,) = _ours(wrig)["sensors"]
    tag = wrig.fb.dump["sensors"][sid]["name"].rsplit(" ", 1)[-1]
    wrig.fb.dump["sensors"][sid]["name"] = f"other client {tag}"  # C (keeps our tag; only the name moved)
    wrig.w = wrig.writer()
    (r,) = wrig.w.recovered
    (mod,) = [o for o in r.ops if o.kind is OpKind.modify]
    assert mod.outcome is OpOutcome.unknown
    with pytest.raises(WriteRefused) as e:
        wrig.w.revert(r.receipt_id, principal="ace")
    assert e.value.reason == "receipt_outcome_unknown" and e.value.code is Code.DIVERGED
    assert wrig.fb.dump["sensors"][sid]["name"] == f"other client {tag}"  # C survives
