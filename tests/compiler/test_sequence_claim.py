"""A sequence claim gets one audited stop, never general adoption of a tagged claim."""
from __future__ import annotations

import pytest

from hue_bridge_ui.backend.hue_v1_rules.sequence import compile_sequence
from hue_bridge_ui.core.address import Address, Class
from hue_bridge_ui.core.receipts import OpKind
from hue_bridge_ui.core.tag import tag_of
from hue_bridge_ui.core.address import Resource
from hue_bridge_ui.model.effects import Sequence, Step
from hue_bridge_ui.writer.errors import WriteRefused
from hue_bridge_ui.writer.writer import BridgeWriter, Op, Plan
from tests.compiler.seqtools import armed, stage, switch
from tests.compiler.test_install import R, r  # noqa: F401


@pytest.mark.parametrize("case", ["ok", "confirmation", "shape", "start", "extra", "foreign_rule", "disabled", "delay",
                                  "stage_status", "ungated"])
def test_recovered_sequence_stop(r: R, case: str) -> None:
    plan = compile_sequence("claim", "Claim", Sequence((Step((.3, .3), 60), Step((.5, .4), 180)), 3, "82"),
                            r.be.view(r.w.bridge_id))
    rec = r.be.install(plan)
    # the stop is the family's armed flag; its stage status is never a stop (stage_status)
    sid = (stage if case == "stage_status" else armed)(rec)
    rid = next(o.addr.id for o in rec.ops if o.addr.cls is Class.rules)
    switch(r.rb.ext_set, rec, True)
    if case == "ungated":  # one stage rule lost its armed condition: no longer the compiled family
        r.rb.dump["rules"][rid]["conditions"].pop()
    if case == "shape":
        r.rb.dump["rules"][rid]["actions"].append({"address": "/groups/82/action", "method": "PUT", "body": {"on": False}})
    if case == "foreign_rule":
        r.rb.dump["rules"][rid]["name"] = "foreign"
    if case == "disabled":
        r.rb.dump["rules"][rid]["status"] = "disabled"
    if case == "delay":
        timed = next(o.addr.id for o in rec.ops if o.addr.cls is Class.rules and o.addr.id != rid)
        r.rb.dump["rules"][timed]["conditions"][1]["value"] = "PT00:00:04"
    # A fresh journal has no receipts: the tagged sensor is a recovered claim.
    w = BridgeWriter.open("127.0.0.1", r.w.bridge_id, r.keyfile, journal=r.tmp / "lost" / "j.jsonl",
                          db=r.tmp / "lost.db", allowlist=r.w.allowlist, ca_path=r.pki.ca, port=r.port,
                          write_via=("127.0.0.1", r.pport, r.pca))
    try:
        body: dict[str, object] = {"status": 0} if case == "stage_status" else {"flag": case == "start"}
        if case == "extra":
            body["status"] = 0
        op = Op(OpKind.modify, Address(Class.sensors, sid, ("state",)), body,
                expect_tag=tag_of(Resource(Class.sensors, sid, r.rb.dump["sensors"][sid])))
        confirm = None if case == "confirmation" else f"stop recovered sequence sensors/{sid}"
        at = len(r.rb.writes)
        if case == "ok":
            stopped = w.execute(Plan(w.bridge_id, "sequence:recovered-stop", (op,)), principal="ace", confirm=confirm)
            assert stopped.principal == "ace"
            assert r.rb.dump["sensors"][sid]["state"]["flag"] is False
            import json
            records = [json.loads(line) for line in (r.tmp / "lost" / "j.jsonl").read_text().splitlines()]
            assert any(row.get("payload", {}).get("plan", {}).get("confirmation") == confirm for row in records)
            assert not r.px.unexplained()
        else:
            with pytest.raises(WriteRefused):
                w.execute(Plan(w.bridge_id, "sequence:recovered-stop", (op,)), principal="ace", confirm=confirm)
            assert len(r.rb.writes) == at
    finally:
        w.close()
