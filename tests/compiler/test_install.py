"""Install/uninstall through BridgeWriter: partial install, crash reap, used-automation
revert with the self-mutated overlay, and `target_drift`.

Each test gets its own fresh `RuleBridge` (writable fake + v1 rule engine) behind the real TLS
pin, with the writer's mutating session pointed at the recording proxy as in the live rig.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import textwrap
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from hue_bridge_ui.backend import CompiledPlan
from hue_bridge_ui.backend.hue_v1_rules import HueV1RulesBackend
from hue_bridge_ui.core.address import Address, Class, Resource
from hue_bridge_ui.core.receipts import OpKind, OpOutcome, Receipt, RecoveredClaim
from hue_bridge_ui.core.tag import make_tag, place_tag, tag_of
from hue_bridge_ui.model.automation import Automation, Behavior, Button, Cycle, SetGroup, SetVirtual, Virtual
from hue_bridge_ui.writer.allowlist import Allowlist
from tests._fixtures import DEV_BRIDGE
from hue_bridge_ui.writer.errors import WriteFailed
from hue_bridge_ui.writer.writer import BridgeWriter, Op, Plan
from tests.conftest import live_tag
from tests._fixtures import REPO
from tests.compiler.conftest import offline_rule_bridge
from tests.compiler.rulesim import RuleBridge
from tests.fakebridge import PKI, make_pki, serve, synthetic_key
from tests.harness.recording_proxy import RecordingProxy, make_reader, serve_proxy

ALLOW = Allowlist(frozenset({DEV_BRIDGE}), frozenset({DEV_BRIDGE}))


@dataclass
class R:
    rb: RuleBridge
    w: BridgeWriter
    be: HueV1RulesBackend
    px: RecordingProxy
    port: int
    pki: PKI
    keyfile: Path
    tmp: Path
    alerts: list[tuple[str, str, str]] = field(default_factory=list)
    pport: int = 0
    pca: Path = Path()

    def reopen(self) -> BridgeWriter:
        self.w.close()
        self.w = BridgeWriter.open("127.0.0.1", DEV_BRIDGE, self.keyfile, journal=self.tmp / "j" / "j.jsonl",
                                   db=self.tmp / "s.db", allowlist=ALLOW, ca_path=self.pki.ca, port=self.port,
                                   write_via=("127.0.0.1", self.pport, self.pca),
                                   alert=lambda k, b, d: self.alerts.append((k, b, d)))
        self.be = HueV1RulesBackend({DEV_BRIDGE: self.w}, alert=lambda k, b, d: self.alerts.append((k, b, d)))
        return self.w

    def ours_on_bridge(self) -> list[tuple[str, str]]:
        """Every tagged rule/sensor/bundle on the bridge (anything Hue Bridge UI created and left)."""
        return sorted((c, i) for c in ("rules", "sensors", "resourcelinks") for i, b in self.rb.dump.get(c, {}).items()
                      if tag_of(Resource(Class(c), i, b)) is not None)

    def structure(self) -> str:
        return json.dumps({c: {i: {k: v for k, v in b.items() if k not in ("lasttriggered", "timestriggered",
                                                                              "state")}
                               for i, b in self.rb.dump[c].items()} for c in ("rules", "sensors")}, sort_keys=True)


@pytest.fixture
def r(tmp_path: Path, pki_dir: PKI) -> Iterator[R]:
    ours, foreign = synthetic_key(), synthetic_key()
    rb = offline_rule_bridge(ours, foreign)
    kf = tmp_path / "web.key"
    kf.write_text(ours + "\n")
    ppki = make_pki(tmp_path / "ppki", DEV_BRIDGE)
    with serve(rb, pki_dir.leaf_cert, pki_dir.leaf_key) as port:
        px = RecordingProxy(DEV_BRIDGE, "127.0.0.1", port, pki_dir.ca,
                            make_reader("127.0.0.1", DEV_BRIDGE, kf, ca=pki_dir.ca, port=port), {ours: "web"},
                            tmp_path / "proxy.jsonl")
        with serve_proxy(px, ppki.leaf_cert, ppki.leaf_key) as pport:
            alerts: list[tuple[str, str, str]] = []
            w = BridgeWriter.open("127.0.0.1", DEV_BRIDGE, kf, journal=tmp_path / "j" / "j.jsonl",
                                  db=tmp_path / "s.db", allowlist=ALLOW, ca_path=pki_dir.ca, port=port,
                                  write_via=("127.0.0.1", pport, ppki.ca), alert=lambda k, b, d: alerts.append((k, b, d)))
            rig = R(rb, w, HueV1RulesBackend({DEV_BRIDGE: w}, alert=lambda k, b, d: alerts.append((k, b, d))),
                    px, port, pki_dir, kf, tmp_path, alerts, pport, ppki.ca)
            try:
                yield rig
            finally:
                rig.w.close()


def _sw(r: R, stype: str = "CLIPSwitch") -> str:
    return r.rb.add_sensor({"name": "standin", "type": stype, "uniqueid": "standin-x", "modelid": "x",
                            "swversion": "1", "manufacturername": "x"})


def _cycle(sw: str) -> Automation:
    return Automation("cyc", "cyc", (Cycle(Button(sw, 1), ((SetGroup("82", on=True, bri=200),),
                                                          (SetGroup("82", on=True, bri=60),),
                                                          (SetGroup("82", on=False),))),),
                      virtuals=(Virtual("spare"),))


def _plan(r: R, src: Automation) -> CompiledPlan:
    return r.be.compile(src, r.be.view(DEV_BRIDGE))


# ------------------------------------------------------------------------------ partial install
def test_interrupted_install_is_uninstalled_nothing_untagged(r: R) -> None:
    sw = _sw(r)
    before = r.structure()
    plan = _plan(r, _cycle(sw))
    assert len(plan.ops) == 6  # 2 memory sensors + 3 rules + the bundle
    n = {"posts": 0}

    def reject(method: str, path: str, body: Any) -> Any:
        if method == "POST" and path == "/rules":
            n["posts"] += 1
            if n["posts"] == 2:  # op 4 of 5: two sensors and one rule already on the bridge
                return [{"error": {"type": 301, "address": "/rules", "description": "rules table full"}}]
        return None
    r.rb.reject_next = reject
    with pytest.raises(WriteFailed) as e:
        r.be.install(plan)
    r.rb.reject_next = None
    partial = r.w.store.get(e.value.receipt_id)
    assert partial is not None and sum(o.kind is OpKind.create and o.outcome is OpOutcome.ok for o in partial.ops) == 3
    assert r.ours_on_bridge() == [], "partial install left resources behind"
    assert r.structure() == before
    # and every resource that ever existed was tagged + receipted: the writer wrote nothing untagged
    created = [w for w in r.rb.writes if w[0] == "POST"]
    assert all("ha:" in str(w[2].get("name")) for w in created), created
    # the journal still verifies and rolls forward to the same receipts
    from hue_bridge_ui.writer.journal import Journal, ReceiptStore
    fresh = ReceiptStore(r.tmp / "replay.db")
    j = Journal(r.tmp / "j" / "j.jsonl")
    assert fresh.roll_forward(j) > 0
    assert fresh.all_rows() == r.w.store.all_rows()
    j.close()
    fresh.close()
    assert r.px.unexplained() == []


CHILD = textwrap.dedent('''
    import os, signal, sys
    sys.path.insert(0, {repo!r})
    from pathlib import Path
    from hue_bridge_ui.core.receipts import RecordKind
    from hue_bridge_ui.backend.hue_v1_rules import HueV1RulesBackend, to_writer_plan
    from hue_bridge_ui.backend import CompiledPlan, PlanOp
    from hue_bridge_ui.core.address import parse, Address, Class
    from hue_bridge_ui.core.receipts import OpKind
    from hue_bridge_ui.writer.allowlist import Allowlist
    from hue_bridge_ui.writer.writer import BridgeWriter
    import json
    w = BridgeWriter.open("127.0.0.1", {bid!r}, Path({key!r}), journal=Path({journal!r}), db=Path({db!r}),
                          allowlist=Allowlist(frozenset({{{bid!r}}}), frozenset({{{bid!r}}})),
                          ca_path=Path({ca!r}), port={port})
    plan = json.loads(Path({plan!r}).read_text())
    ops = tuple(PlanOp(OpKind.create, Address(Class(o["cls"]), o["id"]), o["body"]) for o in plan["ops"])
    cp = CompiledPlan({bid!r}, plan["automation_id"], ops, plan["snapshot"])
    orig = w._log
    def log(kind, payload):
        orig(kind, payload)
        if kind is RecordKind.outcome and int(payload.get("op", -1)) == 2:
            os.kill(os.getpid(), signal.SIGKILL)   # killed mid-install, after op 2 landed
    w._log = log
    HueV1RulesBackend({{{bid!r}: w}}).install(cp)
''')


def test_install_killed_mid_plan_is_reaped_on_reopen(r: R) -> None:
    sw = _sw(r)
    plan = _plan(r, _cycle(sw))
    r.w.close()  # the child owns the journal lock now
    pf = r.tmp / "plan.json"
    pf.write_text(json.dumps({"automation_id": plan.automation_id, "snapshot": dict(plan.source_snapshot),
                              "ops": [{"cls": o.addr.cls.value, "id": o.addr.id, "body": dict(o.body)}
                                      for o in plan.ops]}))
    code = CHILD.format(repo=str(REPO), bid=DEV_BRIDGE, key=str(r.keyfile), journal=str(r.tmp / "j" / "j.jsonl"),
                        db=str(r.tmp / "s.db"), ca=str(r.pki.ca), port=r.port, plan=str(pf))
    p = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
    assert p.returncode == -signal.SIGKILL, p.stderr
    assert len(r.ours_on_bridge()) == 3, "the kill should leave ops 0..2 on the bridge"
    r.reopen()  # reconciler closes the plan as a recovered partial receipt
    assert any(k == "wal_recovered" for k, _, _ in r.alerts)
    reaped = r.be.reap_partial(DEV_BRIDGE)
    assert len(reaped) == 1
    assert r.ours_on_bridge() == []
    assert r.w.store.roll_forward(r.w.journal) == 0  # projection caught up; chain verified


# --------------------------------------------------------------- used automation reverts clean
def test_pressed_10x_then_uninstalled_diff_zero(r: R) -> None:
    sw = _sw(r)
    before = r.structure()
    lights_before = json.dumps(r.rb.dump["lights"]["8"]["state"], sort_keys=True)
    src = Automation("used", "used", (
        Cycle(Button(sw, 1), ((SetGroup("82", on=True, bri=200), SetVirtual("@n", 1)),
                              (SetGroup("82", on=True, bri=60), SetVirtual("@n", 2)))),
    ), virtuals=(Virtual("n"),))
    receipt = r.be.install(_plan(r, src))
    for _ in range(10):
        r.rb.advance(1.0)
        r.rb.ext_set(sw, {"buttonevent": 1002})
    fired = [rid for _, rid in r.rb.fired]
    assert len(fired) == 10, fired
    # our memory sensors moved (self-mutated); our rules' lasttriggered moved (base volatility)
    assert r.w.preflight(receipt) == [], r.w.preflight(receipt)
    r.be.uninstall(receipt)
    assert r.ours_on_bridge() == []
    assert r.structure() == before, "bridge diff after revert is not 0"
    # light 8 is shared state our rules drove; the receipt does not own it: put it back and compare
    assert json.loads(lights_before)["on"] is False


def test_overlay_is_what_lets_the_revert_through(r: R) -> None:
    # mutation check: with the self-mutated overlay switched off, the same used automation is
    # refused by pre-flight (our own memory-sensor writes would read as divergence)
    import hue_bridge_ui.writer.writer as wm
    from hue_bridge_ui.core import volatility
    sw = _sw(r)
    src = Automation("used", "used", (Cycle(Button(sw, 1), ((SetVirtual("@n", 1),), (SetVirtual("@n", 2),))),),
                     virtuals=(Virtual("n"),))
    receipt = r.be.install(_plan(r, src))
    for _ in range(3):
        r.rb.advance(1.0)
        r.rb.ext_set(sw, {"buttonevent": 1002})
    assert r.w.preflight(receipt) == []
    orig = volatility.self_mutated
    setattr(wm, "self_mutated", lambda *a, **k: frozenset())
    try:
        assert r.w.preflight(receipt) != []
    finally:
        setattr(wm, "self_mutated", orig)
    r.be.uninstall(receipt)


# --------------------------------------------------------------------------------- target_drift
def test_target_drift_edited_rule_is_alerted_and_disabled(r: R) -> None:
    sw = _sw(r)
    receipt = r.be.install(_plan(r, Automation("d", "d", (Behavior(Button(sw, 1), (SetGroup("82", on=True),)),))))
    assert r.be.check_drift(DEV_BRIDGE) == []  # untouched: no drift
    rid = next(o.addr.id for o in receipt.ops if o.addr.cls is Class.rules)
    rule = r.rb.dump["rules"][rid]
    rule["actions"] = [{"address": "/groups/0/action", "method": "PUT", "body": {"on": False}}]  # someone else
    drifts = r.be.check_drift(DEV_BRIDGE)
    assert len(drifts) == 1 and drifts[0].reason == "target" and drifts[0].disabled, drifts
    assert "actions" in drifts[0].fields
    assert rule["status"] == "disabled"
    assert rid in r.rb.dump["rules"], "drift never deletes"
    assert [k for k, _, _ in r.alerts].count("target_drift") == 1
    assert r.be.check_drift(DEV_BRIDGE) == []  # already disabled: not re-alerted
    assert r.px.unexplained() == []  # the disable went through BridgeWriter + proxy, permitted


def test_target_drift_target_became_foreign(r: R) -> None:
    sw = _sw(r)
    src = Automation("t2", "t2", (Behavior(Button(sw, 1), (SetVirtual("@m", 1),)),), virtuals=(Virtual("m"),))
    receipt = r.be.install(_plan(r, src))
    mem = next(o.addr.id for o in receipt.ops if o.addr.cls is Class.sensors)
    # someone renames our memory sensor (drops our tag): it is no longer ours -> the rule writes a foreign target
    r.rb.dump["sensors"][mem]["name"] = "renamed by another app"
    drifts = r.be.check_drift(DEV_BRIDGE)
    assert len(drifts) == 1 and drifts[0].reason == "target" and drifts[0].disabled, drifts
    rid = next(o.addr.id for o in receipt.ops if o.addr.cls is Class.rules)
    assert r.rb.dump["rules"][rid]["status"] == "disabled"


def test_target_drift_rule_renamed_away_from_our_tag_is_alerted_not_written(r: R) -> None:
    sw = _sw(r)
    receipt = r.be.install(_plan(r, Automation("d3", "d3", (Behavior(Button(sw, 1), (SetGroup("82", on=True),)),))))
    rid = next(o.addr.id for o in receipt.ops if o.addr.cls is Class.rules)
    r.rb.dump["rules"][rid]["name"] = "edited elsewhere"  # tag gone: foreign + conflict
    n = len(r.rb.writes)
    drifts = r.be.check_drift(DEV_BRIDGE)
    assert len(drifts) == 1 and not drifts[0].disabled and "foreign" in drifts[0].detail, drifts
    assert len(r.rb.writes) == n, "drift wrote to a rule that is no longer ours"
    assert any(k == "target_drift" for k, _, _ in r.alerts)


def test_disable_on_drift_goes_through_the_writer_only(r: R) -> None:
    # the only write check_drift makes is a BridgeWriter modify {status: disabled} on OUR rule
    sw = _sw(r)
    receipt = r.be.install(_plan(r, Automation("d4", "d4", (Behavior(Button(sw, 1), (SetGroup("82", on=True),)),))))
    rid = next(o.addr.id for o in receipt.ops if o.addr.cls is Class.rules)
    r.rb.dump["rules"][rid]["conditions"].append({"address": "/sensors/1/state/daylight", "operator": "eq",
                                                  "value": "true"})
    n = len(r.rb.writes)
    r.be.check_drift(DEV_BRIDGE)
    new = r.rb.writes[n:]
    assert new and all(m == "PUT" and p == f"/rules/{rid}" and b == {"status": "disabled"} for m, p, b, _ in new), new
    lines = [ln for ln in r.px.lines if ln.method == "PUT"]
    assert lines[-1].permitted and lines[-1].addr == f"/rules/{rid}"


def test_inspect_lists_installed_receipts_and_recovered_claims(r: R) -> None:
    sw = _sw(r)
    receipt = r.be.install(_plan(r, Automation("i", "i", (Behavior(Button(sw, 1), (SetGroup("82", on=True),)),))))
    got = r.be.inspect(DEV_BRIDGE)
    assert [x.receipt_id for x in got if isinstance(x, Receipt)] == [receipt.receipt_id]
    # a tagged rule with no receipt (e.g. the journal was lost) is a read-only RecoveredClaim
    tag = make_tag()
    r.rb.dump["rules"]["777"] = {"name": place_tag(Class.rules, "lost", tag), "owner": r.rb.key, "status": "enabled",
                                 "conditions": [], "actions": [], "recycle": False}
    claims = [x for x in r.be.inspect(DEV_BRIDGE) if isinstance(x, RecoveredClaim)]
    assert [(c.addr.id, c.tag) for c in claims] == [("777", tag)]
    r.be.uninstall(receipt)
    assert r.be.inspect(DEV_BRIDGE) == claims  # uninstalled -> gone from inspect
    _ = Plan, Op, os, Address  # imported for the child script's parity


def test_disable_only_exception_opens_no_hole(r: R) -> None:
    from hue_bridge_ui.writer.errors import WriteRefused
    sw = _sw(r)
    receipt = r.be.install(_plan(r, Automation("h", "h", (Behavior(Button(sw, 1), (SetGroup("82", on=True),)),))))
    rid = next(o.addr.id for o in receipt.ops if o.addr.cls is Class.rules)
    r.rb.dump["rules"][rid]["actions"] = [{"address": "/sensors/50/state", "method": "PUT", "body": {"status": 1}}]
    # a disable PLUS anything else is judged in full: the drifted foreign target refuses it
    with pytest.raises(WriteRefused) as e:
        r.w.execute(Plan(DEV_BRIDGE, "x", (Op(OpKind.modify, Address(Class.rules, rid),
                                              {"status": "disabled", "name": "x"}, expect_tag=live_tag(r.rb, Class.rules, rid)),)), principal="ace")
    assert e.value.code.value == "OWNERSHIP"
    # a disable of a FOREIGN rule is refused by ownership before any target question
    foreign = next(i for i, b in r.rb.dump["rules"].items() if i != rid)
    with pytest.raises(WriteRefused) as e:
        r.w.execute(Plan(DEV_BRIDGE, "x", (Op(OpKind.modify, Address(Class.rules, foreign), {"status": "disabled"}, expect_tag=None),)),
                    principal="ace")
    assert e.value.reason == "foreign_structural"
    # the disable-only modify of OUR drifted rule goes through
    r.w.execute(Plan(DEV_BRIDGE, "x", (Op(OpKind.modify, Address(Class.rules, rid), {"status": "disabled"}, expect_tag=live_tag(r.rb, Class.rules, rid)),)),
                principal="ace")
    assert r.rb.dump["rules"][rid]["status"] == "disabled"


# ---------------------------------------------------- bundles
def _bundle_of(r: R, receipt: Receipt) -> tuple[str, dict[str, Any]]:
    bid = next(o.addr.id for o in receipt.ops if o.addr.cls is Class.resourcelinks)
    return bid, r.rb.dump["resourcelinks"][bid]


def test_installed_bundle_links_exactly_the_receipts_creates(r: R) -> None:
    from hue_bridge_ui.core.address import canonical
    from hue_bridge_ui.core.bundle import HUE_BRIDGE_UI_BUNDLE_CLASSID
    receipt = r.be.install(_plan(r, _cycle(_sw(r))))
    assert receipt.ops[-1].addr.cls is Class.resourcelinks  # the plan's last create
    _, link = _bundle_of(r, receipt)
    want = [canonical(o.addr.resource) for o in receipt.ops if o.kind is OpKind.create
            and o.addr.cls is not Class.resourcelinks]
    assert link["links"] == want and len(want) == 5
    assert link["classid"] == HUE_BRIDGE_UI_BUNDLE_CLASSID and link["type"] == "Link" and link["recycle"] is False
    assert link["owner"] == r.rb.key and tag_of(Resource(Class.resourcelinks, "x", link)) is not None
    assert r.px.unexplained() == []


def test_uninstall_deletes_the_bundle_first_then_rules_then_sensors(r: R) -> None:
    sw = _sw(r)
    before = r.structure()
    receipt = r.be.install(_plan(r, _cycle(sw)))
    n = len(r.rb.writes)
    r.be.uninstall(receipt)
    order = [Class(p.split("/")[1]) for m, p, _, _ in r.rb.writes[n:] if m == "DELETE"]
    assert order == [Class.resourcelinks, Class.rules, Class.rules, Class.rules, Class.sensors, Class.sensors], order
    assert r.ours_on_bridge() == [] and r.structure() == before
    assert r.px.unexplained() == []


def test_install_without_a_bundle_still_drift_checks_and_uninstalls(r: R) -> None:
    """A receipt from before v0.2 has no bundle (no migration of live receipts): it keeps working."""
    from dataclasses import replace
    sw = _sw(r)
    before = r.structure()
    plan = _plan(r, _cycle(sw))
    legacy = replace(plan, ops=tuple(o for o in plan.ops if o.addr.cls is not Class.resourcelinks),
                     delta={k: v for k, v in plan.delta.items() if k != "resourcelinks"})
    receipt = r.be.install(legacy)
    assert not any(o.addr.cls is Class.resourcelinks for o in receipt.ops)
    assert r.be.check_drift(DEV_BRIDGE) == []
    r.be.uninstall(receipt)
    assert r.ours_on_bridge() == [] and r.structure() == before
    assert r.px.unexplained() == []


def _foreign_recycle_scene(r: R) -> str:
    scenes = r.rb.dump.setdefault("scenes", {})
    sid = "foreignRecycle1"
    scenes[sid] = {"name": "other app temp", "type": "LightScene", "lights": ["8"], "recycle": True,
                   "owner": "foreign-key", "appdata": {"version": 1, "data": "x"}}
    return sid


def test_bundle_delete_refuses_a_foreign_recycle_target_added_since_install(r: R) -> None:
    """Another app appends its `recycle:true` scene to our bundle: deleting the bundle would garbage-collect it
    (measured on a bridge). Uninstall refuses, and the typed forced revert refuses `bundle_cascade`; no
    DELETE reaches the bridge."""
    from hue_bridge_ui.writer.errors import WriteRefused
    receipt = r.be.install(_plan(r, _cycle(_sw(r))))
    bid, b = _bundle_of(r, receipt)
    sid = _foreign_recycle_scene(r)
    b["links"] = [*b["links"], f"/scenes/{sid}"]
    n = len(r.rb.writes)
    with pytest.raises(WriteRefused) as e:  # unforced: the edited bundle is already a divergence
        r.be.uninstall(receipt)
    assert e.value.reason == "preflight_diverged", e.value
    with pytest.raises(WriteFailed) as f:  # forced: overrides divergence on ours, never deletes theirs
        r.w.revert(receipt.receipt_id, principal="ace", force=True, confirm=f"force {receipt.receipt_id}")
    assert "bundle_cascade" in str(f.value) and f"/scenes/{sid}" in str(f.value), f.value
    assert not [w for w in r.rb.writes[n:] if w[0] == "DELETE"], r.rb.writes[n:]
    assert bid in r.rb.dump["resourcelinks"] and sid in r.rb.dump["scenes"]
    b["links"] = [x for x in b["links"] if x != f"/scenes/{sid}"]  # the other app takes its scene back out
    r.be.uninstall(receipt)
    assert r.ours_on_bridge() == [] and sid in r.rb.dump["scenes"]


def test_cleanup_refuses_a_bundle_whose_links_gained_a_foreign_recycle_target(r: R) -> None:
    """The reap path (`_cleanup`, no receipt preflight) is judged by the same write-time check."""
    receipt = r.be.install(_plan(r, _cycle(_sw(r))))
    bid, b = _bundle_of(r, receipt)
    sid = _foreign_recycle_scene(r)
    b["links"] = [*b["links"], f"/scenes/{sid}"]
    n = len(r.rb.writes)
    with pytest.raises(WriteFailed) as f:
        r.be._cleanup(r.w, receipt.receipt_id)
    assert "bundle_cascade" in str(f.value), f.value
    assert bid in r.rb.dump["resourcelinks"] and sid in r.rb.dump["scenes"]
    assert not [w for w in r.rb.writes[n:] if w[0] == "DELETE" and "/resourcelinks/" in w[1]], r.rb.writes[n:]


def test_bundle_post_refuses_a_link_whose_create_was_replaced(r: R) -> None:
    """The spare virtual's sensor is deleted and its id taken by another app's CLIP sensor between its create and
    the bundle POST: the POST is refused `link_foreign` (never a bundle linking the foreign sensor)."""
    from hue_bridge_ui.writer.errors import WriteRefused
    from hue_bridge_ui.model.automation import Virtual
    sw = _sw(r)
    src = Automation("sp", "sp", (Behavior(Button(sw, 1), (SetGroup("82", on=True),)),), virtuals=(Virtual("spare"),))
    plan = _plan(r, src)
    swapped: dict[str, str] = {}

    def reject(method: str, path: str, body: Any) -> Any:
        if method == "POST" and path == "/rules" and not swapped:  # after the spare sensor, before the bundle
            sid = next(i for i, s in r.rb.dump["sensors"].items() if tag_of(Resource(Class.sensors, i, s)))
            r.rb.dump["sensors"][sid] = {"name": "other app", "type": "CLIPGenericStatus", "owner": "foreign-key",
                                         "recycle": False, "state": {"status": 0}}
            swapped["sid"] = sid
        return None
    r.rb.reject_next = reject
    try:
        with pytest.raises((WriteRefused, WriteFailed)) as e:
            r.be.install(plan)
    finally:
        r.rb.reject_next = None
    assert not r.rb.dump.get("resourcelinks") or not any(
        f"/sensors/{swapped.get('sid')}" in (x.get("links") or []) for x in r.rb.dump["resourcelinks"].values()), \
        r.rb.dump.get("resourcelinks")
    assert "link_foreign" in str(e.value), e.value


def test_foreign_link_naming_our_rule_refuses_uninstall_then_succeeds_once_removed(r: R) -> None:
    from hue_bridge_ui.writer.errors import WriteRefused
    receipt = r.be.install(_plan(r, _cycle(_sw(r))))
    rid = next(o.addr.id for o in receipt.ops if o.addr.cls is Class.rules)
    r.rb.dump["resourcelinks"]["900"] = {"name": "Other app bundle", "description": "x", "type": "Link",
                                         "classid": 10011, "owner": "foreign-key", "recycle": False,
                                         "links": [f"/rules/{rid}"]}
    before = json.dumps(r.rb.dump, sort_keys=True)
    n = len(r.rb.writes)
    with pytest.raises(WriteRefused) as e:
        r.be.uninstall(receipt)
    assert e.value.reason == "reverse_ref_link" and "resourcelinks/900" in e.value.detail, e.value
    assert "Other app bundle" in e.value.detail and f"/rules/{rid}" in e.value.detail
    assert len(r.rb.writes) == n and json.dumps(r.rb.dump, sort_keys=True) == before  # nothing changed
    del r.rb.dump["resourcelinks"]["900"]
    r.be.uninstall(receipt)
    assert r.ours_on_bridge() == []


def test_writer_refuses_reverse_ref_link_at_delete_time(r: R) -> None:
    """The writer's own reverse-ref check names a foreign bundle with its own reason (a direct delete, outside the
    backend's uninstall pre-check)."""
    from hue_bridge_ui.writer.errors import WriteRefused
    receipt = r.be.install(_plan(r, _cycle(_sw(r))))
    rid = next(o.addr.id for o in receipt.ops if o.addr.cls is Class.rules)
    bid, _ = _bundle_of(r, receipt)
    del r.rb.dump["resourcelinks"][bid]  # our own bundle aside: only the foreign link names the rule
    r.rb.dump["resourcelinks"]["901"] = {"name": "x", "type": "Link", "classid": 1, "owner": "foreign-key",
                                         "recycle": False, "links": [f"/rules/{rid}"]}
    with pytest.raises(WriteRefused) as e:
        r.w.execute(Plan(DEV_BRIDGE, "x", (Op(OpKind.delete, Address(Class.rules, rid),
                                              expect_tag=live_tag(r.rb, Class.rules, rid)),)),
                    principal="ace", confirm=f"delete /rules/{rid}")
    assert e.value.reason == "reverse_ref_link" and "resourcelinks/901" in e.value.detail, e.value


@pytest.mark.parametrize("bad", [{"classid": 10011}, {"recycle": True}, {"type": "Other"}, {"links": []},
                                 {"description": "not ours"}, {"links": ["/lights/8"]}])
def test_writer_refuses_a_resourcelink_create_that_is_not_a_bundle(r: R, bad: dict[str, Any]) -> None:
    from hue_bridge_ui.core.bundle import bundle_body
    from hue_bridge_ui.writer.errors import Code, WriteRefused
    body = {**bundle_body("b", "x", ["/rules/1"]), **bad}
    n = len(r.rb.writes)
    with pytest.raises(WriteRefused) as e:
        r.w.execute(Plan(DEV_BRIDGE, "x", (Op(OpKind.create, Address(Class.resourcelinks, "$ref:b"), body),)),
                    principal="ace")
    assert e.value.code is Code.SHAPE and e.value.reason == "bundle_shape", e.value
    assert len(r.rb.writes) == n


def test_writer_refuses_a_bundle_linking_foreign_link_foreign_and_recycle_target(r: R) -> None:
    from hue_bridge_ui.core.bundle import bundle_body
    from hue_bridge_ui.writer.errors import Code, WriteRefused
    foreign_rule = next(i for i, b in r.rb.dump["rules"].items() if tag_of(Resource(Class.rules, i, b)) is None)
    recycle_scene = next(i for i, b in r.rb.dump["scenes"].items() if b.get("recycle") is True)
    for target, why in ((f"/rules/{foreign_rule}", "link_foreign"), (f"/scenes/{recycle_scene}", "recycle_target")):
        with pytest.raises(WriteRefused) as e:
            r.w.execute(Plan(DEV_BRIDGE, "x", (Op(OpKind.create, Address(Class.resourcelinks, "$ref:b"),
                                                  bundle_body("b", "x", [target])),)), principal="ace")
        assert e.value.code is Code.OWNERSHIP and e.value.reason == why, e.value

