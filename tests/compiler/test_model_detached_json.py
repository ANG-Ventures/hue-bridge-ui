"""Model JSON detachment and related findings: one reproducing test per finding, each RED before its fix.

  model: nested JSON in `Raw.body` is shared with input / export
  model: `from_json` coerces non-bool `flag`/`gated` with bool()
  cycle graph drops an edge (light/group id collision; implicit group 0)
  inspect hides an install behind a PARTIAL revert
  check_drift judges (and disables) whichever rule now holds a reused id
  reap_partial forgets a recovered install after a second restart
  the live golden rig never checks group 82 == [light 8]
"""

from __future__ import annotations

import json
import random
import signal
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from hue_bridge_ui.backend import BridgeView, CompileError, Reason, ReceiptSnapshot
from hue_bridge_ui.backend.hue_v1_rules.compiler import compile_automation
from hue_bridge_ui.core.address import Address, Class, Resource
from hue_bridge_ui.core.receipts import Receipt
from hue_bridge_ui.model import automation as m
from hue_bridge_ui.model.automation import (
    Automation, Behavior, Button, GroupPower, ModelError, Raw, SetGroup, SetLight, Toggle, from_json, to_json,
)
from hue_bridge_ui.writer.allowlist import Allowlist
from tests._fixtures import DEV_BRIDGE
from hue_bridge_ui.writer.errors import WriteFailed
from tests._fixtures import REPO
from tests.compiler.harness import load_goldens, resolve
from tests.compiler.test_install import CHILD, R, _cycle, _plan, _sw, r  # noqa: F401  (r is the fixture)
from tests.fakebridge import PKI, serve, synthetic_key

CAPS = {"rules": {"available": 122, "conditions": {"available": 1076}, "actions": {"available": 799}},
        "sensors": {"available": 204}, "resourcelinks": {"available": 50}}


# ------------------------------------------------------------------ model immutability
def test_raw_body_is_detached_from_the_caller_input() -> None:
    body: dict[str, Any] = {"xy": [0.2, 0.3], "nested": {"k": [1]}}
    r_ = Raw("/groups/82/action", body)
    before = json.dumps(to_json(Automation("a", "A", (Behavior(Button("1", 1), (r_,)),))), sort_keys=True)
    body["xy"][0] = 0.8
    body["nested"]["k"].append(2)
    after = json.dumps(to_json(Automation("a", "A", (Behavior(Button("1", 1), (r_,)),))), sort_keys=True)
    assert after == before
    with pytest.raises(TypeError):
        r_.body["xy"] = 1  # type: ignore[index]


def test_exported_json_is_detached_from_the_source() -> None:
    r_ = Raw("/lights/8/state", {"xy": [0.2, 0.3]})
    a = Automation("a", "A", (Behavior(Button("1", 1), (r_,)),))
    d = to_json(a)
    d["programs"][0]["actions"][0]["body"]["xy"][0] = 0.9
    assert to_json(a)["programs"][0]["actions"][0]["body"]["xy"] == [0.2, 0.3]
    # and the exported body is plain JSON again (lists, dicts), whatever the frozen form is
    assert json.loads(json.dumps(to_json(a))) == to_json(a)


def _containers(x: Any, path: str = "") -> list[tuple[str, Any]]:
    out: list[tuple[str, Any]] = []
    if isinstance(x, dict):
        out.append((path, x))
        for k, v in x.items():
            out += _containers(v, f"{path}.{k}")
    elif isinstance(x, list):
        out.append((path, x))
        for i, v in enumerate(x):
            out += _containers(v, f"{path}[{i}]")
    return out


def _mutate(c: Any) -> None:
    if isinstance(c, dict):
        c["__poison__"] = 1
        for k in list(c):
            if k != "__poison__" and not isinstance(c[k], (dict, list)):
                c[k] = "POISON"
    else:
        c.append("POISON")
        if len(c) > 1 and not isinstance(c[0], (dict, list)):
            c[0] = "POISON"


@pytest.mark.parametrize("g", load_goldens(), ids=lambda g: g["_file"])
def test_no_container_of_input_or_export_aliases_the_source(g: dict) -> None:  # type: ignore[type-arg]
    """Property over every golden source + a Raw with nested JSON: mutating ANY dict/list of the
    input document, or of an exported document, never changes `to_json()` of the source."""
    from datetime import datetime
    ids = {k: str(900 + i) for i, k in enumerate(g.get("standins") or {})}
    ids |= {f"scene:{k}": f"Sc{k}" for k in g.get("scenes") or {}}
    src = resolve(g["source"], ids, datetime(2026, 10, 31, 12, 0, 0))
    src = json.loads(json.dumps(src))
    if src["programs"][0]["kind"] == "behavior":
        src["programs"][0].setdefault("actions", [])
        src["programs"][0]["actions"].append({"kind": "raw", "address": "/groups/82/action",
                                              "body": {"xy": [0.1, 0.2], "deep": {"l": [[1, 2]]}}})
    a = from_json(src)
    ref = json.dumps(to_json(a), sort_keys=True)
    for _, c in _containers(src):
        _mutate(c)
    assert json.dumps(to_json(a), sort_keys=True) == ref, "input aliasing"
    for i in range(len(_containers(to_json(a)))):
        d = to_json(a)
        _mutate(_containers(d)[i][1])
        assert json.dumps(to_json(a), sort_keys=True) == ref, f"export aliasing at {_containers(to_json(a))[i][0]}"


def test_model_has_no_shallow_copies() -> None:
    """AST lint: `dict(...)` / `list(...)` / `.copy()` on a value in hue_bridge_ui/model/ is a shallow copy;
    nested JSON goes through the one freeze/thaw pair."""
    import ast
    tree = ast.parse((REPO / "hue_bridge_ui" / "model" / "automation.py").read_text())
    bad = [n.lineno for n in ast.walk(tree) if isinstance(n, ast.Call) and (
        (isinstance(n.func, ast.Name) and n.func.id in ("dict", "list") and n.args)
        or (isinstance(n.func, ast.Attribute) and n.func.attr == "copy"))]
    assert bad == [], f"shallow copies at lines {bad}"


@pytest.mark.parametrize("doc", [
    {"virtuals": [{"name": "x", "flag": "false"}]},
    {"virtuals": [{"name": "x", "flag": 1}]},
    {"gated": "false"},
    {"gated": 0},
])
def test_from_json_refuses_non_bool_flags(doc: dict[str, Any]) -> None:
    base = {"id": "a", "name": "A", "programs": [{"kind": "behavior", "trigger": {"kind": "button", "sensor": "1",
                                                                                  "button": 1},
                                                  "actions": [{"kind": "set_group", "group": "82", "on": True}]}]}
    with pytest.raises(ModelError):
        from_json(base | doc)


# ------------------------------------------------------------------ cycle graph completeness
def _view(groups: dict[str, list[str]], lights: list[str], rules: dict[str, dict[str, Any]] | None = None) -> BridgeView:
    res: dict[tuple[Class, str], Resource] = {}
    for lid in lights:
        res[(Class.lights, lid)] = Resource(Class.lights, lid, {"name": f"l{lid}", "type": "Extended color light",
                                                                "state": {"on": False}})
    for gid, ls in groups.items():
        res[(Class.groups, gid)] = Resource(Class.groups, gid, {"name": f"g{gid}", "type": "Room", "lights": ls,
                                                                "state": {"any_on": False, "all_on": False}})
    for rid, body in (rules or {}).items():
        res[(Class.rules, rid)] = Resource(Class.rules, rid, {"owner": "key:0face2cf", "recycle": False,
                                                              "status": "enabled", "name": f"f{rid}", **body})
    return BridgeView(DEV_BRIDGE, res, CAPS, frozenset({"key:web"}), ReceiptSnapshot(), "")


def _refuses_cycle(a: Automation, v: BridgeView) -> bool:
    try:
        compile_automation(a, v)
    except CompileError as e:
        return e.reason is Reason.CYCLE
    return False


def test_light_and_group_with_the_same_id_keep_their_edge() -> None:
    v = _view({"8": ["8"]}, ["8"])
    a = Automation("t", "t", (Behavior(GroupPower("8", on=True), (SetLight("8", on=False),)),
                              Behavior(GroupPower("8", on=False), (SetLight("8", on=True),))))
    assert _refuses_cycle(a, v)


def test_implicit_group_0_expands_to_every_light() -> None:
    foreign = {"conditions": [{"address": "/groups/82/state/any_on", "operator": "eq", "value": "false"},
                              {"address": "/groups/82/state/any_on", "operator": "dx"}],
               "actions": [{"address": "/groups/0/action", "method": "PUT", "body": {"on": True}}]}
    v = _view({"82": ["8"]}, ["8"], {"900": foreign})
    assert (Class.groups, "0") not in v.resources
    a = Automation("t", "t", (Behavior(GroupPower("82", on=True), (SetGroup("82", on=False),)),))
    assert _refuses_cycle(a, v)


def test_group_0_action_of_ours_reaches_every_group() -> None:
    # /groups/0 as GET /groups/0 returns it (its `lights` list empty); compile only targets a group the
    # view holds, so the group is present here, and its membership still expands to every light
    v = _view({"82": ["8"], "5": ["3"], "0": []}, ["3", "8"])
    a = Automation("t", "t", (Behavior(GroupPower("5", on=True), (SetGroup("0", on=False),)),
                              Behavior(GroupPower("5", on=False), (SetGroup("0", on=True),))))
    assert _refuses_cycle(a, v)


@pytest.mark.parametrize("seed", range(40))
def test_planted_two_cycles_are_always_refused(seed: int) -> None:
    """Random small bridges with light/group id collisions (and sometimes a foreign group-0 rule):
    a planted 2-cycle through power is refused every time; the acyclic control compiles."""
    rnd = random.Random(seed)
    ids = [str(i) for i in range(1, 7)]
    lights = rnd.sample(ids, 4)
    groups: dict[str, list[str]] = {}
    for gid in rnd.sample(ids, 3):  # group ids drawn from the light id space on purpose
        groups[gid] = rnd.sample(lights, rnd.randint(1, 2))
    gid = rnd.choice(sorted(groups))
    lid = rnd.choice(groups[gid])
    rules: dict[str, dict[str, Any]] = {}
    via_group0 = seed % 3 == 0
    if via_group0:
        # foreign: group `gid` goes off -> /groups/0 on; ours only turns it off
        rules["900"] = {"conditions": [{"address": f"/groups/{gid}/state/any_on", "operator": "eq", "value": "false"},
                                       {"address": f"/groups/{gid}/state/any_on", "operator": "dx"}],
                        "actions": [{"address": "/groups/0/action", "method": "PUT", "body": {"on": True}}]}
        a = Automation("t", "t", (Behavior(GroupPower(gid, on=True), (SetLight(lid, on=False),)),))
    else:
        a = Automation("t", "t", (Behavior(GroupPower(gid, on=True), (SetLight(lid, on=False),)),
                                  Behavior(GroupPower(gid, on=False), (SetLight(lid, on=True),))))
    v = _view(groups, lights, rules)
    assert _refuses_cycle(a, v), (seed, groups, gid, lid, via_group0)
    # control: a light NOT in the group closes no loop
    other = [x for x in lights if x not in {y for ls in groups.values() for y in ls}]
    if other and not via_group0:
        ok = Automation("t", "t", (Behavior(GroupPower(gid, on=True), (SetLight(other[0], on=False),)),
                                   Behavior(GroupPower(gid, on=False), (SetLight(other[0], on=True),))))
        compile_automation(ok, v)


# ------------------------------------------------------------------ receipt identity
def _rule_of(rec: Receipt) -> list[str]:
    return [o.addr.id for o in rec.ops if o.addr.cls is Class.rules]


def test_partial_revert_does_not_hide_the_install(r: R) -> None:
    sw = _sw(r)
    a = r.be.install(_plan(r, Automation("p", "p", (Behavior(Button(sw, 1), (Toggle("82"),)),))))
    rids = _rule_of(a)
    assert len(rids) == 2
    n = {"d": 0}

    def reject(method: str, path: str, body: Any) -> Any:
        if method == "DELETE":
            n["d"] += 1
            if n["d"] == 3:  # the bundle, the first rule, then the second rule fails
                return [{"error": {"type": 901, "address": path, "description": "internal error"}}]
        return None
    r.rb.reject_next = reject
    with pytest.raises(WriteFailed):
        r.be.uninstall(a)
    r.rb.reject_next = None
    alive = [x for x in rids if x in r.rb.dump["rules"]]
    assert len(alive) == 1
    assert a.receipt_id in [x.receipt_id for x in r.be.inspect(DEV_BRIDGE) if isinstance(x, Receipt)]
    # the survivor still gets drift checks
    r.rb.dump["rules"][alive[0]]["actions"] = [{"address": "/groups/0/action", "method": "PUT", "body": {"on": False}}]
    drifts = r.be.check_drift(DEV_BRIDGE)
    assert [d.rule for d in drifts] == [f"/rules/{alive[0]}"], drifts


def test_drift_never_judges_a_reused_id_owned_by_another_receipt(r: R) -> None:
    sw = _sw(r)

    def one(n: str) -> Automation:
        return Automation(n, n, (Behavior(Button(sw, 1), (SetGroup("82", on=True),)),))
    a = r.be.install(_plan(r, one("aa")))
    (rid,) = _rule_of(a)
    del r.rb.dump["rules"][rid]  # deleted outside Hue Bridge UI: A's receipt stays unreverted
    b = r.be.install(_plan(r, one("bb")))
    assert _rule_of(b) == [rid], "the bridge reuses the id (Hue does: /rules/128 again and again)"
    n = len(r.rb.writes)
    drifts = r.be.check_drift(DEV_BRIDGE)
    assert drifts == [], drifts
    assert r.rb.dump["rules"][rid]["status"] == "enabled"
    assert len(r.rb.writes) == n
    assert not any(k == "target_drift" for k, _, _ in r.alerts)
    # B's own drift is still caught
    r.rb.dump["rules"][rid]["actions"] = [{"address": "/groups/0/action", "method": "PUT", "body": {"on": False}}]
    assert [d.receipt_id for d in r.be.check_drift(DEV_BRIDGE)] == [b.receipt_id]


def test_drift_on_a_reused_id_with_no_receipt_is_left_alone(r: R) -> None:
    sw = _sw(r)
    a = r.be.install(_plan(r, Automation("aa", "aa", (Behavior(Button(sw, 1), (SetGroup("82", on=True),)),))))
    (rid,) = _rule_of(a)
    # another app deletes it and creates its own rule at the same id
    r.rb.dump["rules"][rid] = {"name": "someone else", "owner": "key:0face2cf", "status": "enabled", "recycle": False,
                               "conditions": [], "actions": []}
    n = len(r.rb.writes)
    assert r.be.check_drift(DEV_BRIDGE) == []
    assert len(r.rb.writes) == n


# ------------------------------------------------------------------ durable partial-install reap
def test_partial_install_is_reaped_after_a_second_restart(r: R) -> None:
    sw = _sw(r)
    plan = _plan(r, _cycle(sw))
    r.w.close()
    pf = r.tmp / "plan.json"
    pf.write_text(json.dumps({"automation_id": plan.automation_id, "snapshot": dict(plan.source_snapshot),
                              "ops": [{"cls": o.addr.cls.value, "id": o.addr.id, "body": dict(o.body)}
                                      for o in plan.ops]}))
    code = CHILD.format(repo=str(REPO), bid=DEV_BRIDGE, key=str(r.keyfile), journal=str(r.tmp / "j" / "j.jsonl"),
                        db=str(r.tmp / "s.db"), ca=str(r.pki.ca), port=r.port, plan=str(pf))
    p = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
    assert p.returncode == -signal.SIGKILL, p.stderr
    assert len(r.ours_on_bridge()) == 3
    r.reopen()   # reconciles: the partial receipt is closed durably
    r.reopen()   # ... and the process exited before reap_partial; this open recovers nothing new
    assert r.w.recovered == []
    reaped = r.be.reap_partial(DEV_BRIDGE)
    assert len(reaped) == 1
    assert r.ours_on_bridge() == []
    assert r.be.reap_partial(DEV_BRIDGE) == []  # idempotent


# ------------------------------------------------------------------ live rig scope gate
def test_live_rig_refuses_when_group_82_is_not_exactly_light_8(tmp_path: Path, pki_dir: PKI) -> None:
    from tests.compiler.conftest import _rig, offline_rule_bridge
    ours, foreign = synthetic_key(), synthetic_key()
    rb = offline_rule_bridge(ours, foreign)
    rb.dump["groups"]["82"]["lights"] = ["8", "10"]
    (tmp_path / "web.key").write_text(ours + "\n")
    (tmp_path / "canary.key").write_text(synthetic_key() + "\n")
    with serve(rb, pki_dir.leaf_cert, pki_dir.leaf_key) as port:
        gen = _rig("offline", DEV_BRIDGE, "127.0.0.1", port, pki_dir.ca, tmp_path / "web.key",
                   tmp_path / "canary.key", b"", tmp_path, Allowlist(frozenset({DEV_BRIDGE}), frozenset({DEV_BRIDGE})), rb)
        with pytest.raises(pytest.fail.Exception, match="group 82"):
            next(gen)
    assert [w for w in rb.writes if w[0] != "GET"] == []


_ = (m, Address)
