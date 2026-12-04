"""Offline mirror of the live import canary cluster (tests/e2e/test_p4d_import.py), on the TLS RuleBridge.

The live selection is scarce (one Middle lock); this proves before it runs that the exact canary shape passes
the hardened preview closure on Middle's measured structure around test light 8: one canary LightGroup holding only
light 8 (the trigger), one canary CLIPGenericStatus (the action target), one enabled rule, a bundle linking that rule.

Two live refusals shaped it. First: a bridge refuses an empty LightGroup (type 5 on /groups/lights). Second:
the rig test group 82 is a trigger of Middle's real enabled rule 3 (and 6, 7), so a cluster triggering on it is
`outside_rule:same_trigger:3`. RULE3 is that rule's stand-in here, so the mirror refuses what Middle refuses.
A CLIPSwitch/CLIPPresence canary is refused by the simulator (outside its subset / never fired by the alphabet),
and the API cannot create a ZLLSwitch.
"""

from __future__ import annotations

from typing import Any

import pytest

from hue_bridge_ui.core.address import Class
from hue_bridge_ui.importer import flow
from hue_bridge_ui.importer.decompile import ImportUnsupported
from tests._fixtures import DEV_BRIDGE
from tests.importer.conftest import IRig

TARGET, RULE, BUNDLE = "300", "300", "30000"
TRIGGER = "301"  # the canary group: only test light 8; no outside rule reads it
TEST_GROUP, RULE3 = "82", "903"  # Middle's test group, and a stand-in for its real rule 3 that triggers on it


def _plant(irig: IRig, trigger: str = TRIGGER) -> None:
    d = irig.rb.dump
    owner = d["rules"]["97"]["owner"]  # the rig's foreign key: the canary stands in for an iConnectHue owner
    for gid in (TEST_GROUP, TRIGGER):
        d["groups"][gid] = {**d["groups"].get(gid, {}), "name": f"group {gid}", "type": "LightGroup",
                            "lights": ["8"], "action": {"on": False}, "state": {"all_on": False, "any_on": False}}
    d["rules"][RULE3] = {"name": "XFDSns50RstState1002", "owner": owner, "status": "enabled", "recycle": False,
                         "conditions": [{"address": f"/groups/{TEST_GROUP}/state/any_on", "operator": "eq",
                                         "value": "false"},
                                        {"address": f"/groups/{TEST_GROUP}/state/any_on", "operator": "dx"}],
                         "actions": [{"address": "/sensors/65/state", "method": "PUT", "body": {"status": 0}}]}
    d["sensors"][TARGET] = {"name": "p4d target", "type": "CLIPGenericStatus", "modelid": "HueBridgeUICanary",
                            "manufacturername": "hue_bridge_ui", "swversion": "1.0", "uniqueid": "hue-bridge-ui-cn-p4d",
                            "recycle": False, "state": {"status": 0, "lastupdated": "none"},
                            "config": {"on": True, "reachable": True}}
    d["rules"][RULE] = {"name": "p4d original", "owner": owner, "status": "enabled", "recycle": False,
                        "conditions": [{"address": f"/groups/{trigger}/state/any_on", "operator": "eq",
                                        "value": "true"},
                                       {"address": f"/groups/{trigger}/state/any_on", "operator": "dx"}],
                        "actions": [{"address": f"/sensors/{TARGET}/state", "method": "PUT", "body": {"status": 1}}]}
    d["resourcelinks"][BUNDLE] = {"name": "p4d cluster", "description": "Resources of p4d canary", "classid": 10011,
                                  "type": "Link", "owner": owner, "recycle": False,
                                  "links": [f"/rules/{RULE}"]}
    d["_capabilities"]["rules"]["total"] += 2


def _status(irig: IRig) -> Any:
    return irig.rb.dump["rules"][RULE]["status"]


def test_trigger_on_middles_test_group_is_refused(irig: IRig) -> None:
    """The live refusal's shape: Middle's rule 3 already triggers on group 82."""
    _plant(irig, trigger=TEST_GROUP)
    with pytest.raises(ImportUnsupported, match=f"outside_rule:same_trigger:{RULE3}"):
        flow.propose_import(irig.be, DEV_BRIDGE, BUNDLE)


def test_live_canary_shape_trial_restore_keep(irig: IRig) -> None:
    _plant(irig)
    before = irig.structure()
    iid, p = flow.propose_import(irig.be, DEV_BRIDGE, BUNDLE)
    assert sorted(p.fingerprints) == [f"/resourcelinks/{BUNDLE}", f"/rules/{RULE}"]  # nothing outside the canary
    flow.start_trial(irig.be, DEV_BRIDGE, iid)
    assert _status(irig) == "disabled"
    flow.restore(irig.be, DEV_BRIDGE, iid)
    assert _status(irig) == "enabled" and irig.w.store.adopted_rows() == []
    after = irig.structure()
    assert set(after["rules"]) == set(before["rules"])
    iid, _ = flow.propose_import(irig.be, DEV_BRIDGE, BUNDLE)
    receipt = flow.start_trial(irig.be, DEV_BRIDGE, iid)
    irig.rb.dump["lights"]["8"]["state"]["on"] = False
    irig.rb._group_state(TRIGGER)
    irig.rb.ext_group(TRIGGER, {"on": True})  # the outside flip (live: light 8 via the writer) that fires ours
    flow.keep(irig.be, DEV_BRIDGE, iid)
    assert flow._ours_fired(irig.be.view(DEV_BRIDGE), receipt) > 0
    rows = flow.retire_rows(irig.be, DEV_BRIDGE, iid)
    assert {r.address.id for r in rows if r.address.cls is Class.rules} == {RULE}
