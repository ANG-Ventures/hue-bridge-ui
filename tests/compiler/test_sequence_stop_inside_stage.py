"""Armed flag: a stop must not lose to an in-flight stage.

Seen live: the switch stop wrote helper status 0 inside r1's fire; r1's own `status := 2` action landed after it, so r2
matched and stepped the light once more after the stop (the light read 180 then 110). With one status field carrying both
"stage" and "running", any stage action that lands after the stop resurrects the sequence. The fix: every stage rule
also requires the sequence's ARMED flag; stop writes armed false, which no stage action writes back.

The race is reproduced on the rule-executing fake: the product's stop runs between r1's group action and r1's
status action (the order the bridge applies one rule's actions in).
"""
from __future__ import annotations

from typing import Any

from hue_bridge_ui.core.address import Class
from hue_bridge_ui.model.effects import Sequence, Step
from tests.compiler.test_install import R, r  # noqa: F401
from tests.compiler.test_sequence_safety import sequence  # noqa: F401


def _stage_status(receipt: Any) -> str:
    return next(o.addr.id for o in receipt.ops if o.addr.cls is Class.sensors and
                (o.post_image or {}).get("type") == "CLIPGenericStatus")


def test_stop_inside_a_stage_fire_holds_the_light(sequence: Any) -> None:
    r, eng, svc = sequence
    spec = Sequence((Step((0.3, 0.3), 60), Step((0.5, 0.4), 180), Step((0.2, 0.3), 110)), 3, "82", fade_s=1)
    receipt = svc.install_sequence(r.w.bridge_id, "Race", spec, "ace")
    helper = _stage_status(receipt)
    rules = [o.addr.id for o in receipt.ops if o.addr.cls is Class.rules]
    op = svc.start_sequence(r.w.bridge_id, receipt.receipt_id, "ace")
    assert r.rb.dump["lights"]["8"]["state"]["bri"] == 60
    original = r.rb._apply
    raced: dict[str, Any] = {}

    def apply(address: str, body: dict[str, Any]) -> Any:
        # r1's second action (`status := 2`) lands only after the product's stop has been acknowledged
        if address == f"/sensors/{helper}/state" and body == {"status": 2} and not raced:
            raced["stop"] = svc.stop(op["op_id"], "ace")
            raced["at"] = r.rb.now
            raced["fired"] = len(r.rb.fired)
            raced["bri"] = r.rb.dump["lights"]["8"]["state"]["bri"]
        return original(address, body)

    r.rb._apply = apply  # type: ignore[method-assign]
    try:
        r.rb.advance(3.05)  # r1 fires at 3 s
        assert raced, "r1 did not fire"
        assert raced["stop"]["restore"]["8"] == "ok"
        held = raced["bri"]
        for _ in range(100):  # 10 s, more than three dwells
            r.rb.advance(0.1)
            assert r.rb.dump["lights"]["8"]["state"]["bri"] == held, (r.rb.now, r.rb.fired[raced["fired"]:])
        late = [(t, rid) for t, rid in r.rb.fired[raced["fired"]:] if rid in rules]
        assert late == [], f"stage rules fired after the stop: {late}"
        assert svc.sequences(r.w.bridge_id)[0]["running"] is False
    finally:
        r.rb._apply = original  # type: ignore[method-assign]
        svc.uninstall_sequence(r.w.bridge_id, receipt.receipt_id, "ace")
