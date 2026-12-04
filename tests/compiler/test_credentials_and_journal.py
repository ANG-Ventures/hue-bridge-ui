"""Credentials, the cycle graph, cleanup and the harness: one reproducing test per group, each RED before its
fix.

  1  credentials never persist
  2  derived cycle graph + install-time check
  3  explicit cleanup_pending
  4  unknown keys refused everywhere
  5  harness cannot report green over dirt
"""

from __future__ import annotations

import copy
import json
import random
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from hue_bridge_ui.backend import CompileError, Reason
from hue_bridge_ui.backend.hue_v1_rules import compiler as comp
from hue_bridge_ui.backend.hue_v1_rules.compiler import compile_automation
from hue_bridge_ui.core.address import Class
from hue_bridge_ui.core.receipts import OpKind, OpOutcome, RecordKind
from hue_bridge_ui.model.automation import (
    Automation, Behavior, Button, FlagIs, GroupPower, ModelError, Raw, RunAutomation, SetFlag, SetGroup, SetVirtual,
    Virtual, VirtualFlag, VirtualIs, VirtualValue, from_json, to_json,
)
from tests._fixtures import DEV_BRIDGE
from hue_bridge_ui.writer.errors import WriteFailed
from hue_bridge_ui.writer import journal as jmod
from hue_bridge_ui.writer.journal import Journal, ReceiptStore
from tests.compiler import conftest as cconf
from tests.compiler.harness import GOLDEN_COUNT, load_goldens, resolve
from tests.compiler.rulesim import RuleBridge
from tests.compiler.test_install import R, _plan, _sw, r  # noqa: F401  (r is the fixture)
from tests.compiler.test_model_detached_json import _refuses_cycle, _view


def _one_rule(sw: str, aid: str = "one") -> Automation:
    return Automation(aid, aid, (Behavior(Button(sw, 1), (SetGroup("82", on=True),)),))


# ======================================================================== 1  credentials
def test_raw_address_is_username_free_at_construction() -> None:
    key = "A" * 40
    raw = Raw(f"/api/{key}/groups/82/action", {"on": True})
    assert raw.address == "/groups/82/action"
    doc = to_json(Automation("t", "t", (Behavior(Button("24", 1), (raw,)),)))
    assert key not in json.dumps(doc)


def test_from_json_normalises_raw_addresses() -> None:
    key = "b" * 40
    a = from_json({"id": "t", "name": "t", "programs": [
        {"kind": "behavior", "trigger": {"kind": "button", "sensor": "24", "button": 1},
         "actions": [{"kind": "raw", "address": f"/api/{key}/groups/82/action", "body": {"on": True}}]}]})
    assert key not in json.dumps(to_json(a))


def test_pasted_authenticated_address_never_reaches_disk(r: R) -> None:
    key = r.keyfile.read_text().strip()
    sw = _sw(r)
    src = Automation("t", "t", (Behavior(Button(sw, 1), (Raw(f"/api/{key}/groups/82/action", {"on": True}),)),))
    rec = r.be.install(_plan(r, src))
    r.be.uninstall(rec)
    bak = r.w.store.backup(r.tmp / "backup" / "s.db")
    for f in [r.tmp / "j" / "j.jsonl", r.tmp / "s.db", bak, *r.tmp.glob("s.db*")]:
        assert key.encode() not in f.read_bytes(), f


@pytest.mark.parametrize("payload", [
    {"automation": {"address": "/api/" + "Z" * 24 + "/lights/8/state"}},
    {"x": ["/api/abcdefghij-klmnopqrstu/groups/1"]},
])
def test_journal_refuses_an_api_username(tmp_path: Any, payload: dict[str, Any]) -> None:
    j = Journal(tmp_path / "j.jsonl")
    with pytest.raises(jmod.PersistRefused):
        j.append(RecordKind.intent, payload)
    assert not (tmp_path / "j.jsonl").exists() or (tmp_path / "j.jsonl").read_text() == ""


def test_journal_refuses_a_known_key_anywhere(tmp_path: Any) -> None:
    secret = "k" * 40
    j = Journal(tmp_path / "j.jsonl", forbid=frozenset({secret}))
    with pytest.raises(jmod.PersistRefused):
        j.append(RecordKind.intent, {"name": f"x {secret} y"})
    j.append(RecordKind.intent, {"name": "fine"})


def test_store_refuses_a_key_in_a_record(tmp_path: Any) -> None:
    from hue_bridge_ui.core.receipts import next_record
    s = ReceiptStore(tmp_path / "s.db")
    rec = next_record(None, RecordKind.intent, {"path": "/api/" + "Q" * 30 + "/lights/1"})
    with pytest.raises(jmod.PersistRefused):
        s.apply(rec)


# ======================================================================== 2  cycle graph
def _foreign(conds: list[dict[str, Any]], acts: list[dict[str, Any]]) -> dict[str, Any]:
    return {"conditions": conds, "actions": acts}


def test_all_on_loop_through_a_foreign_rule_is_refused() -> None:
    f = _foreign([{"address": "/groups/82/state/all_on", "operator": "eq", "value": "false"},
                  {"address": "/groups/82/state/all_on", "operator": "dx"}],
                 [{"address": "/groups/82/action", "method": "PUT", "body": {"on": True}}])
    v = _view({"82": ["8"]}, ["8"], {"900": f})
    assert _refuses_cycle(Automation("t", "t", (Behavior(GroupPower("82", on=True), (SetGroup("82", on=False),)),)), v)


def test_bri_write_reaches_a_rule_on_light_bri() -> None:
    f = _foreign([{"address": "/lights/8/state/bri", "operator": "dx"}],
                 [{"address": "/groups/82/action", "method": "PUT", "body": {"on": False}}])
    v = _view({"82": ["8"]}, ["8"], {"900": f})
    a = Automation("t", "t", (Behavior(GroupPower("82", on=False), (SetGroup("82", on=True, bri=10),)),))
    assert _refuses_cycle(a, v)


def test_all_on_through_a_group_holding_the_light() -> None:
    """Light 8 on -> group 5 (8 + 3) all_on may change -> foreign turns 82 off -> ours turns 8 on.
    (Not a self-loop: ours only fires on 82 going OFF and only turns a light ON.)"""
    from hue_bridge_ui.model.automation import SetLight
    f = _foreign([{"address": "/groups/5/state/all_on", "operator": "dx"}],
                 [{"address": "/groups/82/action", "method": "PUT", "body": {"on": False}}])
    v = _view({"82": ["8"], "5": ["8", "3"]}, ["3", "8"], {"900": f})
    assert _refuses_cycle(Automation("t", "t", (Behavior(GroupPower("82", on=False), (SetLight("8", on=True),)),)), v)


def test_unrelated_group_all_on_does_not_falsely_close_a_loop() -> None:
    f = _foreign([{"address": "/groups/5/state/all_on", "operator": "dx"}],
                 [{"address": "/groups/82/action", "method": "PUT", "body": {"on": True}}])
    v = _view({"82": ["8"], "5": ["3"]}, ["3", "8"], {"900": f})
    compile_automation(Automation("t", "t", (Behavior(GroupPower("82", on=True), (SetGroup("82", on=False),)),)), v)


def _readable() -> list[tuple[Class, tuple[str, ...], str]]:
    readable = getattr(comp, "READABLE", {(Class.sensors, ("state",)): {"<no READABLE table>"}})
    return [(cls, sub, f) for (cls, sub), fs in readable.items() for f in sorted(fs)]


@pytest.mark.parametrize("cls,sub,field", _readable(), ids=lambda x: str(x))
def test_every_readable_field_has_an_entry(cls: Class, sub: tuple[str, ...], field: str) -> None:
    """Every condition field the cycle graph can read is either produced by some write in the ONE
    effect table or declared external-only (no rule action can change it)."""
    produced = {(c, s, f) for (c, _, _), outs in comp.produced_fields().items() for (c, s, f) in outs}
    assert (cls, sub, field) in produced or (cls, sub, field) in comp.EXTERNAL_ONLY, (cls, sub, field)


def test_readable_covers_every_condition_shape_refs_accepts() -> None:
    from hue_bridge_ui.core.refs import COMPILED_CONDITIONS
    for cls, subs in COMPILED_CONDITIONS.items():
        for sub, fs in subs.items():
            if cls is Class.config:
                continue
            assert fs <= comp.READABLE[(cls, sub)], (cls, sub, fs - comp.READABLE[(cls, sub)])


def test_every_allowlisted_write_key_has_a_table_row() -> None:
    from hue_bridge_ui.core.refs import COMPILED_ACTIONS
    for (cls, sub), keys in COMPILED_ACTIONS.items():
        for k in keys:
            assert k in comp.EFFECT_TABLE[(cls, sub)], (cls, sub, k)


def test_two_separately_compiled_plans_cannot_form_a_loop(r: R) -> None:
    view = r.be.view(DEV_BRIDGE)
    a = r.be.compile(Automation("a", "a", (Behavior(GroupPower("82", on=True), (SetGroup("82", on=False),)),)), view)
    b = r.be.compile(Automation("b", "b", (Behavior(GroupPower("82", on=False), (SetGroup("82", on=True),)),)), view)
    r.be.install(a)
    before = r.ours_on_bridge()
    n = len(r.rb.writes)
    with pytest.raises(CompileError) as e:
        r.be.install(b)
    assert e.value.reason is Reason.CYCLE
    assert r.ours_on_bridge() == before and len(r.rb.writes) == n, "nothing of B was written"


def test_foreign_rule_added_after_compile_is_caught_at_install(r: R) -> None:
    sw = _sw(r, "CLIPGenericStatus")
    plan = r.be.compile(Automation("c", "c", (Behavior(VirtualValue(sw, 1), (SetGroup("82", on=False),)),)),
                        r.be.view(DEV_BRIDGE))
    rid = str(max(int(k) for k in r.rb.dump["rules"]) + 1)
    r.rb.dump["rules"][rid] = {"name": "foreign", "owner": "someoneelse", "status": "disabled", "recycle": False,
                               "created": "2026-10-31T00:00:00", "lasttriggered": "none", "timestriggered": 0,
                               "conditions": [{"address": "/groups/82/state/all_on", "operator": "eq", "value": "false"},
                                              {"address": "/groups/82/state/all_on", "operator": "dx"}],
                               "actions": [{"address": f"/sensors/{sw}/state", "method": "PUT", "body": {"status": 1}}]}
    with pytest.raises(CompileError) as e:
        r.be.install(plan)
    assert e.value.reason is Reason.CYCLE
    assert r.ours_on_bridge() == []


# ======================================================================== 3  cleanup_pending
def _drop_response(r: R, monkeypatch: pytest.MonkeyPatch, *, hide: bool) -> dict[str, Any]:
    """The first POST /rules lands on the bridge (through the proxy) and its response is lost on
    the way back to the writer (a transport error, not an error envelope). `hide`: the rule lands
    AFTER the writer's settle look, so it is invisible until `box["restore"]()`."""
    from hue_bridge_ui.bridge.client import BridgeError
    sess = r.w._session
    real = sess.send
    box: dict[str, Any] = {}

    def send(method: str, path: str, body: Any = None) -> Any:
        if method == "POST" and path == "/rules" and "done" not in box:
            box["done"] = True
            real(method, path, body)
            if hide:
                rid = max(r.rb.dump["rules"], key=int)
                box["rule"] = (rid, r.rb.dump["rules"].pop(rid))
            raise BridgeError("ReadTimeout on POST /rules")
        return real(method, path, body)

    def restore() -> None:
        rid, b = box["rule"]
        r.rb.dump["rules"][rid] = b
    box["restore"] = restore
    monkeypatch.setattr(sess, "send", send)
    return box


def test_landed_last_post_with_failed_rollback_is_reaped(r: R, monkeypatch: pytest.MonkeyPatch) -> None:
    """The only create lands (settled `ok`), the install still raises,
    and the rollback DELETE is rejected. A reopen + reap removes the live rule."""
    sw = _sw(r)
    plan = _plan(r, _one_rule(sw))
    _drop_response(r, monkeypatch, hide=False)
    r.rb.reject_next = lambda m, p, b: [{"error": {"type": 901, "address": p, "description": "internal"}}] \
        if m == "DELETE" else None
    with pytest.raises(WriteFailed) as e:
        r.be.install(plan)
    r.rb.reject_next = None
    rec = r.w.store.get(e.value.receipt_id)
    assert rec is not None and rec.source_snapshot.get("cleanup_pending") is True
    assert [o.outcome for o in rec.ops if o.kind is OpKind.create] == [OpOutcome.ok]
    assert r.ours_on_bridge(), "the enabled rule is still live"
    r.reopen()
    assert r.be.reap_partial(DEV_BRIDGE) == [e.value.receipt_id]
    assert r.ours_on_bridge() == []
    done = r.w.store.get(e.value.receipt_id)
    assert done is not None and done.source_snapshot.get("cleanup_pending") is False
    assert r.be.reap_partial(DEV_BRIDGE) == []


def test_all_unknown_install_is_resolved_and_reaped(r: R, monkeypatch: pytest.MonkeyPatch) -> None:
    """The create is `unknown` (it landed after the writer looked). Reap resolves it
    BEFORE deciding eligibility, then deletes it."""
    sw = _sw(r)
    box = _drop_response(r, monkeypatch, hide=True)
    with pytest.raises(WriteFailed) as e:
        r.be.install(_plan(r, _one_rule(sw)))
    rec = r.w.store.get(e.value.receipt_id)
    assert rec is not None and [o.outcome for o in rec.ops] == [OpOutcome.unknown]
    assert rec.source_snapshot.get("cleanup_pending") is True, "unknown create: not confirmed gone"
    box["restore"]()  # the POST lands
    assert r.ours_on_bridge()
    assert r.be.reap_partial(DEV_BRIDGE) == [e.value.receipt_id]
    assert r.ours_on_bridge() == []


def test_marker_is_set_before_the_rollback(r: R, monkeypatch: pytest.MonkeyPatch) -> None:
    sw = _sw(r)
    plan = _plan(r, _one_rule(sw))
    seen: list[Any] = []
    orig = r.be._cleanup

    def spy(w: Any, rid: str) -> Any:
        rec = w.store.get(rid)
        seen.append(None if rec is None else rec.source_snapshot.get("cleanup_pending"))
        return orig(w, rid)
    monkeypatch.setattr(r.be, "_cleanup", spy)
    _drop_response(r, monkeypatch, hide=False)
    with pytest.raises(WriteFailed):
        r.be.install(plan)
    assert seen == [True]
    assert r.ours_on_bridge() == []


def test_a_complete_install_never_carries_the_marker(r: R) -> None:
    rec = r.be.install(_plan(r, _one_rule(_sw(r))))
    assert "cleanup_pending" not in rec.source_snapshot
    assert r.be.reap_partial(DEV_BRIDGE) == []


# ======================================================================== 4  unknown keys
def _golden_docs() -> list[tuple[str, dict[str, Any]]]:
    out = []
    for g in load_goldens():
        ids = {k: str(900 + i) for i, k in enumerate(g.get("standins") or {})}
        ids |= {f"scene:{k}": f"Sc{k}" for k in g.get("scenes") or {}}
        out.append((g["_file"], json.loads(json.dumps(resolve(g["source"], ids, datetime(2026, 10, 31, 12, 0, 0))))))
    return out


def _objects(x: Any, path: str = "$") -> list[str]:
    out = []
    if isinstance(x, dict):
        out.append(path)
        for k, v in x.items():
            if k not in ("body",):  # a raw action's body is opaque v1 JSON, validated by the compiler
                out += _objects(v, f"{path}.{k}")
    elif isinstance(x, list):
        for i, v in enumerate(x):
            out += _objects(v, f"{path}[{i}]")
    return out


def _at(doc: Any, path: str) -> Any:
    import re
    cur = doc
    for tok in re.findall(r"\.([A-Za-z_]+)|\[(\d+)\]", path):
        cur = cur[tok[0]] if tok[0] else cur[int(tok[1])]
    return cur


@pytest.mark.parametrize("name,doc", _golden_docs(), ids=lambda x: x if isinstance(x, str) else "")
def test_an_unknown_key_at_any_level_is_refused(name: str, doc: dict[str, Any]) -> None:
    from_json(doc)  # the golden itself is valid
    rnd = random.Random(name)
    paths = _objects(doc)
    assert len(paths) >= 3
    for p in paths:
        d = copy.deepcopy(doc)
        _at(d, p)["x" + "".join(rnd.choice("abcdefgh") for _ in range(6))] = rnd.choice([1, "x", None, [], {}])
        with pytest.raises(ModelError):
            from_json(d)


def test_misspelled_restrictions_key_is_refused() -> None:
    with pytest.raises(ModelError):
        from_json({"id": "t", "name": "t", "programs": [
            {"kind": "behavior", "trigger": {"kind": "button", "sensor": "24", "button": 1},
             "actions": [{"kind": "set_group", "group": "82", "on": True}],
             "restrctions": [{"kind": "time_window", "start": "09:00:00", "end": "17:00:00"}]}]})


_V = (Virtual("x"), Virtual("f", flag=True))


@pytest.mark.parametrize("prog", [
    Behavior(Button("24", 1), (SetFlag("@x", True),)),                 # flag write on a status virtual
    Behavior(Button("24", 1), (RunAutomation("@x", True),)),           # run gate on a status virtual
    Behavior(Button("24", 1), (SetVirtual("@f", 2),)),                 # status write on a flag virtual
    Behavior(VirtualValue("@f", 1), (SetGroup("82", on=True),)),       # status trigger on a flag virtual
    Behavior(VirtualFlag("@x"), (SetGroup("82", on=True),)),           # flag trigger on a status virtual
    Behavior(Button("24", 1), (SetGroup("82", on=True),), (VirtualIs("@f", "eq", 1),)),
    Behavior(Button("24", 1), (SetGroup("82", on=True),), (FlagIs("@x", True),)),
], ids=["setflag-status", "run-status", "setvirtual-flag", "vvalue-flag", "vflag-status", "vis-flag", "flagis-status"])
def test_virtual_type_mismatch_is_refused(prog: Behavior) -> None:
    v = _view({"82": ["8"]}, ["8"])
    from hue_bridge_ui.core.address import Resource
    res = dict(v.resources)
    res[(Class.sensors, "24")] = Resource(Class.sensors, "24", {"name": "sw", "type": "ZLLSwitch", "state": {}})
    v = type(v)(v.bridge_id, res, v.capabilities, v.our_key_tokens, v.receipts, v.localtime)
    with pytest.raises(CompileError) as e:
        compile_automation(Automation("t", "t", (prog,), virtuals=_V), v)
    assert e.value.reason is Reason.UNSUPPORTED


# ======================================================================== 5  harness verdict
def _session(mode: str = "acceptance") -> Any:
    return SimpleNamespace(config=SimpleNamespace(getoption=lambda k: mode), exitstatus=0)


def _green() -> dict[str, Any]:
    return {"tier": "live", "goldens": [SimpleNamespace(ok=True, golden=g["_file"].removesuffix(".json")) for g in load_goldens()], "unexplained": [], "swept": [],
            "standins_left": [], "light_restored": True}


def test_green_teardown_keeps_exit_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cconf, "RESULTS", _green())
    s = _session()
    cconf.pytest_sessionfinish(s, 0)
    assert s.exitstatus == 0


@pytest.mark.parametrize("dirt", [
    {"swept": ["reverted rc_1 auto:x", "FAILED rc_2 auto:y: refused"]},
    {"swept": ["FAILED leftover /rules/9: refused"]},
    {"standins_left": ["delete /sensors/99: boom"]},
    {"light_restore_error": "light 8 reads on=true after restore"},
])
def test_dirty_teardown_fails_the_session(monkeypatch: pytest.MonkeyPatch, capsys: Any, dirt: dict[str, Any]) -> None:
    monkeypatch.setattr(cconf, "RESULTS", {**_green(), **dirt})
    s = _session()
    cconf.pytest_sessionfinish(s, 0)
    assert s.exitstatus == pytest.ExitCode.TESTS_FAILED
    out = capsys.readouterr()
    assert "teardown" in (out.out + out.err)


def test_repeated_disable_keeps_the_held_value() -> None:
    rb = RuleBridge.__new__(RuleBridge)
    rb.dump = {"sensors": {"5": {"type": "CLIPGenericStatus", "state": {"status": 3}, "config": {"on": True}}}}
    rb.held, rb.changed_at, rb.now = {}, {}, 0.0
    rb.localtime = lambda: "2026-10-31T12:00:00"  # type: ignore[method-assign]
    rb._set_sensor("5", "config", {"on": False})
    rb._set_sensor("5", "config", {"on": False})
    rb._set_sensor("5", "config", {"on": True})
    assert rb.dump["sensors"]["5"]["state"]["status"] == 3
