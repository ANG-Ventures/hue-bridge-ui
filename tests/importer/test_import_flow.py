"""Offline import lifecycle on the Middle baseline's
"Mid Closet Dimmer" cluster: propose -> trial (adopt + disable + install, one plan) -> Restore / Keep."""

from __future__ import annotations

import json

import pytest

from hue_bridge_ui.core.address import Address, Class
from hue_bridge_ui.core.ownership import Ownership, classify
from hue_bridge_ui.importer import flow
from tests._fixtures import DEV_BRIDGE
from hue_bridge_ui.writer.errors import WriteRefused
from tests.importer.conftest import MID_CLOSET, MID_SWITCH, IRig


def _enabled(rig: IRig, ids: list[str]) -> dict[str, str]:
    return {r: rig.rb.dump["rules"][r]["status"] for r in ids}


def test_trial_then_restore_is_byte_equal(irig: IRig) -> None:
    before = irig.structure()
    iid, p = flow.propose_import(irig.be, DEV_BRIDGE, MID_CLOSET)
    assert p.diffed and p.compiled_rules == 4 and p.original_rules == 17
    r = flow.start_trial(irig.be, DEV_BRIDGE, iid)
    st = _enabled(irig, list(p.read.cluster.rules))
    assert set(st.values()) == {"disabled"}, st  # every original disabled during the trial
    ours = [o.addr.id for o in r.ops if o.kind.value == "create" and o.addr.cls is Class.rules]
    assert len(ours) == 4
    ctx = irig.be.view(DEV_BRIDGE).ctx()
    for key in p.fingerprints:
        a = Address(Class(key.split("/")[1]), key.split("/")[2])
        assert classify(irig.be.view(DEV_BRIDGE).get(a), ctx).ownership is Ownership.adopted, key  # type: ignore[arg-type]
    flow.restore(irig.be, DEV_BRIDGE, iid)
    after = irig.structure()
    for cls in ("rules", "sensors", "scenes", "resourcelinks"):
        for rid, body in before[cls].items():
            got = {k: v for k, v in after[cls][rid].items() if k not in ("lasttriggered", "timestriggered", "state")}
            want = {k: v for k, v in body.items() if k not in ("lasttriggered", "timestriggered", "state")}
            assert got == want, (cls, rid)
        assert set(after[cls]) == set(before[cls]), cls  # ours gone, nothing foreign deleted
    assert irig.w.store.adopted_rows() == []
    assert irig.w.store.import_record(iid)[1] == "restored"  # type: ignore[index]


def test_ours_fire_during_the_trial_and_keep_needs_a_fire(irig: IRig) -> None:
    iid, _ = flow.propose_import(irig.be, DEV_BRIDGE, MID_CLOSET)
    flow.start_trial(irig.be, DEV_BRIDGE, iid)
    with pytest.raises(WriteRefused) as e:
        flow.keep(irig.be, DEV_BRIDGE, iid)
    assert e.value.reason == "keep_before_ours_fired"
    with pytest.raises(WriteRefused) as e2:
        flow.retire_rows(irig.be, DEV_BRIDGE, iid)  # Retire while the trial is open
    assert e2.value.reason == "retire_needs_kept"
    for lid in irig.rb.dump["groups"]["91"]["lights"]:
        irig.rb.dump["lights"][lid]["state"]["on"] = True
    irig.rb._group_state("91")
    irig.rb.ext_set(MID_SWITCH, {"buttonevent": 2000})  # button 2 press: ours dims up
    flow.keep(irig.be, DEV_BRIDGE, iid)
    rows = flow.retire_rows(irig.be, DEV_BRIDGE, iid)
    got = {f"/{r.address.cls.value}/{r.address.id}" for r in rows}
    assert {"/resourcelinks/" + MID_CLOSET, "/sensors/64", "/sensors/65"} <= got
    assert not any(k.startswith("/scenes/") for k in got)  # never an adopted scene
    assert len([k for k in got if k.startswith("/rules/")]) == 17
    assert flow.kept_addresses(irig.be)(DEV_BRIDGE) == {r.address for r in rows}  # the 4C door's `kept` hook


def test_adopted_drift_on_a_foreign_re_enable(irig: IRig) -> None:
    iid, p = flow.propose_import(irig.be, DEV_BRIDGE, MID_CLOSET)
    flow.start_trial(irig.be, DEV_BRIDGE, iid)
    rid = p.enabled[0]
    irig.rb.dump["rules"][rid]["status"] = "enabled"  # iConnectHue re-enables one of its rules
    found = flow.check_imports(irig.be, DEV_BRIDGE, lambda k, b, d: irig.alerts.append((k, b, d)))
    assert ("adopted_drift", f"/rules/{rid}: adopted_drift: status") in found
    with pytest.raises(WriteRefused) as e:
        flow.restore(irig.be, DEV_BRIDGE, iid)
    assert e.value.reason == "preflight_diverged"
    flow.restore(irig.be, DEV_BRIDGE, iid, force=True)  # status only
    assert {r: irig.rb.dump["rules"][r]["status"] for r in p.enabled} == dict.fromkeys(p.enabled, "enabled")


def test_switch_unbound_when_ours_are_gone(irig: IRig) -> None:
    iid, _ = flow.propose_import(irig.be, DEV_BRIDGE, MID_CLOSET)
    r = flow.start_trial(irig.be, DEV_BRIDGE, iid)
    assert flow.check_imports(irig.be, DEV_BRIDGE, lambda *a: None) == []
    for o in r.ops:
        if o.kind.value == "create" and o.addr.cls is Class.rules:
            irig.rb.dump["rules"].pop(o.addr.id)  # someone deleted ours
    found = flow.check_imports(irig.be, DEV_BRIDGE, lambda *a: None)
    assert any(k == "switch_unbound" and f"/sensors/{MID_SWITCH}" in d for k, d in found), found


def test_fingerprint_change_between_diff_and_trial_refuses(irig: IRig) -> None:
    before = json.dumps(irig.structure(), sort_keys=True)
    iid, p = flow.propose_import(irig.be, DEV_BRIDGE, MID_CLOSET)
    irig.rb.dump["rules"][p.enabled[0]]["name"] = "edited by iConnectHue"
    with pytest.raises(WriteRefused) as e:
        flow.start_trial(irig.be, DEV_BRIDGE, iid)
    assert e.value.reason == "import_changed_since_diff"
    irig.rb.dump["rules"][p.enabled[0]]["name"] = json.loads(before)["rules"][p.enabled[0]]["name"]
    assert json.dumps(irig.structure(), sort_keys=True) == before  # nothing written
