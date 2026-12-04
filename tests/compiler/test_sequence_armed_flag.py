"""Three armed-flag holes, each red-first on the rule-executing fake.

1. A NON-looping sequence's final stage wrote only `s := 0`, so its ARMED flag stayed true and
   `helper_running` read it running forever (start refused `sequence_running`, the running budget kept counting it).
2. The writer re-validates a recovered-claim stop after a caller gate, before sending, only for
   `{'status': 0}`. The armed-flag stop is `{'flag': False}`; a referencing rule added inside the gate must refuse it too.
3. Interrupted activation: a crash after `armed := true` and before `stage := 1` left the helper armed at stage 0,
   where no rule fires; `reconcile` read it running and waited on it forever. It now finishes it as a stop.
"""
from __future__ import annotations

from typing import Any

import pytest

from hue_bridge_ui.backend.hue_v1_rules.sequence import compile_sequence
from hue_bridge_ui.core.address import Address, Class, Resource
from hue_bridge_ui.core.receipts import OpKind
from hue_bridge_ui.core.sequence import helper_running, timed_sequence_rules
from hue_bridge_ui.core.tag import tag_of
from hue_bridge_ui.model.effects import Sequence, Step
from hue_bridge_ui.writer.errors import WriteFailed, WriteRefused
from hue_bridge_ui.writer.writer import BridgeWriter, Op, Plan
from tests.compiler.seqtools import armed, stage, switch
from tests.compiler.test_install import R, r  # noqa: F401
from tests.compiler.test_sequence_safety import sequence  # noqa: F401


def test_non_looping_sequence_disarms_when_it_finishes(r: R) -> None:
    spec = Sequence((Step((0.3, 0.3), 60), Step((0.5, 0.4), 180)), 3, "82", loop=False)
    plan = compile_sequence("nl", "Once", spec, r.be.view(r.w.bridge_id))
    # the disarming final stage is still the compiled family (the audited stop, cycle analysis)
    bodies = {o.addr.id: o.body for o in plan.rules}
    assert sum(timed_sequence_rules(bodies)[k] != b for k, b in bodies.items()) == 2
    rec = r.be.install(plan)
    flag, status = armed(rec), stage(rec)
    try:
        switch(r.rb.ext_set, rec, True)
        assert r.rb.dump["sensors"][flag]["state"]["flag"] is True
        r.rb.advance(2 * 3 + 0.5)  # r1 at 3 s, r2 (the last stage) at 6 s
        assert r.rb.dump["sensors"][status]["state"]["status"] == 0
        assert r.rb.dump["sensors"][flag]["state"]["flag"] is False
        assert not helper_running(r.rb.dump["sensors"][flag])
    finally:
        switch(r.rb.ext_set, rec, False)
        r.be.uninstall(rec)


def test_recovered_flag_stop_rechecked_after_gate(r: R) -> None:
    plan = compile_sequence("gate", "Gate", Sequence((Step((.3, .3), 60), Step((.5, .4), 180)), 3, "82"),
                            r.be.view(r.w.bridge_id))
    rec = r.be.install(plan)
    sid = armed(rec)
    switch(r.rb.ext_set, rec, True)
    w = BridgeWriter.open("127.0.0.1", r.w.bridge_id, r.keyfile, journal=r.tmp / "lost" / "j.jsonl",
                          db=r.tmp / "lost.db", allowlist=r.w.allowlist, ca_path=r.pki.ca, port=r.port,
                          write_via=("127.0.0.1", r.pport, r.pca))
    foreign = "9" + max(r.rb.dump["rules"], key=len)  # an id no installed rule holds
    try:
        op = Op(OpKind.modify, Address(Class.sensors, sid, ("state",)), {"flag": False},
                expect_tag=tag_of(Resource(Class.sensors, sid, r.rb.dump["sensors"][sid])))

        def gate(i: int, created: Any) -> None:
            # after validation, a foreign rule starts reading the flag: no longer one compiled family
            r.rb.dump["rules"][foreign] = {"name": "foreign", "status": "enabled", "recycle": False, "owner": "x",
                "conditions": [{"address": f"/sensors/{sid}/state/flag", "operator": "eq", "value": "false"}],
                "actions": [{"address": "/groups/82/action", "method": "PUT", "body": {"on": False}}]}

        at = len(r.rb.writes)
        with pytest.raises((WriteRefused, WriteFailed), match="OWNERSHIP"):
            w.execute(Plan(w.bridge_id, "sequence:recovered-stop", (op,)), principal="ace",
                      confirm=f"stop recovered sequence sensors/{sid}", gate=gate)
        assert not any(path.startswith(f"/sensors/{sid}") for _, path, _, _ in r.rb.writes[at:])
        assert r.rb.dump["sensors"][sid]["state"]["flag"] is True
    finally:
        r.rb.dump["rules"].pop(foreign, None)
        w.close()
        switch(r.rb.ext_set, rec, False)
        r.be.uninstall(rec)


def test_legacy_non_looping_family_still_recognised(r: R) -> None:
    """A non-looping armed-flag family installed by an OLDER compiler ends in `status := 0`
    alone. The recogniser must still accept it, so its recovered `flag := false` stop is not refused."""
    from hue_bridge_ui.core.sequence import recovered_sequence_stop

    spec = Sequence((Step((0.3, 0.3), 60), Step((0.5, 0.4), 180)), 3, "82", loop=False)
    plan = compile_sequence("legacy", "Legacy", spec, r.be.view(r.w.bridge_id))
    rec = r.be.install(plan)
    sid = armed(rec)
    rules = r.rb.dump["rules"]
    final = [k for k, b in rules.items() if (b.get("actions") or [{}])[0].get("body") == {"flag": False}]
    assert len(final) == 1
    current = rules[final[0]]["actions"]
    rules[final[0]]["actions"] = current[1:]  # the older compiler's terminal rule
    switch(r.rb.ext_set, rec, True)
    w = BridgeWriter.open("127.0.0.1", r.w.bridge_id, r.keyfile, journal=r.tmp / "legacy" / "j.jsonl",
                          db=r.tmp / "legacy.db", allowlist=r.w.allowlist, ca_path=r.pki.ca, port=r.port,
                          write_via=("127.0.0.1", r.pport, r.pca))
    try:
        family = {k: b for k, b in rules.items() if any(f"/sensors/{sid}/" in c.get("address", "")
                                                         for c in b.get("conditions") or [])}
        assert sum(timed_sequence_rules(family)[k] != b for k, b in family.items()) == 2
        assert recovered_sequence_stop(sid, r.rb.dump["sensors"][sid], rules)
        op = Op(OpKind.modify, Address(Class.sensors, sid, ("state",)), {"flag": False},
                expect_tag=tag_of(Resource(Class.sensors, sid, r.rb.dump["sensors"][sid])))
        w.execute(Plan(w.bridge_id, "sequence:recovered-stop", (op,)), principal="ace",
                  confirm=f"stop recovered sequence sensors/{sid}")
        assert r.rb.dump["sensors"][sid]["state"]["flag"] is False
    finally:
        w.close()
        rules[final[0]]["actions"] = current  # back to the receipt's post-image so the revert matches
        switch(r.rb.ext_set, rec, False)
        r.be.uninstall(rec)


@pytest.mark.parametrize("crash", ["start", "stop"])
def test_activation_crash_between_arm_and_stage_is_reconciled(sequence: Any, crash: str) -> None:  # noqa: F811
    r, eng, svc = sequence
    spec = Sequence((Step((0.3, 0.3), 60), Step((0.5, 0.4), 180)), 3, "82")
    receipt = svc.install_sequence(r.w.bridge_id, "Crash", spec, "ace")
    flag, status = armed(receipt), stage(receipt)
    execute = eng.w.execute
    # start: die after `armed := true`, before `stage := 1`; stop: die after journaling `stopping`, before `armed := false`
    fatal = {"status": 1} if crash == "start" else {"flag": False}

    def die(plan: Plan, **kw: Any) -> Any:
        if plan.ops[0].body == fatal:
            raise SystemExit(f"process died in {crash}")  # not an Exception: no in-band cleanup
        return execute(plan, **kw)

    started: dict[str, Any] = {}
    if crash == "stop":
        started = svc.start_sequence(r.w.bridge_id, receipt.receipt_id, "ace")
    eng.w.execute = die  # type: ignore[method-assign]
    try:
        with pytest.raises(SystemExit):
            if crash == "start":
                svc.start_sequence(r.w.bridge_id, receipt.receipt_id, "ace")
            else:
                svc.stop(started["op_id"], "ace")
    finally:
        eng.w.execute = execute  # type: ignore[method-assign]
    op = next(o for o in eng.v2.store.open_ops(r.w.bridge_id) if o.get("receipt_id") == receipt.receipt_id)
    assert op["state"] == ("activating" if crash == "start" else "stopping")
    assert r.rb.dump["sensors"][flag]["state"]["flag"] is True
    if crash == "start":
        assert r.rb.dump["sensors"][status]["state"]["status"] == 0
        r.rb.advance(10)  # armed at stage 0: no rule ever fires
    closed = svc.reconcile()
    assert closed == [op["op_id"]], "reconcile waited on a helper whose start/stop was interrupted"
    assert eng.v2.store.op(op["op_id"])["state"] == "closed"
    assert r.rb.dump["sensors"][flag]["state"]["flag"] is False
    assert svc.sequences(r.w.bridge_id)[0]["running"] is False
    svc.uninstall_sequence(r.w.bridge_id, receipt.receipt_id, "ace")
