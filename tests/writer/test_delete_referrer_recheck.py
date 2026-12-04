"""The write-time delete referrer recheck.

A resource of unknown shape appearing on the bridge mid-plan made `reverse_refs` raise a bare RefsError
out of `execute`, so the ops that already landed were never closed in a receipt. It must be a refusal that closes
the plan failed (WriteFailed, receipt on file, `write_failed` alert).

Ordering. A plan that deletes a sensor BEFORE the rule that reads it is refused by `_validate` (the
referrer is still in the projected state at that op) before anything is written; referrer first is accepted."""

from __future__ import annotations

from typing import Any

import pytest

from hue_bridge_ui.core.address import Address, Class
from hue_bridge_ui.core.receipts import OpKind, OpOutcome
from hue_bridge_ui.writer.errors import Code, WriteFailed, WriteRefused
from hue_bridge_ui.writer.writer import Op, Plan
from tests.conftest import live_tag
from tests.writer.conftest import WRig

B = "EC5EEDFFFEAF55DC"
LIGHT = "8"
_MEM = {"name": "m", "type": "CLIPGenericStatus", "modelid": "HUE_BRIDGE_UI", "swversion": "1.0",
        "uniqueid": "r6-mem", "manufacturername": "hue_bridge_ui", "state": {"status": 0}}


def _ours(r: WRig) -> tuple[str, str]:
    rule = {"name": "A", "status": "enabled",
            "conditions": [{"address": "/sensors/$ref:m/state/status", "operator": "eq", "value": "1"}],
            "actions": [{"address": f"/lights/{LIGHT}/state", "method": "PUT", "body": {"on": True}}]}
    out = r.w.execute(Plan(B, "mk", (Op(OpKind.create, Address(Class.sensors, "$ref:m"), _MEM),
                                     Op(OpKind.create, Address(Class.rules, "$ref:r"), rule))), principal="ace")
    return out.ops[0].addr.id, out.ops[1].addr.id


def _del(r: WRig, cls: Class, id_: str) -> Op:
    return Op(OpKind.delete, Address(cls, id_), None, expect_tag=live_tag(r.fb, cls, id_))


def test_unparseable_resource_appearing_mid_plan_closes_the_plan_failed(wrig: WRig) -> None:
    sid, rid = _ours(wrig)
    fb = wrig.fb
    alerts: list[tuple[str, str, str]] = []
    wrig.w._alert = lambda k, b, d: alerts.append((k, b, d))
    real = fb.reject_next

    def other_app(m: str, p: str, b: Any) -> Any:
        if m == "DELETE" and p == f"/rules/{rid}":  # after op 0 lands, another app writes an unknown shape
            fb.reject_next = real
            fb.dump["rules"]["990"] = {"name": "odd", "owner": "someoneelse", "status": "enabled",
                                       "conditions": "nope", "actions": []}
        return None
    fb.reject_next = other_app
    with pytest.raises(WriteFailed) as e:
        wrig.w.execute(Plan(B, "rm", (_del(wrig, Class.rules, rid), _del(wrig, Class.sensors, sid))),
                       principal="ace", _internal_delete=True)
    assert "refs_unparseable" in str(e.value), e.value
    rec = wrig.w.store.get(e.value.receipt_id)
    assert rec is not None, "the ops that landed must be closed in a receipt"
    assert [(o.addr.cls, o.outcome) for o in rec.ops] == [(Class.rules, OpOutcome.ok)]
    assert sid in fb.dump["sensors"] and rid not in fb.dump["rules"]
    assert any(k == "write_failed" for k, _, _ in alerts), alerts


def test_target_deleted_before_its_referrer_is_refused_before_any_write(wrig: WRig) -> None:
    sid, rid = _ours(wrig)
    n = len(wrig.fb.writes)
    with pytest.raises(WriteRefused) as e:
        wrig.w.execute(Plan(B, "rm", (_del(wrig, Class.sensors, sid), _del(wrig, Class.rules, rid))),
                       principal="ace", _internal_delete=True)
    assert e.value.code is Code.DEPENDENCY and f"rules/{rid}" in e.value.detail, e.value
    assert len(wrig.fb.writes) == n, "nothing may be written when the order is wrong"
    out = wrig.w.execute(Plan(B, "rm", (_del(wrig, Class.rules, rid), _del(wrig, Class.sensors, sid))),
                         principal="ace", _internal_delete=True)
    assert [o.outcome for o in out.ops] == [OpOutcome.ok, OpOutcome.ok]
