"""Programmer hardening: one test per finding, each RED before its fix. The form -> Automation builder checks the WHOLE program, not each field."""

from __future__ import annotations

import shutil
from typing import Any

import pytest

from hue_bridge_ui.backend.hue_v1_rules.compiler import compile_automation
from hue_bridge_ui.control.automation import plan_digest
from hue_bridge_ui.core.address import Class, Resource
from hue_bridge_ui.model.automation import Automation, Behavior, Button, Presence, RecallScene, SetGroup, TimeWindow
from hue_bridge_ui.web import programs as prog
from tests._fixtures import DEV_BRIDGE
from tests.compiler.test_install import R, r  # noqa: F401  (the RuleBridge + writer fixture)
from tests.web.test_programmer import DIMMER, MOTION, _js_redact, _pc, _src


def _motion(**kw: Any) -> prog.Form:
    return prog.form_from({k: [str(v)] for k, v in kw.items()}, [])


# ------------------------------------------------------------------ one program per bound button
def test_second_program_on_a_bound_button_is_refused(r: R) -> None:  # noqa: F811
    """The generic editor can save the same button under a new id; the second install is refused by WHAT it binds,
    before any write. A different button on the same device still installs."""
    from hue_bridge_ui.writer.errors import WriteRefused
    pc = _pc(r)
    v0 = pc.view(DEV_BRIDGE)
    first = pc.install(DEV_BRIDGE, _src(), plan_digest(pc.compile(_src(), v0), v0), "ace",
                       ack_conflicts=pc.conflicts(_src(), v0))
    dup = Automation("other", "Other", (Behavior(Button(DIMMER, 1), (SetGroup("82", on=False),)),))
    v = pc.view(DEV_BRIDGE)
    n = len(r.rb.writes)
    with pytest.raises(WriteRefused) as e:
        pc.install(DEV_BRIDGE, dup, plan_digest(pc.compile(dup, v), v), "ace", ack_conflicts=pc.conflicts(dup, v))
    assert e.value.reason == "trigger_bound" and first.receipt_id in e.value.detail and len(r.rb.writes) == n
    free = Automation("other", "Other", (Behavior(Button(DIMMER, 2), (SetGroup("82", on=False),)),))
    v = pc.view(DEV_BRIDGE)
    second = pc.install(DEV_BRIDGE, free, plan_digest(pc.compile(free, v), v), "ace", ack_conflicts=pc.conflicts(free, v))
    pc.uninstall(DEV_BRIDGE, second.receipt_id, "ace")
    pc.uninstall(DEV_BRIDGE, first.receipt_id, "ace")
    assert r.ours_on_bridge() == []


# ------------------------------------------------------------------ motion timer with nothing to do
def test_no_motion_timer_keeps_the_window_when_motion_does_nothing() -> None:
    f = _motion(g="82", m="nothing", after="5", ws="22:00", we="06:00")
    a = prog.motion_automation(DEV_BRIDGE, MOTION, "S", MOTION, None, f)
    assert a is not None, f.errors
    win = (TimeWindow("22:00:00", "06:00:00"),)
    assert a.programs == (Behavior(Presence(MOTION, False, 300), (SetGroup("82", on=False),), win),)
    # with a motion action the off timer stays ungated: light it turned on at 05:59 still goes off
    lit = prog.motion_automation(DEV_BRIDGE, MOTION, "S", MOTION, None,
                                 _motion(g="82", m="on", after="5", ws="22:00", we="06:00"))
    assert lit is not None and lit.programs[1].restrictions == ()


# ------------------------------------------------------------------ nothing plus a condition
@pytest.mark.parametrize("kw,want", [({"only_off": "1", "after": "5"}, "no light of its own"),
                                     ({"only_off": "1", "after": "5", "then": "dim"}, "no light of its own"),
                                     ({"dark": "1", "after": "5"}, "nothing to hold back")])
def test_nothing_plus_a_condition_is_refused_in_words(kw: dict[str, str], want: str) -> None:
    """m=nothing + only_off + after>0 used to compile an off timer with no guard at all."""
    f = _motion(g="82", m="nothing", **kw)
    assert prog.motion_automation(DEV_BRIDGE, MOTION, "S", MOTION, "4", f) is None
    assert any(want in e for e in f.errors), f.errors


# ------------------------------------------------------------------ overlong cycle scene id
def test_overlong_cycle_scene_id_is_refused_not_truncated() -> None:
    """A 40-char id whose first 32 chars are a valid id must not become that other scene."""
    long_id = "A" * 32 + "B" * 8
    f = prog.form_from({"g": ["82"], "b1_short_release": ["cycle"], "b1_short_release_c": [long_id, "sB"]},
                       [s.key for s in prog.slots("dimmer")])
    assert f.cyc["b1_short_release"][0] == long_id
    assert prog.switch_automation(DEV_BRIDGE, DIMMER, "D", DIMMER, None, prog.slots("dimmer"), f) is None
    assert any("bad scene id" in e for e in f.errors), f.errors


# ------------------------------------------------------------------ whole-program checks
@pytest.mark.parametrize("addr,want", [("/sensors/5/state/lastupdated", "sensor 5 changes"),
                                       ("/sensors/5/state/presence", "motion changes"),
                                       ("/groups/1/state/any_on", "Bed on/off changes")])
def test_dx_only_rule_names_its_trigger(addr: str, want: str) -> None:
    out = prog.describe_rule({"conditions": [{"address": addr, "operator": "dx"}],
                              "actions": [{"address": "/groups/1/action", "body": {"on": False}}]}, {"g1": "Bed"})
    assert not out.startswith("always") and out == f"{want} → Bed: off"


def test_dx_beside_its_eq_is_still_implied() -> None:
    out = prog.describe_rule({"conditions": [
        {"address": "/sensors/5/state/buttonevent", "operator": "eq", "value": "1002"},
        {"address": "/sensors/5/state/lastupdated", "operator": "dx"}], "actions": []}, {})
    assert out == "button 1 tap → nothing"


# ------------------------------------------------------------------ more whole-program checks
def test_digest_binds_the_recalled_scenes_lightstates() -> None:
    """Re-storing a recalled scene (new lightstates, or a bumped lastupdated when the read omits lightstates) between
    preview and install changes the digest, so install refuses plan_changed instead of installing a recall of a
    scene Sam never previewed. Built from the plan op directly: the digest, not ownership, is under test."""
    from hue_bridge_ui.backend import CompiledPlan, PlanOp
    from hue_bridge_ui.core.address import Address
    from hue_bridge_ui.core.receipts import OpKind
    from tests.compiler.test_refusals import view
    scene = "Vh9GeuR33CAMZEyf"  # group 82's scene on Middle
    body = {"name": "t r0", "status": "enabled",
            "conditions": [{"address": "/sensors/24/state/buttonevent", "operator": "eq", "value": "1002"}],
            "actions": [{"address": "/groups/82/action", "method": "PUT", "body": {"scene": scene}}]}
    plan = CompiledPlan("EC5EEDFFFEAF55DC", "auto:t", (PlanOp(OpKind.create, Address(Class.rules, "$ref:r0"), body),),
                        {})
    v = view()
    d = plan_digest(plan, v)
    live = dict(v.resources[(Class.scenes, scene)].body)
    for change in ({"lastupdated": "2026-11-01T07:00:00"}, {"lightstates": {"8": {"on": True, "bri": 12}}}):
        v2 = view(extra={(Class.scenes, scene): Resource(Class.scenes, scene, {**live, **change})})
        assert plan_digest(plan, v2) != d, change
    assert plan_digest(plan, view()) == d  # unchanged scene: same digest


# ------------------------------------------------------------------ ID_POISONED
def test_create_on_an_id_a_dead_foreign_rule_names_is_removed_and_refused(r: R) -> None:  # noqa: F811
    """Middle: dead foreign rules 9/10 (status resourcedeleted) still named /sensors/48; the bridge reused 48 for our
    memory sensor and the reverse_ref check then refused our own delete. Here the fake allocates max+1, so a dead
    foreign rule names that id before the install: the install is refused ID_POISONED, the poisoned sensor is
    deleted at once, nothing of ours stays, and the foreign rule is untouched."""
    from hue_bridge_ui.backend import CompileError
    from hue_bridge_ui.model.automation import Cycle
    pc = _pc(r)
    used = [int(i) for i in r.rb.dump["sensors"] if str(i).isdigit()]
    nxt = str(max(used, default=0) + 1)
    dead = {"name": "Other app rule", "owner": "someoneelse", "status": "resourcedeleted", "recycle": False,
            "conditions": [{"address": f"/sensors/{nxt}/state/status", "operator": "eq", "value": "1"}],
            "actions": [{"address": "/groups/82/action", "method": "PUT", "body": {"on": False}}]}
    rid = str(max((int(i) for i in r.rb.dump["rules"] if str(i).isdigit()), default=0) + 1)
    r.rb.dump["rules"][rid] = dead
    src = Automation("cyc", "cyc", (Cycle(Button(DIMMER, 1), ((SetGroup("82", on=True, bri=200),),
                                                             (SetGroup("82", on=False),))),))
    before_rule = dict(r.rb.dump["rules"][rid])
    v = pc.view(DEV_BRIDGE)
    with pytest.raises(CompileError) as e:
        pc.install(DEV_BRIDGE, src, plan_digest(pc.compile(src, v), v), "ace", ack_conflicts=pc.conflicts(src, v))
    assert e.value.reason.value == "ID_POISONED" and f"/sensors/{nxt}" in str(e.value) and f"/rules/{rid}" in str(e.value)
    assert r.ours_on_bridge() == [] and nxt not in r.rb.dump["sensors"]  # deleted immediately
    assert r.rb.dump["rules"][rid] == before_rule  # the foreign rule is never written
    assert pc.installed(DEV_BRIDGE) == []
    assert "another app's rule still names" in prog.reason_words("ID_POISONED")


def test_poison_waiver_is_scoped_to_its_reap(r: R) -> None:  # noqa: F811
    """The writer waives reverse_ref ONLY for referrers the reaped receipt recorded before its create. A foreign
    rule that starts naming our memory sensor after a clean install still blocks the reap's delete, with no
    `poisoned` record and with one that names a different rule."""
    from hue_bridge_ui.model.automation import Cycle
    from hue_bridge_ui.writer.errors import WriteFailed
    pc = _pc(r)
    src = Automation("cyc", "cyc", (Cycle(Button(DIMMER, 1), ((SetGroup("82", on=True, bri=200),),
                                                             (SetGroup("82", on=False),))),))
    v = pc.view(DEV_BRIDGE)
    rec = pc.install(DEV_BRIDGE, src, plan_digest(pc.compile(src, v), v), "ace", ack_conflicts=pc.conflicts(src, v))
    sid = next(o.addr.id for o in rec.ops if o.kind.value == "create" and o.addr.cls is Class.sensors)
    rid = str(max(int(i) for i in r.rb.dump["rules"] if str(i).isdigit()) + 1)
    r.rb.dump["rules"][rid] = {"name": "late", "owner": "o", "status": "resourcedeleted", "recycle": False,
                               "conditions": [{"address": f"/sensors/{sid}/state/status", "operator": "eq",
                                               "value": "1"}], "actions": []}
    for record in (None, {f"/sensors/{sid}": ["/rules/1"]}):
        if record is not None:
            r.w.annotate(rec.receipt_id, {"poisoned": record})
        with pytest.raises(WriteFailed) as e:
            r.be._cleanup(r.w, rec.receipt_id)  # the reap path the waiver lives on
        assert "reverse_ref" in str(e.value) and f"/rules/{rid}" in str(e.value).replace("rules/", "/rules/")
        assert sid in r.rb.dump["sensors"]
    del r.rb.dump["rules"][rid]
    r.be._cleanup(r.w, rec.receipt_id)
    assert r.ours_on_bridge() == []


# ------------------------------------------------------------------ install refusals
@pytest.mark.parametrize("user", ["lights", "config", "groups", "capabilities"])
def test_class_word_as_the_username_is_still_a_key(user: str) -> None:
    from hue_bridge_ui.web.app import _redact_keys
    text = f'{{"address": "/api/{user}/groups/82/action"}}'
    sent, hit = _redact_keys(text)
    assert hit and f"/api/{user}/" not in sent and "/api/<key>/groups/82/action" in sent
    node = shutil.which("node")
    if node is not None:
        js = _js_redact(node, text)
        assert f"/api/{user}/" not in js and "/api/<key>/groups/82/action" in js


@pytest.mark.parametrize("addr", ["/api/lights/1", "/api/config", "/api/groups/0/action", "/api/sensors?x=1"])
def test_resource_paths_after_api_are_not_keys(addr: str) -> None:
    from hue_bridge_ui.web.app import _redact_keys
    assert _redact_keys(f"see {addr} here") == (f"see {addr} here", False)
