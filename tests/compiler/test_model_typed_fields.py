"""Model typed fields and related findings: one reproducing test per finding, each RED before its fix.

  model: typed fields are validated, never coerced
  cycle graph: each action is its own mutation
  cycle graph: a lightlevel write derives dark/daylight
  delayed stages carry the run gate, not activation restrictions
  reap deletes only the receipt's OWN outstanding creates
  a failed install whose rollback failed is reaped later
  an externally disabled rule is drift; only our disable is quiet
"""

from __future__ import annotations

import json
import typing
from dataclasses import fields
from typing import Any

import pytest

from hue_bridge_ui.backend import CompileError, Reason
from hue_bridge_ui.backend.hue_v1_rules.compiler import compile_automation
from hue_bridge_ui.core.address import Class
from hue_bridge_ui.core.receipts import Receipt
from hue_bridge_ui.model import automation as m
from hue_bridge_ui.model.automation import (
    Automation, Behavior, Button, Dark, GroupIs, ModelError, SetFlag, SetGroup, SetVirtual, Virtual, VirtualValue,
    Wait, from_json, to_json,
)
from hue_bridge_ui.writer.errors import WriteFailed
from tests.compiler.test_install import R, _cycle, _plan, _sw, r  # noqa: F401  (r is the fixture)
from tests.compiler.test_model_detached_json import _refuses_cycle, _view
from tests._fixtures import DEV_BRIDGE

BASE: dict[str, Any] = {"id": "a", "name": "A", "programs": [
    {"kind": "behavior", "trigger": {"kind": "button", "sensor": "1", "button": 1},
     "actions": [{"kind": "set_group", "group": "82", "on": True}]}]}


# ------------------------------------------------------------------ model: typed, not coerced
@pytest.mark.parametrize("doc", [
    {"id": None}, {"id": 7}, {"name": None}, {"name": 3},
    {"version": 1.9}, {"version": None}, {"version": "1"}, {"version": True},
])
def test_from_json_refuses_wrongly_typed_identity_and_version(doc: dict[str, Any]) -> None:
    d = dict(BASE)
    d.update(doc)
    with pytest.raises(ModelError):
        from_json(d)


def test_from_json_refuses_a_missing_id() -> None:
    with pytest.raises(ModelError):
        from_json({k: v for k, v in BASE.items() if k != "id"})


def _bool_fields() -> list[tuple[str, type[Any], str]]:
    out = []
    for kind, cls in m._KINDS.items():
        hints = typing.get_type_hints(cls, dict(vars(m)))
        for f in fields(cls):
            if hints[f.name] in (bool, bool | None):
                out.append((kind, cls, f.name))
    return out


@pytest.mark.parametrize("kind,cls,name", _bool_fields(), ids=lambda x: x if isinstance(x, str) else "")
@pytest.mark.parametrize("bad", ["false", 0, 1, "true"])
def test_every_boolean_field_refuses_a_non_bool(kind: str, cls: type[Any], name: str, bad: object) -> None:
    """Property over EVERY leaf class: a bool field given a string or an
    int is a ModelError through `from_json`, never a truthiness the compiler emits."""
    good = _valid_leaf(kind)
    good[name] = bad
    with pytest.raises(ModelError):
        m._leaf_from_json(good, list(m._KINDS.values()))


@pytest.mark.parametrize("kind,cls,name", [x for x in _bool_fields() if x[1] in (m.SetFlag, m.EnableSensor,
                                                                                   m.RunAutomation, m.GroupIs)])
def test_required_booleans_refuse_none(kind: str, cls: type[Any], name: str) -> None:
    good = _valid_leaf(kind)
    good[name] = None
    with pytest.raises(ModelError):
        m._leaf_from_json(good, list(m._KINDS.values()))


def test_set_flag_none_is_refused_so_export_reimports() -> None:
    with pytest.raises(ModelError):
        SetFlag("2", None)  # type: ignore[arg-type]


def test_group_is_string_false_is_refused() -> None:
    d = json.loads(json.dumps(BASE))
    d["restrictions"] = [{"kind": "group_is", "group": "82", "on": "false"}]
    with pytest.raises(ModelError):
        from_json(d)


_VALID: dict[str, dict[str, Any]] = {
    "button": {"sensor": "1", "button": 1}, "rotary": {"sensor": "1"}, "presence": {"sensor": "1"},
    "dark": {"sensor": "1"}, "daylight": {"sensor": "1"}, "group_power": {"group": "1"},
    "virtual_value": {"sensor": "1", "value": 1}, "virtual_flag": {"sensor": "1"},
    "time_window": {"start": "01:00:00", "end": "02:00:00"}, "group_is": {"group": "1", "on": True},
    "presence_is": {"sensor": "1", "present": True}, "dark_is": {"sensor": "1", "dark": True},
    "daylight_is": {"sensor": "1", "daylight": True}, "virtual_is": {"sensor": "1", "op": "eq", "value": 1},
    "flag_is": {"sensor": "1", "flag": True}, "recall_scene": {"group": "1", "scene": "s"},
    "set_group": {"group": "1", "on": True}, "set_light": {"light": "1", "on": True},
    "step_group": {"group": "1", "bri_inc": 1}, "toggle": {"group": "1"}, "fade_off": {"group": "1"},
    "alert": {"group": "1"}, "enable_sensor": {"sensor": "1", "on": True},
    "set_virtual": {"sensor": "1", "value": 1}, "set_flag": {"sensor": "1", "flag": True},
    "run_automation": {"gate_sensor": "1", "run": True}, "wait": {"seconds": 1},
    "raw": {"address": "/groups/1/action", "body": {"on": True}},
    "at": {"time": "06:30:00"}, "on": {"datetime": "2026-11-03T06:30:00"}, "every": {"interval_s": 60},
}


def _valid_leaf(kind: str) -> dict[str, Any]:
    return {"kind": kind, **_VALID[kind]}


def test_every_kind_has_a_valid_fixture() -> None:
    assert set(_VALID) == set(m._KINDS)
    for k in _VALID:
        m._leaf_from_json(_valid_leaf(k), list(m._KINDS.values()))


# ------------------------------------------------------------------ cycle graph
def test_intermediate_write_of_an_action_list_still_triggers() -> None:
    # the original repro, minus its leading Wait (the model refuses a wait that does not sit between
    # actions); the loop is the same: a=1 -> b=1 (then b=0) -> a=1 -> ...
    a = Automation("t", "t", (Behavior(VirtualValue("@a", 1), (SetVirtual("@b", 1), SetVirtual("@b", 0))),
                              Behavior(VirtualValue("@b", 1), (SetVirtual("@a", 0), Wait(2), SetVirtual("@a", 1)))),
                   virtuals=(Virtual("a"), Virtual("b")))
    assert _refuses_cycle(a, _view({"82": ["8"]}, ["8"]))


def test_lightlevel_write_derives_dark_and_daylight() -> None:
    from hue_bridge_ui.core.address import Resource
    v = _view({"82": ["8"]}, ["8"], {
        "900": {"conditions": [{"address": "/groups/82/state/any_on", "operator": "eq", "value": "true"},
                               {"address": "/groups/82/state/any_on", "operator": "dx"}],
                "actions": [{"address": "/sensors/90/state", "method": "PUT", "body": {"lightlevel": 30000}}]},
        "901": {"conditions": [{"address": "/groups/82/state/any_on", "operator": "eq", "value": "false"},
                               {"address": "/groups/82/state/any_on", "operator": "dx"}],
                "actions": [{"address": "/sensors/90/state", "method": "PUT", "body": {"lightlevel": 0}}]}})
    res = dict(v.resources)
    res[(Class.sensors, "90")] = Resource(Class.sensors, "90", {
        "name": "lux", "type": "CLIPLightLevel", "owner": "key:0face2cf", "config": {"tholddark": 16000,
                                                                                     "tholdoffset": 7000},
        "state": {"lightlevel": 0, "dark": True, "daylight": False}})
    from dataclasses import replace
    v = replace(v, resources=res)
    a = Automation("t", "t", (Behavior(Dark("90", True), (SetGroup("82", on=True),)),
                              Behavior(Dark("90", False), (SetGroup("82", on=False),))))
    assert _refuses_cycle(a, v)


# ------------------------------------------------------------------ continuations
def test_delayed_stage_carries_only_the_run_gate() -> None:
    a = Automation("a", "A", (Behavior(Button("1", 1), (SetGroup("82", on=True), Wait(3), SetGroup("82", on=False))),),
                   restrictions=(GroupIs("82", False),), gated=True)
    v = _view({"82": ["8"]}, ["8"])
    from hue_bridge_ui.core.address import Resource
    res = dict(v.resources)
    res[(Class.sensors, "1")] = Resource(Class.sensors, "1", {"name": "sw", "type": "ZLLSwitch", "owner": "x",
                                                              "state": {"buttonevent": 1002}})
    from dataclasses import replace
    plan = compile_automation(a, replace(v, resources=res))
    rules = {op.body["name"].split()[-1]: op.body for op in plan.rules}
    stage0 = [c["address"] for c in rules["r0"]["conditions"]]
    stage1 = [c["address"] for c in rules["r1"]["conditions"]]
    assert "/groups/82/state/any_on" in stage0  # activation restriction on the trigger
    assert "/groups/82/state/any_on" not in stage1, stage1  # ... never on the continuation
    assert any(x.endswith("/state/flag") and "gate" in x for x in stage1), stage1  # the gate still is


def test_delayed_off_runs_offline(r: R) -> None:  # executed on the rule engine
    sw = _sw(r)
    a = Automation("w", "w", (Behavior(Button(sw, 1), (SetGroup("82", on=True), Wait(3), SetGroup("82", on=False))),),
                   restrictions=(GroupIs("82", False),))
    r.be.install(_plan(r, a))
    assert r.rb.dump["groups"]["82"]["state"]["any_on"] is False
    r.rb.advance(1.0)
    r.rb.ext_set(sw, {"buttonevent": 1002})
    assert r.rb.dump["groups"]["82"]["state"]["any_on"] is True
    r.rb.advance(4.0)
    assert r.rb.dump["groups"]["82"]["state"]["any_on"] is False


def test_compile_error_reason_still_stable() -> None:
    assert Reason.CYCLE.value == "CYCLE" and issubclass(CompileError, Exception)


# ------------------------------------------------------------------ cleanup scope + failed installs
def _crash_install(r: R, src: Automation) -> None:
    import signal
    import subprocess
    import sys
    from tests._fixtures import REPO
    from tests.compiler.test_install import CHILD
    plan = _plan(r, src)
    r.w.close()
    pf = r.tmp / "plan.json"
    pf.write_text(json.dumps({"automation_id": plan.automation_id, "snapshot": dict(plan.source_snapshot),
                              "ops": [{"cls": o.addr.cls.value, "id": o.addr.id, "body": dict(o.body)}
                                      for o in plan.ops]}))
    code = CHILD.format(repo=str(REPO), bid=DEV_BRIDGE, key=str(r.keyfile), journal=str(r.tmp / "j" / "j.jsonl"),
                        db=str(r.tmp / "s.db"), ca=str(r.pki.ca), port=r.port, plan=str(pf))
    p = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
    assert p.returncode == -signal.SIGKILL, p.stderr
    r.reopen()


def test_reap_never_deletes_a_reused_id_owned_by_another_install(r: R) -> None:
    sw = _sw(r)
    _crash_install(r, _cycle(sw))  # A: 2 memory sensors + 1 rule landed, then SIGKILL
    a_rules = [i for c, i in r.ours_on_bridge() if c == "rules"]
    assert len(a_rules) == 1
    (rid,) = a_rules
    del r.rb.dump["rules"][rid]  # deleted in the Hue app
    b = r.be.install(_plan(r, Automation("bb", "bb", (Behavior(Button(sw, 2), (SetGroup("82", on=True),)),))))
    assert [o.addr.id for o in b.ops if o.addr.cls is Class.rules] == [rid], "the bridge reused the id"
    r.be.reap_partial(DEV_BRIDGE)
    assert rid in r.rb.dump["rules"], "reap deleted B's rule at the reused id"
    assert r.rb.dump["rules"][rid]["status"] == "enabled"
    # A's sensors gone, B's rule and bundle kept
    assert [c for c, _ in r.ours_on_bridge()] == ["resourcelinks", "rules"], r.ours_on_bridge()
    assert {i for c, i in r.ours_on_bridge() if c == "resourcelinks"} == \
        {o.addr.id for o in b.ops if o.addr.cls is Class.resourcelinks}


def test_failed_install_whose_rollback_failed_is_reaped_later(r: R) -> None:
    sw = _sw(r)
    plan = _plan(r, _cycle(sw))
    n = {"posts": 0, "deletes": 0}

    def reject(method: str, path: str, body: Any) -> Any:
        if method == "POST" and path == "/rules":
            n["posts"] += 1
            if n["posts"] == 2:
                return [{"error": {"type": 301, "address": "/rules", "description": "rules table full"}}]
        if method == "DELETE":
            n["deletes"] += 1
            if n["deletes"] == 1:
                return [{"error": {"type": 901, "address": path, "description": "internal error"}}]
        return None
    r.rb.reject_next = reject
    with pytest.raises(WriteFailed):
        r.be.install(plan)
    r.rb.reject_next = None
    assert r.ours_on_bridge(), "the failed rollback should have left something behind"
    assert any(k == "install_cleanup_failed" for k, _, _ in r.alerts), r.alerts
    r.reopen()
    assert r.w.recovered == []
    assert len(r.be.reap_partial(DEV_BRIDGE)) == 1
    assert r.ours_on_bridge() == []
    assert r.be.reap_partial(DEV_BRIDGE) == []
    assert r.px.unexplained() == []


def test_complete_install_is_never_reaped(r: R) -> None:
    sw = _sw(r)
    rec = r.be.install(_plan(r, _cycle(sw)))
    assert r.be.reap_partial(DEV_BRIDGE) == []
    assert len(r.ours_on_bridge()) == len([o for o in rec.ops])


# ------------------------------------------------------------------ disable provenance
def test_externally_disabled_rule_is_drift(r: R) -> None:
    sw = _sw(r)
    rec = r.be.install(_plan(r, Automation("x", "x", (Behavior(Button(sw, 1), (SetGroup("82", on=True),)),))))
    (rid,) = [o.addr.id for o in rec.ops if o.addr.cls is Class.rules]
    r.rb.dump["rules"][rid]["status"] = "disabled"  # another client
    n = len(r.rb.writes)
    drifts = r.be.check_drift(DEV_BRIDGE)
    assert len(drifts) == 1 and "status" in drifts[0].fields and not drifts[0].disabled, drifts
    assert any(k == "target_drift" for k, _, _ in r.alerts)
    assert len(r.rb.writes) == n, "already disabled: nothing to write"


def test_our_own_drift_disable_is_alerted_once(r: R) -> None:
    sw = _sw(r)
    rec = r.be.install(_plan(r, Automation("y", "y", (Behavior(Button(sw, 1), (SetGroup("82", on=True),)),))))
    (rid,) = [o.addr.id for o in rec.ops if o.addr.cls is Class.rules]
    r.rb.dump["rules"][rid]["actions"] = [{"address": "/groups/0/action", "method": "PUT", "body": {"on": False}}]
    assert len(r.be.check_drift(DEV_BRIDGE)) == 1
    assert r.rb.dump["rules"][rid]["status"] == "disabled"
    assert r.be.check_drift(DEV_BRIDGE) == []
    assert [k for k, _, _ in r.alerts].count("target_drift") == 1
    _ = Receipt, to_json
