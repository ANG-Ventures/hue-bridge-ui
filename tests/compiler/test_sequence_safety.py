"""Reproduce sequence safety findings on the real writer + rule-executing TLS fake."""
from __future__ import annotations

from datetime import UTC, datetime

import pytest

from hue_bridge_ui.backend.hue_v1_rules import HueV1RulesBackend
from hue_bridge_ui.control.sequence import SequenceService
from hue_bridge_ui.core.address import Class
from hue_bridge_ui.model.effects import Sequence, Step
from hue_bridge_ui.stream.engine import StreamEngine
from hue_bridge_ui.stream.journal import HostKind
from hue_bridge_ui.writer.allowlist import Allowlist
from hue_bridge_ui.writer.errors import WriteRefused
from hue_bridge_ui.writer.v2 import V2Writer
from tests.compiler.seqtools import armed, switch
from tests.compiler.test_install import R, r  # noqa: F401


@pytest.fixture
def sequence(r: R):
    w = r.w
    w.allowlist = Allowlist(w.allowlist.writable, w.allowlist.test_destructive, frozenset({w.bridge_id}))
    v2 = V2Writer.open(w, r.tmp / "host-journal", r.tmp / "host.db")
    eng = StreamEngine(v2, app_id="test", transport_factory=None, restore_settle_s=0, restore_retry_s=0)
    svc = SequenceService(HueV1RulesBackend({w.bridge_id: w}), {w.bridge_id: eng})
    try:
        yield r, eng, svc
    finally:
        w.driven_lights = lambda: frozenset()
        v2.close()


def install(sequence, *, scene=False):
    r, eng, svc = sequence
    from hue_bridge_ui.core.address import Address
    from hue_bridge_ui.core.receipts import OpKind
    from hue_bridge_ui.writer.writer import Op, Plan
    sid = None
    if scene:
        created = r.w.execute(Plan(r.w.bridge_id, "scene", (Op(OpKind.create, Address(Class.scenes, "$ref:s"),
            {"name": "Scene", "lights": ["8"], "type": "LightScene", "recycle": False,
             "lightstates": {"8": {"on": True, "xy": [0.3, 0.3], "bri": 60}}}),)), principal="ace")
        sid = created.ops[0].addr.id
    spec = Sequence((Step(scene=sid) if scene else Step((0.3, 0.3), 60), Step((0.5, 0.4), 180)), 3, "82")
    receipt = svc.install_sequence(r.w.bridge_id, "Sequence", spec, "ace")
    return receipt


def stopped(sequence, receipt):
    r, eng, svc = sequence
    op = svc.start_sequence(r.w.bridge_id, receipt.receipt_id, "ace")
    helper = armed(receipt)
    switch(r.rb.ext_set, receipt, False)
    stamp = r.rb.dump["sensors"][helper]["state"]["lastupdated"]
    eng._now = lambda: datetime.fromisoformat(stamp).replace(tzinfo=UTC).timestamp() + 1
    return op, helper


@pytest.mark.parametrize("mutated", ["rule", "scene"])
def test_reconcile_never_uses_mutated_provenance(sequence, mutated):
    r, eng, svc = sequence
    receipt = install(sequence, scene=mutated == "scene")
    op, _ = stopped(sequence, receipt)
    if mutated == "rule":
        rule = next(o for o in receipt.ops if o.addr.cls is Class.rules)
        r.rb.dump["rules"][rule.addr.id]["actions"][0]["body"]["bri"] = 77
    else:
        r.rb.lightstates[receipt.source_snapshot["sequence"]["steps"][0]["scene"]]["8"]["bri"] = 77
    r.rb.dump["lights"]["8"]["state"].update(on=True, xy=[0.3, 0.3], bri=77, colormode="xy")
    at = len(r.rb.writes)
    svc.reconcile()
    assert not any(path == "/lights/8/state" for _, path, _, _ in r.rb.writes[at:])
    assert eng.v2.store.op(op["op_id"])["restore"]["8"] == "skipped_stale"


def test_restarted_helper_after_intent_blocks_restore(sequence, monkeypatch):
    r, eng, svc = sequence
    receipt = install(sequence)
    op, helper = stopped(sequence, receipt)
    log = eng._log
    def restart(kind, payload):
        log(kind, payload)
        if kind is HostKind.effect_restore and payload.get("readback") is None:
            switch(r.rb.ext_set, receipt, True)
    monkeypatch.setattr(eng, "_log", restart)
    at = len(r.rb.writes)
    with pytest.raises(WriteRefused, match="sequence_running"):
        svc.reconcile()
    assert not any(path == "/lights/8/state" for _, path, _, _ in r.rb.writes[at:])
    assert eng.v2.store.op(op["op_id"])["state"] != "closed"


def test_unreachable_sequence_restore_retains_debt(sequence, monkeypatch):
    r, eng, svc = sequence
    receipt = install(sequence)
    op = svc.start_sequence(r.w.bridge_id, receipt.receipt_id, "ace")
    original = eng._light
    monkeypatch.setattr(eng, "_light", lambda lid: {**original(lid), "state": {
        **op["pre_images"][lid], "reachable": False}})
    at = len(r.rb.writes)
    closed = svc.stop(op["op_id"], "ace")
    assert closed["restore"]["8"] == "failed"
    assert not any(path == "/lights/8/state" for _, path, _, _ in r.rb.writes[at:])


def test_uninstall_refuses_closed_restore_debt(sequence, monkeypatch):
    r, eng, svc = sequence
    receipt = install(sequence)
    op = svc.start_sequence(r.w.bridge_id, receipt.receipt_id, "ace")
    original = eng._light
    monkeypatch.setattr(eng, "_light", lambda lid: {**original(lid), "state": {"on": True, "bri": 7, "reachable": True}})
    assert svc.stop(op["op_id"], "ace")["restore"]["8"] == "failed"
    with pytest.raises(WriteRefused, match="sequence_restore_failed"):
        svc.uninstall_sequence(r.w.bridge_id, receipt.receipt_id, "ace")


def test_start_revalidates_deleted_scene(sequence):
    r, eng, svc = sequence
    receipt = install(sequence, scene=True)
    del r.rb.dump["scenes"][receipt.source_snapshot["sequence"]["steps"][0]["scene"]]
    at = len(r.rb.writes)
    with pytest.raises(WriteRefused):
        svc.start_sequence(r.w.bridge_id, receipt.receipt_id, "ace")
    assert len(r.rb.writes) == at


def test_sequence_scene_snapshot_is_nonsecret_and_restores(sequence):
    r, eng, svc = sequence
    receipt = install(sequence, scene=True)
    op, _ = stopped(sequence, receipt)
    import json
    snapshot = eng.v2.store.op(op["op_id"])["sequence_scenes"]
    assert "owner" not in json.dumps(snapshot)
    svc.reconcile()
    assert eng.v2.store.op(op["op_id"])["restore"]["8"] == "ok"


def test_deferred_final_read_does_not_overwrite_manual_change(sequence, monkeypatch):
    r, eng, svc = sequence
    receipt = install(sequence)
    op, _ = stopped(sequence, receipt)
    log = eng._log
    def change(kind, payload):
        log(kind, payload)
        if kind is HostKind.effect_restore and payload.get("readback") is None:
            r.rb.dump["lights"]["8"]["state"]["bri"] = 77
    monkeypatch.setattr(eng, "_log", change)
    at = len(r.rb.writes)
    svc.reconcile()
    assert not any(path == "/lights/8/state" for _, path, _, _ in r.rb.writes[at:])


def test_legacy_scene_snapshot_restores(sequence, monkeypatch):
    r, eng, svc = sequence
    receipt = install(sequence, scene=True)
    log = eng._log
    def legacy(kind, payload):
        if kind is HostKind.effect_intent:
            payload = {**payload, "sequence_scenes": {sid: {**scene, "legacy_metadata": True}
                       for sid, scene in payload["sequence_scenes"].items()}}
        log(kind, payload)
    monkeypatch.setattr(eng, "_log", legacy)
    op, _ = stopped(sequence, receipt)
    svc.reconcile()
    assert eng.v2.store.op(op["op_id"])["restore"]["8"] == "ok"


def test_unsent_retry_preserves_prior_failed_debt(sequence, monkeypatch):
    r, eng, svc = sequence
    receipt = install(sequence)
    op, _ = stopped(sequence, receipt)
    eng._state(op["op_id"], "reconciling")
    eng._log(HostKind.effect_restore, {"op_id": op["op_id"], "light": "8", "principal": "ace",
             "result": "failed", "readback": None, "write": {"bri": 7}})
    log = eng._log
    def change(kind, payload):
        log(kind, payload)
        if kind is HostKind.effect_restore and payload.get("readback") is None:
            r.rb.dump["lights"]["8"]["state"]["bri"] = 77
    monkeypatch.setattr(eng, "_log", change)
    svc.reconcile()
    assert eng.v2.store.op(op["op_id"])["restore"]["8"] == "failed"
    assert any(d["op_id"] == op["op_id"] for d in eng.restoration_debts())


@pytest.mark.parametrize("entry", ["sequence", "generic"])
def test_restore_debt_refuses_switch_started_helper(sequence, monkeypatch, entry):
    r, eng, svc = sequence
    receipt = install(sequence)
    op = svc.start_sequence(r.w.bridge_id, receipt.receipt_id, "ace")
    original = eng._light
    with monkeypatch.context() as m:
        m.setattr(eng, "_light", lambda lid: {**original(lid), "state": {"on": True, "bri": 7, "reachable": True}})
        assert svc.stop(op["op_id"], "ace")["restore"]["8"] == "failed"
    switch(r.rb.ext_set, receipt, True)
    at = len(r.rb.writes)
    with pytest.raises(WriteRefused):
        if entry == "sequence":
            svc.restore(op["op_id"], "ace")
        else:
            eng.restore_obligation(op["op_id"], "8", "ace")
    assert not any(path == "/lights/8/state" for _, path, _, _ in r.rb.writes[at:])
    assert any(d["op_id"] == op["op_id"] for d in eng.restoration_debts())


def test_sequence_verification_rechecks_holder(sequence, monkeypatch):
    r, eng, svc = sequence
    receipt = install(sequence)
    op = svc.start_sequence(r.w.bridge_id, receipt.receipt_id, "ace")
    from hue_bridge_ui.stream.lifecycle import Obs
    sleep = eng._sleep
    def takeover(seconds):
        sleep(seconds)
        monkeypatch.setattr(eng, "_observe", lambda *args: Obs.foreign_ours)
    monkeypatch.setattr(eng, "_sleep", takeover)
    try:
        svc.stop(op["op_id"], "ace")
    except WriteRefused:
        pass
    assert eng.v2.store.op(op["op_id"])["restore"].get("8") != "ok"


def test_deferred_sequence_passes_bulb_gamut(sequence, monkeypatch):
    r, eng, svc = sequence
    import hue_bridge_ui.control.sequence as module
    receipt = install(sequence)
    op, _ = stopped(sequence, receipt)
    gamut = [[0.6915, 0.3083], [0.17, 0.7], [0.1532, 0.0475]]
    r.rb.dump["lights"]["8"].setdefault("capabilities", {}).setdefault("control", {})["colorgamut"] = gamut
    original = module.restore_is_safe
    seen = []
    def check(*args, **kwargs):
        seen.append(args[4] if len(args) > 4 else kwargs.get("gamut"))
        return original(*args, **kwargs)
    monkeypatch.setattr(module, "restore_is_safe", check)
    svc.reconcile()
    assert seen and all(g == gamut for g in seen)


# ---- five more findings, each with the original repro as the regression.

def _install_spec(sequence, spec):
    r, eng, svc = sequence
    return svc.install_sequence(r.w.bridge_id, "Sequence", spec, "ace")


def _helper(receipt):
    return next(o.addr.id for o in receipt.ops if o.addr.cls is Class.sensors)


def test_stop_refuses_restore_under_competing_switch_started_helper(sequence):
    """A's restore must not write while B (switch-started, no op, no holder) drives the light."""
    r, eng, svc = sequence
    a = install(sequence)
    b = install(sequence)
    op = svc.start_sequence(r.w.bridge_id, a.receipt_id, "ace")
    switch(r.rb.ext_set, b, True)
    at = len(r.rb.writes)
    with pytest.raises(WriteRefused, match="sequence_competing_helper"):
        svc.stop(op["op_id"], "ace")
    assert not any(path == "/lights/8/state" for _, path, _, _ in r.rb.writes[at:])
    assert eng.v2.store.op(op["op_id"])["state"] != "closed"


def test_restore_retry_ignores_uninstalled_sequence_receipt(sequence, monkeypatch):
    """A reverted install's receipt (helper gone) is not a running competitor."""
    r, eng, svc = sequence
    a = install(sequence)
    b = install(sequence)
    op = svc.start_sequence(r.w.bridge_id, a.receipt_id, "ace")
    original = eng._light
    with monkeypatch.context() as m:
        m.setattr(eng, "_light", lambda lid: {**original(lid), "state": {"on": True, "bri": 7, "reachable": True}})
        assert svc.stop(op["op_id"], "ace")["restore"]["8"] == "failed"
    svc.uninstall_sequence(r.w.bridge_id, b.receipt_id, "ace")
    assert _helper(b) not in r.rb.dump["sensors"]
    out = eng.restore_obligation(op["op_id"], "8", "ace")
    assert out["result"] == "ok"
    assert not any(d["op_id"] == op["op_id"] for d in eng.restoration_debts())


@pytest.mark.parametrize("reuse", ["foreign_scene", "foreign_owner"])
def test_start_refuses_reused_scene_identity(sequence, reuse):
    """A scene id reused by a foreign scene (same lights) must not be recalled."""
    r, eng, svc = sequence
    receipt = install(sequence, scene=True)
    sid = receipt.source_snapshot["sequence"]["steps"][0]["scene"]
    ours = r.keyfile.read_text().strip()
    foreign = next(x["owner"] for x in r.rb.dump["rules"].values() if x.get("owner") not in (None, ours))
    scene = r.rb.dump["scenes"][sid]
    scene["owner"] = foreign
    if reuse == "foreign_scene":
        scene.pop("appdata", None)
        scene["name"] = "Foreign"
    assert scene["lights"] == ["8"]
    at = len(r.rb.writes)
    with pytest.raises(WriteRefused, match="sequence_scene_changed"):
        svc.start_sequence(r.w.bridge_id, receipt.receipt_id, "ace")
    assert len(r.rb.writes) == at


def test_deferred_scene_recognition_synthesizes_hs(sequence):
    """An hs scene still showing on the light is the last step, not stale."""
    r, eng, svc = sequence
    from hue_bridge_ui.core.address import Address
    from hue_bridge_ui.core.receipts import OpKind
    from hue_bridge_ui.model.effects import Sequence, Step
    from hue_bridge_ui.writer.writer import Op, Plan
    created = r.w.execute(Plan(r.w.bridge_id, "scene", (Op(OpKind.create, Address(Class.scenes, "$ref:s"),
        {"name": "Scene", "lights": ["8"], "type": "LightScene", "recycle": False,
         "lightstates": {"8": {"on": True, "bri": 60, "hue": 10000, "sat": 200}}}),)), principal="ace")
    sid = created.ops[0].addr.id
    receipt = _install_spec(sequence, Sequence((Step(scene=sid), Step((0.5, 0.4), 180)), 3, "82"))
    op, _ = stopped(sequence, receipt)
    assert r.rb.dump["lights"]["8"]["state"]["colormode"] == "hs"
    svc.reconcile()
    assert eng.v2.store.op(op["op_id"])["restore"]["8"] == "ok"


def test_switch_stop_waits_for_in_flight_fade(sequence, monkeypatch):
    """An intermediate readback inside fade_s + one poll of the stop is settling, not stale."""
    r, eng, svc = sequence
    from hue_bridge_ui.model.effects import Sequence, Step
    receipt = _install_spec(sequence, Sequence((Step((0.3, 0.3), 60), Step((0.5, 0.4), 180)), 3, "82", fade_s=1))
    op = svc.start_sequence(r.w.bridge_id, receipt.receipt_id, "ace")
    r.rb.advance(3.2)  # the transition to 180 has been issued
    assert r.rb.dump["lights"]["8"]["state"]["bri"] == 180
    r.rb.dump["lights"]["8"]["state"]["bri"] = 100  # mid-fade
    helper = armed(receipt)
    switch(r.rb.ext_set, receipt, False)
    stamp = datetime.fromisoformat(r.rb.dump["sensors"][helper]["state"]["lastupdated"]).replace(
        tzinfo=UTC).timestamp()
    clock = [stamp + 0.3]
    eng._now = lambda: clock[0]
    sleep = eng._sleep
    def settle(seconds):
        sleep(0)
        if clock[0] < stamp + 1:
            clock[0] = stamp + 1 + max(seconds, 0) + 0.1
            r.rb.dump["lights"]["8"]["state"]["bri"] = 180  # the fade reached its endpoint
    monkeypatch.setattr(eng, "_sleep", settle)
    svc.reconcile()
    assert eng.v2.store.op(op["op_id"])["restore"]["8"] == "ok"


# ---- eleven reconciliation/restore findings, each red-first.

def _scene(r, lights, states):
    from hue_bridge_ui.core.address import Address
    from hue_bridge_ui.core.receipts import OpKind
    from hue_bridge_ui.writer.writer import Op, Plan
    created = r.w.execute(Plan(r.w.bridge_id, "scene", (Op(OpKind.create, Address(Class.scenes, "$ref:s"),
        {"name": "Scene", "lights": list(lights), "type": "LightScene", "recycle": False,
         "lightstates": states}),)), principal="ace")
    return created.ops[0].addr.id


def test_switch_stop_fade_settle_covers_the_whole_transition(sequence, monkeypatch):
    """`lastupdated` has second resolution, so a fade issued late in the
    stop's second still runs past `stamp + fade_s`. The settle floor is the stage rule's transitiontime + 1 s."""
    r, eng, svc = sequence
    receipt = _install_spec(sequence, Sequence((Step((0.3, 0.3), 60), Step((0.5, 0.4), 180)), 3, "82", fade_s=1))
    op = svc.start_sequence(r.w.bridge_id, receipt.receipt_id, "ace")
    r.rb.advance(3.2)
    switch(r.rb.ext_set, receipt, False)
    stamp = datetime.fromisoformat(r.rb.dump["sensors"][armed(receipt)]["state"]["lastupdated"]).replace(
        tzinfo=UTC).timestamp()
    r.rb.dump["lights"]["8"]["state"]["bri"] = 100  # the transition began 0.9 s into the stop's second
    clock = [stamp + 0.3]
    eng._now = lambda: clock[0]
    sleep = eng._sleep

    def fade(seconds):
        sleep(0)
        before = clock[0]
        clock[0] += max(seconds, 0)
        if before < stamp + 1.9 <= clock[0]:
            r.rb.dump["lights"]["8"]["state"]["bri"] = 180  # the fade reaches its endpoint at +1.9 s
    monkeypatch.setattr(eng, "_sleep", fade)
    svc.reconcile()
    assert eng.v2.store.op(op["op_id"])["restore"]["8"] == "ok"


@pytest.mark.parametrize("manual", [True, False])
def test_stop_after_a_switch_stop_keeps_the_deferred_safety(sequence, manual):
    """Once a switch stopped the helper, Stop is a deferred restore: a later manual change wins."""
    r, eng, svc = sequence
    receipt = install(sequence)
    op, _ = stopped(sequence, receipt)
    if manual:
        r.rb.dump["lights"]["8"]["state"]["bri"] = 77
    at = len(r.rb.writes)
    closed = svc.stop(op["op_id"], "ace")
    wrote = any(path == "/lights/8/state" for _, path, _, _ in r.rb.writes[at:])
    assert closed["restore"]["8"] == ("skipped_stale" if manual else "ok")
    assert wrote is not manual


def test_switch_stop_restores_group_members_the_last_scene_omits(sequence):
    """Per light: the latest command recalled a scene on 27 only; 16 still shows the previous step."""
    r, eng, svc = sequence
    sid = _scene(r, ["27"], {"27": {"on": True, "xy": [0.5, 0.4], "bri": 180}})
    receipt = _install_spec(sequence, Sequence((Step((0.3, 0.3), 60), Step(scene=sid)), 4, "85", loop=False))
    op = svc.start_sequence(r.w.bridge_id, receipt.receipt_id, "ace")
    r.rb.advance(4.2)  # the second step (the scene) has been recalled
    assert r.rb.dump["lights"]["27"]["state"]["bri"] == 180 and r.rb.dump["lights"]["16"]["state"]["bri"] == 60
    switch(r.rb.ext_set, receipt, False)
    stamp = r.rb.dump["sensors"][armed(receipt)]["state"]["lastupdated"]
    eng._now = lambda: datetime.fromisoformat(stamp).replace(tzinfo=UTC).timestamp() + 1
    svc.reconcile()
    assert eng.v2.store.op(op["op_id"])["restore"] == {"27": "ok", "16": "ok"}


def test_restore_refuses_any_running_receipted_helper_even_on_other_lights(sequence):
    """A switch-started sibling on ANOTHER group still refuses the restore (any other
    receipted helper on the bridge running, as the generic retry door already does), and the op stays open."""
    r, eng, svc = sequence
    a = _install_spec(sequence, Sequence((Step((0.3, 0.3), 60), Step((0.5, 0.4), 180)), 4, "82"))
    b = _install_spec(sequence, Sequence((Step((0.3, 0.3), 60), Step((0.5, 0.4), 180)), 4, "85"))
    op = svc.start_sequence(r.w.bridge_id, a.receipt_id, "ace")
    switch(r.rb.ext_set, b, True)
    at = len(r.rb.writes)
    with pytest.raises(WriteRefused, match="sequence_competing_helper"):
        svc.stop(op["op_id"], "ace")
    assert not any(path.startswith("/lights/") for _, path, _, _ in r.rb.writes[at:])
    assert eng.v2.store.op(op["op_id"])["state"] != "closed"
    switch(r.rb.ext_set, b, False)
    stamp = r.rb.dump["sensors"][armed(a)]["state"]["lastupdated"]
    eng._now = lambda: datetime.fromisoformat(stamp).replace(tzinfo=UTC).timestamp() + 1
    assert svc.stop(op["op_id"], "ace")["restore"] == {"8": "ok"}


def test_stop_all_stops_every_helper_before_any_restore(sequence):
    """Consequence of the test above: with any running helper refusing a restore, stop-all must turn every helper off
    first, or the first op's restore refuses on its sibling."""
    r, eng, svc = sequence
    a = _install_spec(sequence, Sequence((Step((0.3, 0.3), 60), Step((0.5, 0.4), 180)), 4, "82"))
    b = _install_spec(sequence, Sequence((Step((0.3, 0.3), 60), Step((0.5, 0.4), 180)), 4, "85"))
    c = _install_spec(sequence, Sequence((Step((0.3, 0.3), 60), Step((0.5, 0.4), 180)), 4, "83"))
    ops = [svc.start_sequence(r.w.bridge_id, x.receipt_id, "ace")["op_id"] for x in (a, b)]
    switch(r.rb.ext_set, c, True)  # switch-started: no op
    stopped_ = svc.stop_all("ace")
    assert set(stopped_) == {*ops, c.receipt_id}
    for op_id in ops:
        assert eng.v2.store.op(op_id)["state"] == "closed"
        assert set(eng.v2.store.op(op_id)["restore"].values()) == {"ok"}
    assert not any(row["running"] for row in svc.sequences(r.w.bridge_id))


@pytest.mark.parametrize("state", ["stopping", "reconciling"])
def test_stop_all_disarms_restarted_helpers_before_overlapping_restore(sequence, monkeypatch, state):
    r, eng, svc = sequence
    spec = Sequence((Step((0.3, 0.3), 60), Step((0.5, 0.4), 180)), 4, "82")
    receipts = [_install_spec(sequence, spec) for _ in range(2)]
    for receipt in receipts:
        op = svc.start_sequence(r.w.bridge_id, receipt.receipt_id, "ace")
        switch(r.rb.ext_set, receipt, False)
        eng._state(op["op_id"], state)
        eng._stream_ended.add(op["op_id"])  # recovery has confirmed the earlier activation stopped
    ops = eng.v2.store.open_ops(r.w.bridge_id)
    assert ops[0]["lights"] == ops[1]["lights"] == ["8"]
    for receipt in receipts:
        switch(r.rb.ext_set, receipt, True)  # switch restarts helpers without changing journal state
    finish = svc._finish
    restored = []
    def check_disarmed(*args, **kwargs):
        assert not any(row["running"] for row in svc.sequences(r.w.bridge_id))
        restored.append(args[1]["op_id"])
        return finish(*args, **kwargs)
    monkeypatch.setattr(svc, "_finish", check_disarmed)
    assert set(svc.stop_all("ace")) == {op["op_id"] for op in ops}
    activation_ids = [rec.payload["op_id"] for rec in eng.v2.journal.records()
                      if rec.kind is HostKind.effect_intent]
    assert restored == activation_ids[::-1]
    for op in ops:
        closed = eng.v2.store.op(op["op_id"])
        assert closed["state"] == "closed"
        assert closed["restore"] == {"8": "ok"}


@pytest.mark.parametrize("intents", [0, 2])
def test_stop_all_refuses_missing_or_ambiguous_activation_after_disarming(sequence, monkeypatch, intents):
    r, eng, svc = sequence
    receipt = install(sequence)
    op = svc.start_sequence(r.w.bridge_id, receipt.receipt_id, "ace")
    records = list(eng.v2.journal.records())
    intent = next(rec for rec in records if rec.kind is HostKind.effect_intent)
    records = [rec for rec in records if rec is not intent] + [intent] * intents
    monkeypatch.setattr(eng.v2.journal, "records", lambda: iter(records))
    before = len(r.rb.writes)
    with pytest.raises(WriteRefused, match="sequence_activation_order"):
        svc.stop_all("ace")
    assert not any(row["running"] for row in svc.sequences(r.w.bridge_id))
    assert not any(path == "/lights/8/state" for _, path, _, _ in r.rb.writes[before:])
    assert eng.v2.store.op(op["op_id"])["restore"] == {}


@pytest.mark.parametrize("tokens", [("a", "b"), ("b", "a")])
@pytest.mark.parametrize("times", [(100, 200), (200, 100), (100, 100)])
@pytest.mark.parametrize("reopen", [False, True])
def test_stop_all_unwinds_overlapping_pre_images_newest_activation_first(sequence, monkeypatch, tokens, times, reopen):
    from hue_bridge_ui.control import sequence as sequence_module
    from hue_bridge_ui.writer.writer import light_signature

    r, eng, svc = sequence
    spec = Sequence((Step((0.3, 0.3), 60), Step((0.5, 0.4), 180)), 4, "82")
    receipts = [_install_spec(sequence, spec) for _ in range(2)]
    r.rb.dump["lights"]["8"]["state"].update(on=True, bri=100)
    original = light_signature(r.rb.dump["lights"]["8"]["state"])
    ops = []
    for at, receipt, token in zip(times, receipts, tokens):
        monkeypatch.setattr(eng, "_now", lambda: at)
        monkeypatch.setattr(sequence_module.secrets, "token_hex", lambda n: token * (2 * n))
        op = svc.start_sequence(r.w.bridge_id, receipt.receipt_id, "ace")
        r.rb.advance(0.2)
        assert r.rb.dump["lights"]["8"]["state"]["bri"] == 60
        switch(r.rb.ext_set, receipt, False)
        eng._state(op["op_id"], "stopping")
        eng._stream_ended.add(op["op_id"])
        ops.append(op)
    assert [op["pre_images"]["8"]["bri"] for op in ops] == [100, 60]
    if reopen:
        from hue_bridge_ui.stream.journal import HostJournal, HostOpsStore
        eng.v2.close()
        eng.v2.journal = HostJournal(r.tmp / "host-journal" / "host_ops.jsonl")
        eng.v2.store = HostOpsStore(r.tmp / "rebuilt-host.db")
        eng.v2.store.roll_forward(eng.v2.journal)
        eng = StreamEngine(eng.v2, app_id="test", transport_factory=None, restore_settle_s=0, restore_retry_s=0)
        eng._stream_ended.update(op["op_id"] for op in ops)
        svc = SequenceService(HueV1RulesBackend({r.w.bridge_id: r.w}), {r.w.bridge_id: eng})

    assert set(svc.stop_all("ace")) == {op["op_id"] for op in ops}
    for op in ops:
        assert eng.v2.store.op(op["op_id"])["restore"] == {"8": "ok"}
    assert light_signature(r.rb.dump["lights"]["8"]["state"]) == original


@pytest.mark.parametrize("reopen", [False, True])
def test_stop_all_preserves_overlapping_restore_dependency(sequence, monkeypatch, reopen):
    from hue_bridge_ui.writer.writer import light_signature

    r, eng, svc = sequence
    receipts = [_install_spec(sequence, Sequence(
        (Step((0.3, 0.3), 60), Step((0.5, 0.4), 180)), 4, group)) for group in ("82", "82", "85")]
    r.rb.dump["lights"]["8"]["state"].update(on=True, bri=100)
    original = light_signature(r.rb.dump["lights"]["8"]["state"])
    ops = []
    for receipt in receipts:
        op = svc.start_sequence(r.w.bridge_id, receipt.receipt_id, "ace")
        r.rb.advance(0.2)
        switch(r.rb.ext_set, receipt, False)
        eng._state(op["op_id"], "stopping")
        eng._stream_ended.add(op["op_id"])
        ops.append(op)
    older, newer, disjoint = ops
    finish = svc._finish
    def unreachable_for_newer(engine, op, *args, **kwargs):
        r.rb.dump["lights"]["8"]["state"]["reachable"] = op["op_id"] != newer["op_id"]
        return finish(engine, op, *args, **kwargs)
    monkeypatch.setattr(svc, "_finish", unreachable_for_newer)
    svc.stop_all("ace")
    assert eng.v2.store.op(newer["op_id"])["restore"] == {"8": "failed"}
    assert eng.v2.store.op(older["op_id"])["restore"] == {"8": "failed"}
    assert set(eng.v2.store.op(disjoint["op_id"])["restore"].values()) == {"ok"}
    assert r.rb.dump["lights"]["8"]["state"]["bri"] == 60
    if reopen:
        from hue_bridge_ui.stream.journal import HostJournal, HostOpsStore
        eng.v2.close()
        eng.v2.journal = HostJournal(r.tmp / "host-journal" / "host_ops.jsonl")
        eng.v2.store = HostOpsStore(r.tmp / "rebuilt-dependency.db")
        eng.v2.store.roll_forward(eng.v2.journal)
        eng = StreamEngine(eng.v2, app_id="test", transport_factory=None, restore_settle_s=0, restore_retry_s=0)
        svc = SequenceService(HueV1RulesBackend({r.w.bridge_id: r.w}), {r.w.bridge_id: eng})
    svc.stop_all("ace")  # the newer op is closed, but its obligation still orders the unwind
    with pytest.raises(WriteRefused, match="host_op_active"):
        eng.restore_obligation(older["op_id"], "8", "ace")
    assert eng.restore_obligation(newer["op_id"], "8", "ace")["result"] == "ok"
    assert eng.restore_obligation(older["op_id"], "8", "ace")["result"] == "ok"
    assert light_signature(r.rb.dump["lights"]["8"]["state"]) == original
    assert eng.restoration_debts() == []


def test_retried_stop_after_a_failed_stop_write_keeps_the_deferred_safety(sequence):
    """Stop journals `stopping`, then its stop write fails; the retry must still restore
    deferred (the helper was switch-stopped), not overwrite the manual change."""
    r, eng, svc = sequence
    receipt = install(sequence)
    op, _ = stopped(sequence, receipt)
    r.rb.dump["lights"]["8"]["state"]["bri"] = 77
    execute = eng.w.execute
    def fail(plan, **kw):
        from hue_bridge_ui.writer.errors import Code
        raise WriteRefused(Code.MISSING, "bridge down", plan.ops[0].addr.id)
    eng.w.execute = fail  # type: ignore[method-assign]
    try:
        with pytest.raises(WriteRefused):
            svc.stop(op["op_id"], "ace")
    finally:
        eng.w.execute = execute  # type: ignore[method-assign]
    assert eng.v2.store.op(op["op_id"])["state"] == "stopping"
    at = len(r.rb.writes)
    assert svc.stop(op["op_id"], "ace")["restore"]["8"] == "skipped_stale"
    assert not any(path == "/lights/8/state" for _, path, _, _ in r.rb.writes[at:])


def test_per_light_fallback_ignores_commands_from_an_earlier_activation(sequence):
    """16 got no command in this activation (the scene names 27 only); the previous run's colour
    step must not become 16's expected state, so a manual change that happens to equal it is not overwritten."""
    r, eng, svc = sequence
    sid = _scene(r, ["27"], {"27": {"on": True, "xy": [0.5, 0.4], "bri": 180}})
    receipt = _install_spec(sequence, Sequence((Step(scene=sid), Step((0.3, 0.3), 60)), 4, "85", loop=False))
    first = svc.start_sequence(r.w.bridge_id, receipt.receipt_id, "ace")
    r.rb.advance(4.2)  # run 1: the colour step set 27 and 16 to bri 60, then the run finished
    assert r.rb.dump["lights"]["16"]["state"]["bri"] == 60
    svc.stop(first["op_id"], "ace")
    r.rb.advance(3)
    r.rb.dump["lights"]["16"]["state"].update(on=True, bri=100)
    op = svc.start_sequence(r.w.bridge_id, receipt.receipt_id, "ace")
    r.rb.advance(1.2)  # run 2: only the scene (27) so far
    r.rb.dump["lights"]["16"]["state"].update(xy=[0.3, 0.3], bri=60)  # manual, equal to run 1's colour by chance
    switch(r.rb.ext_set, receipt, False)
    stamp = r.rb.dump["sensors"][armed(receipt)]["state"]["lastupdated"]
    eng._now = lambda: datetime.fromisoformat(stamp).replace(tzinfo=UTC).timestamp() + 1
    at = len(r.rb.writes)
    svc.reconcile()
    assert eng.v2.store.op(op["op_id"])["restore"]["16"] == "skipped_stale"
    assert not any(path == "/lights/16/state" for _, path, _, _ in r.rb.writes[at:])


def test_reconcile_persists_the_switch_stop_stamp_for_a_later_stop(sequence, monkeypatch):
    """Reconcile journals `reconciling` for a switch-stopped op, then its restore refuses (an
    entertainment stream holds the lights). A later Stop must still restore deferred, not overwrite the manual change."""
    r, eng, svc = sequence
    receipt = install(sequence)
    op, _ = stopped(sequence, receipt)
    r.rb.dump["lights"]["8"]["state"]["bri"] = 77
    from hue_bridge_ui.stream.lifecycle import Obs
    observe = eng._observe
    monkeypatch.setattr(eng, "_observe", lambda *args: Obs.foreign_ours)
    with pytest.raises(WriteRefused, match="sequence_restore_slot_busy"):
        svc.reconcile()
    assert eng.v2.store.op(op["op_id"])["state"] == "reconciling"
    monkeypatch.setattr(eng, "_observe", observe)
    at = len(r.rb.writes)
    assert svc.stop(op["op_id"], "ace")["restore"]["8"] == "skipped_stale"
    assert not any(path == "/lights/8/state" for _, path, _, _ in r.rb.writes[at:])


def test_activation_marks_use_the_trigger_counter_not_the_second(sequence):
    """Timestamp collision (follow-up): run 2 starts and fires its entry colour rule in the same second
    run 1 fired it, so `lasttriggered` is unchanged. The counter advanced: the command is this run's, and a light
    still showing it is restored (not skipped as stale)."""
    r, eng, svc = sequence
    receipt = _install_spec(sequence, Sequence((Step((0.3, 0.3), 60), Step((0.5, 0.4), 180)), 4, "85", loop=False))
    first = svc.start_sequence(r.w.bridge_id, receipt.receipt_id, "ace")
    r.rb.advance(0.2)
    svc.stop(first["op_id"], "ace")
    rid = next(o.addr.id for o in receipt.ops if o.addr.cls is Class.rules and
               r.rb.dump["rules"][o.addr.id]["timestriggered"])
    before = dict(r.rb.dump["rules"][rid])
    op = svc.start_sequence(r.w.bridge_id, receipt.receipt_id, "ace")
    r.rb.advance(0.2)
    after = r.rb.dump["rules"][rid]
    assert after["lasttriggered"] == before["lasttriggered"] and after["timestriggered"] > before["timestriggered"]
    switch(r.rb.ext_set, receipt, False)
    stamp = r.rb.dump["sensors"][armed(receipt)]["state"]["lastupdated"]
    eng._now = lambda: datetime.fromisoformat(stamp).replace(tzinfo=UTC).timestamp() + 1
    svc.reconcile()
    assert eng.v2.store.op(op["op_id"])["restore"] == {"16": "ok", "27": "ok"}
