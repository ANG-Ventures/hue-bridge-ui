"""Write-time import safety, independent of the historical real-cluster fixtures."""
from __future__ import annotations

import pytest

from hue_bridge_ui.core.address import Address, Class
from hue_bridge_ui.core.receipts import OpKind
from hue_bridge_ui.importer import flow
from tests._fixtures import DEV_BRIDGE
from hue_bridge_ui.writer.errors import WriteFailed
from hue_bridge_ui.writer.writer import Op, Plan
from tests.importer.conftest import IRig, MID_CLOSET


def test_import_fence_revoked_after_preflight(irig: IRig, monkeypatch: pytest.MonkeyPatch) -> None:
    iid, p = flow.propose_import(irig.be, DEV_BRIDGE, MID_CLOSET)
    rid = p.enabled[0]
    before = dict(irig.rb.dump["rules"][rid])
    plan = Plan(DEV_BRIDGE, "probe", (Op(OpKind.adopt, Address(Class.rules, rid), {"status": "disabled"}, import_id=iid),))
    def gate(*args: object) -> None:
        monkeypatch.delenv("HUE_BRIDGE_UI_IMPORT_BRIDGES", raising=False)
    with pytest.raises(WriteFailed, match="bridge_not_importable"):
        irig.w.execute(plan, principal="ace", gate=gate)
    assert irig.rb.dump["rules"][rid] == before


def test_stale_release_cannot_end_new_import_binding(irig: IRig) -> None:
    old, _ = flow.propose_import(irig.be, DEV_BRIDGE, MID_CLOSET)
    flow.start_trial(irig.be, DEV_BRIDGE, old)
    flow.restore(irig.be, DEV_BRIDGE, old)
    new, p = flow.propose_import(irig.be, DEV_BRIDGE, MID_CLOSET)
    flow.start_trial(irig.be, DEV_BRIDGE, new)
    rid = p.enabled[0]
    def gate(*args: object) -> None:
        pass
    plan = Plan(DEV_BRIDGE, "stale", (Op(OpKind.release, Address(Class.rules, rid), {"status": "enabled"}, import_id=old),))
    from hue_bridge_ui.writer.errors import WriteRefused
    rows = len(irig.w.store.all_rows())
    with pytest.raises(WriteRefused, match="release_import_mismatch"):  # preflight: refused before any plan opens
        irig.w.execute(plan, principal="ace", gate=gate)
    assert len(irig.w.store.all_rows()) == rows
    assert irig.rb.dump["rules"][rid]["status"] == "disabled"
    assert irig.w.store.adoption(DEV_BRIDGE, Class.rules, rid).adopt.import_id == new  # type: ignore[union-attr]
    flow.restore(irig.be, DEV_BRIDGE, new)


def test_stale_release_refused_at_write_time_too(irig: IRig, monkeypatch: pytest.MonkeyPatch) -> None:
    """The write-time recheck holds on its own: with the preflight bypassed, the stale release still never
    reaches the bridge."""
    old, _ = flow.propose_import(irig.be, DEV_BRIDGE, MID_CLOSET)
    flow.start_trial(irig.be, DEV_BRIDGE, old)
    flow.restore(irig.be, DEV_BRIDGE, old)
    new, p = flow.propose_import(irig.be, DEV_BRIDGE, MID_CLOSET)
    flow.start_trial(irig.be, DEV_BRIDGE, new)
    rid = p.enabled[0]
    plan = Plan(DEV_BRIDGE, "stale", (Op(OpKind.release, Address(Class.rules, rid), {"status": "enabled"}, import_id=old),))
    with monkeypatch.context() as m:
        m.setattr(irig.w, "_validate", lambda *a, **k: {})
        with pytest.raises(WriteFailed, match="release_import_mismatch"):
            irig.w.execute(plan, principal="ace")
    assert irig.rb.dump["rules"][rid]["status"] == "disabled"
    assert irig.w.store.adoption(DEV_BRIDGE, Class.rules, rid).adopt.import_id == new  # type: ignore[union-attr]
    flow.restore(irig.be, DEV_BRIDGE, new)


@pytest.mark.parametrize("seam", ["recovery", "readback", "lost_response"])
@pytest.mark.parametrize("field,value", [("owner", "someone-else"), ("name", "replacement rule")])
def test_adopt_recovery_never_claims_reused_foreign_id(irig: IRig, monkeypatch: pytest.MonkeyPatch,
                                                    seam: str, field: str, value: str) -> None:
    from hue_bridge_ui.bridge.client import BridgeError
    from hue_bridge_ui.core.receipts import OpOutcome
    iid, p = flow.propose_import(irig.be, DEV_BRIDGE, MID_CLOSET)
    rid = p.enabled[0]
    real = irig.w._pre_image
    calls = 0
    def replace_on_readback(addr: Address) -> object:
        nonlocal calls
        if addr.cls is Class.rules and addr.id == rid:
            calls += 1
            if calls == 2:
                irig.rb.dump["rules"][rid][field] = value
                if seam == "recovery":
                    raise BridgeError("readback lost after id reuse")
        return real(addr)
    monkeypatch.setattr(irig.w, "_pre_image", replace_on_readback)
    if seam == "lost_response":
        send = irig.w._session.send
        def lose_response(method: str, path: str, body: object = None) -> object:
            send(method, path, body)  # type: ignore[arg-type]
            raise BridgeError("response lost")
        monkeypatch.setattr(irig.w._session, "send", lose_response)
    plan = Plan(DEV_BRIDGE, "probe", (Op(OpKind.adopt, Address(Class.rules, rid), {"status": "disabled"}, import_id=iid),))
    if seam == "recovery":
        with pytest.raises(WriteFailed, match="unsettled"):
            irig.w.execute(plan, principal="ace")
        monkeypatch.setattr(irig.w, "_pre_image", real)
        recovered = irig.w._reconcile()
        assert recovered and recovered[0].ops[0].outcome is OpOutcome.unknown
    else:
        from hue_bridge_ui.writer.errors import WriteUnverified
        with pytest.raises((WriteFailed, WriteUnverified)):
            irig.w.execute(plan, principal="ace")
    assert irig.w.store.adoption(DEV_BRIDGE, Class.rules, rid) is None
