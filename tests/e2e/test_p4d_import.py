"""Import: the canary-only lifecycle under the supervised Middle coordinator.

Every original is nonce-owned by CanaryPlanter; no real switch or iConnectHue bundle is selected. The trigger is a
canary LightGroup holding only test light 8, flipped through the writer; light 8's pre-state is restored on exit.
The import fence is scoped to this pytest process and restored in finally. Retirement stays closed.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

import pytest

from hue_bridge_ui.backend.hue_v1_rules import HueV1RulesBackend
from hue_bridge_ui.cleanup import Door, Fences
from hue_bridge_ui.core.address import Class
from hue_bridge_ui.core.receipts import OpKind
from hue_bridge_ui.importer import flow
from hue_bridge_ui.writer.errors import WriteRefused
from tests.e2e.conftest import LiveRig
from tests.harness.canary import CanaryPlanter
from tests.harness.coordinator import require_owner, save
from tests.harness.p4c_recovery import normalise
from tests.harness.snapshot import snapshot



def withhold_if_adopted(w: Any, cp: Any) -> None:
    """Never let the planter's exit delete an original that is still adopted (or the trigger it reads): withhold ALL
    in-memory cleanup; the fsynced ledger keeps every row for coordinator recovery."""
    if w.store.adopted_rows():
        cp.rows.clear()
        raise RuntimeError("p4d teardown left adoptions; planter cleanup withheld for recovery")


def test_import_canary(p2: LiveRig, monkeypatch: pytest.MonkeyPatch) -> None:
    if p2.tier != "live":
        pytest.skip("coordinator live canary only; offline lifecycle has a TLS RuleBridge")
    directory = require_owner(p2.ip, p2.bridge_id)
    assert directory is not None and p2.proxy is not None
    assert p2.w.reader.get_class("groups/82")["lights"] == ["8"], "test group must contain only test light"
    before = normalise(snapshot(p2.w.reader))
    save(directory / "bridge-before.json", before)
    ledger = p2.tmp / "p4d-canary.jsonl"
    p2.proxy.journal = p2.tmp / "journal" / "j.jsonl"
    raw = p2.canary_key.read_text().strip()
    p2.w.reader.learn_aliases([raw])
    p2.proxy.reader.learn_aliases([raw])
    monkeypatch.setenv("HUE_BRIDGE_UI_IMPORT_BRIDGES", p2.bridge_id)
    monkeypatch.setenv("HUE_BRIDGE_UI_IMPORT_OWNER_LABELS", "canary")
    # Neither production environment nor the foreign-delete fence is armed by this test.
    be = HueV1RulesBackend({p2.bridge_id: p2.w})
    evidence: dict[str, Any] = {"pid": os.getpid(), "branches": []}
    with CanaryPlanter(p2.ip, p2.bridge_id, p2.canary_key, ca=p2.ca, port=p2.port, ledger=ledger) as cp:
        # Shape proven offline first (tests/importer/test_canary_shape.py): the API cannot create a ZLLSwitch and the
        # simulator refuses a CLIPSwitch, so the canary rule triggers on a canary group's power (light 8 only) and
        # acts on a canary CLIPGenericStatus. Live refusals: an empty LightGroup is type 5; group 82 is
        # a trigger of Middle's real rule 3, so same_trigger:3. Only canary-ledgered resources are
        # adopted; light 8 is restored below.
        trigger = cp.create("groups", {"name": "p4d trigger", "type": "LightGroup", "lights": ["8"]})
        target = cp.create("sensors", {"name": "p4d target", "type": "CLIPGenericStatus", "modelid": "HueBridgeUICanary",
                                       "swversion": "1.0", "uniqueid": "hue-bridge-ui-cn-p4d", "manufacturername": "hue_bridge_ui",
                                       "recycle": False})
        rule = cp.create("rules", {"name": "p4d original", "status": "enabled", "recycle": False,
            "conditions": [{"address": f"/groups/{trigger}/state/any_on", "operator": "eq", "value": "true"},
                           {"address": f"/groups/{trigger}/state/any_on", "operator": "dx"}],
            "actions": [{"address": f"/sensors/{target}/state", "method": "PUT", "body": {"status": 1}}]})
        bundle = cp.create("resourcelinks", {"name": "p4d cluster", "description": "Resources of p4d canary",
            "classid": 10011, "type": "Link", "recycle": False, "links": [f"/rules/{rule}"]})
        p2.proxy.import_canary_check = lambda a: (a.cls.value, a.id) in cp.rows and cp._own(a.cls.value, a.id) is not None
        try:
            iid, proposal = flow.propose_import(be, p2.bridge_id, bundle)
            from hue_bridge_ui.core.address import parse
            assert all((a.cls.value, a.id) in cp.rows and cp._own(a.cls.value, a.id) is not None
                       for key in proposal.fingerprints if (a := parse(key)))
            receipt = flow.start_trial(be, p2.bridge_id, iid)
            assert p2.w.reader.get_class(f"rules/{rule}")["status"] == "disabled"
            flow.restore(be, p2.bridge_id, iid)
            assert p2.w.reader.get_class(f"rules/{rule}")["status"] == "enabled"
            evidence["branches"].append("restore")
            iid, proposal = flow.propose_import(be, p2.bridge_id, bundle)
            from hue_bridge_ui.core.address import parse
            assert all((a.cls.value, a.id) in cp.rows and cp._own(a.cls.value, a.id) is not None
                       for key in proposal.fingerprints if (a := parse(key)))
            receipt = flow.start_trial(be, p2.bridge_id, iid)
            # Actual writer restart over the same fsynced WAL/projection, not an in-memory replay.
            p2.w.close()
            from hue_bridge_ui.writer.writer import BridgeWriter
            p2.w = BridgeWriter.open(p2.ip, p2.bridge_id, p2.web_key,
                journal=p2.tmp / "journal" / "j.jsonl", db=p2.tmp / "state.db",
                allowlist=p2.w.allowlist, ca_path=p2.ca, port=p2.port,
                salt=Path(os.environ["HUE_BRIDGE_UI_TOKEN_SALT_FILE"]).read_bytes().strip()
                     if os.environ.get("HUE_BRIDGE_UI_TOKEN_SALT_FILE") else b"",
                write_via=("127.0.0.1", p2.proxy_port, p2.proxy_ca))
            p2.w.reader.learn_aliases([raw])
            be = HueV1RulesBackend({p2.bridge_id: p2.w})
            assert p2.w.store.import_record(iid)[1] == "trial"
            evidence["restart_recovered"] = True
            # on the live bridge: with the import fence closed, a status write to the adopted
            # original refuses at write time; with it open, the modify projects into the binding and its revert
            # (our own change, not drift) restores the trial's disabled status
            from hue_bridge_ui.core.address import Address as _A
            from hue_bridge_ui.writer.errors import WriteFailed
            from hue_bridge_ui.writer.writer import Op as _Op, Plan as _Plan
            enable = _Plan(p2.bridge_id, "p4d:status", (_Op(OpKind.modify, _A(Class.rules, rule), {"status": "enabled"},
                                                            expect_tag=None),))
            monkeypatch.setenv("HUE_BRIDGE_UI_IMPORT_BRIDGES", "")
            with pytest.raises(WriteFailed, match="bridge_not_importable"):
                p2.w.execute(enable, principal="ace")
            monkeypatch.setenv("HUE_BRIDGE_UI_IMPORT_BRIDGES", p2.bridge_id)
            assert p2.w.reader.get_class(f"rules/{rule}")["status"] == "disabled"
            evidence["fence_refused_status_modify"] = True
            m = p2.w.execute(enable, principal="ace")
            held = p2.w.store.adoption(p2.bridge_id, Class.rules, rule)
            assert held is not None and held.adopt is not None and held.adopt.written_status == "enabled"
            p2.w.revert(m.receipt_id, principal="ace")
            assert p2.w.reader.get_class(f"rules/{rule}")["status"] == "disabled"
            evidence["status_modify_reverted"] = True
            with pytest.raises(WriteRefused, match="keep_before_ours_fired"):
                flow.keep(be, p2.bridge_id, iid)
            # the outside flip that fires ours: light 8 off -> on through the writer (an ace modify on the test light,
            # journaled; restore_on_exit puts its pre-state back)
            from hue_bridge_ui.core.address import Address
            from hue_bridge_ui.writer.writer import Op, Plan
            for on in (False, True):
                p2.w.execute(Plan(p2.bridge_id, "p4d:fire", (Op(OpKind.modify, Address(Class.lights, "8", ("state",)),
                                                                 {"on": on}, expect_tag=None),)), principal="ace")
                time.sleep(1.5)
            deadline = time.monotonic() + 10
            while True:
                try:
                    flow.keep(be, p2.bridge_id, iid)
                    break
                except WriteRefused as e:
                    if e.reason != "keep_before_ours_fired" or time.monotonic() >= deadline:
                        raise
                    time.sleep(0.2)
            live = be.view(p2.bridge_id)
            evidence["fires"] = flow._ours_fired(live, receipt)
            assert evidence["fires"] > 0
            rows = flow.retire_rows(be, p2.bridge_id, iid)
            assert {r.address.id for r in rows if r.address.cls is Class.rules} == {rule}
            door = Door({p2.bridge_id: p2.w}, lambda _: "Middle Bridge", p2.tmp / "p4d-lists",
                        fences=Fences(lambda: {}), kept=flow.kept_addresses(be))
            listed = door.dry_run(p2.bridge_id, principal="ace")
            # Fence refusal is tested before any foreign DELETE, even for a kept canary.
            from hue_bridge_ui.core.cleanup import confirmation, digest
            from hue_bridge_ui.cleanup import row_key
            selected = [r for r in listed.rows if r.id == rule and r.cls is Class.rules]
            chosen = [row_key(r) for r in selected]
            assert chosen
            with pytest.raises(WriteRefused):
                door.execute(listed.list_id, chosen, digest(selected), confirmation("Middle Bridge", digest(selected)), "ace")
            evidence["branches"].append("keep")
            evidence["retirement_refused"] = True
        finally:
            # A kept trial is one-way at the product API; the rig tears down its receipt, not a real import.
            # Only a receipt whose OWN import still holds the binding (the Restored trial's
            # receipt matched on the address while the kept trial held it, raised nothing_to_revert, and the planter
            # exit then deleted adopted originals).
            try:
                for rid, _, _ in reversed(p2.w.store.all_rows()):
                    r = p2.w.store.get(rid)
                    iid_r = None if r is None else r.source_snapshot.get("import_id")
                    if r is not None and iid_r and not r.source_snapshot.get("reverts"):
                        held = [p2.w.store.adoption(p2.bridge_id, o.addr.cls, o.addr.id)
                                for o in r.ops if o.kind is OpKind.adopt]
                        if any(h is not None and h.adopt is not None and h.adopt.import_id == iid_r for h in held):
                            p2.w.revert(rid, principal="ace", force=True, confirm=f"force {rid}")
            finally:
                # nested: a revert that RAISES still withholds the planter's cleanup
                withhold_if_adopted(p2.w, cp)
    # Restore the dedicated test light before the whole-bridge structural equality check.
    from tests.e2e.conftest import PRE_STATE, restore_on_exit
    restore_on_exit(p2.w, json.loads((p2.tmp / PRE_STATE).read_text())["state"])
    assert not p2.proxy.unexplained()
    assert normalise(snapshot(p2.w.reader)) == before
    evidence.update(run=directory.name, tier="live", selection="p4d_import", restored=True,
                    green=True, unexplained=0, normaliser_version=3)
    save(directory / "p4d-evidence.json", evidence)
    save(Path(os.environ["HUE_BRIDGE_UI_RIG_COMPLETION_RECORD"]), evidence)
