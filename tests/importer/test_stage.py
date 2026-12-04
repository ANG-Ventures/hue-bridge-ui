"""Four-bridge staging (hue_bridge_ui.importer.stage) + offline replay (hue_bridge_ui.importer.replay).

Sanitized inputs only: the four house-a fixtures and hand-built sources. The operator runs the private
November manifest (`python -m hue_bridge_ui.importer.stage plan <manifest.json>`) before acceptance.
"""

from __future__ import annotations

import copy
import json
import os
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from hue_bridge_ui.engine.core import V1Error
from hue_bridge_ui.engine.store import Store
from hue_bridge_ui.importer import stage as stg
from hue_bridge_ui.importer.replay import Loopback, Replay, firings
from tests._fixtures import FIXTURES, IPS
from tests.importer.test_importer import BRIDGES, EXPECTED

CONFIG = {"name": "Synthetic", "bridgeid": "", "whitelist": {}}


@pytest.fixture(scope="module")
def sources() -> list[stg.Source]:
    return stg.load_sources([FIXTURES / ip for ip in IPS])


@pytest.fixture(scope="module")
def full(sources: list[stg.Source]) -> stg.Plan:
    return stg.plan(sources)


def _src(bid: str, **v1: Any) -> stg.Source:
    v2 = v1.pop("_v2", None)
    return stg.Source(bid, f"b{bid[-2:]}", {"config": {**CONFIG, "bridgeid": bid}, **v1}, v2)


def _light(n: int) -> dict[str, Any]:
    return {"name": f"L{n}", "type": "Extended color light", "modelid": "LCA001",
            "uniqueid": f"00:17:88:01:00:00:00:{n:02x}-0b", "state": {"on": False, "bri": 1}}


def _switch(n: int) -> dict[str, Any]:
    return {"name": f"Dimmer {n}", "type": "ZLLSwitch", "modelid": "RWL022",
            "uniqueid": f"00:17:88:01:00:00:01:{n:02x}-02-fc00", "state": {"buttonevent": None}}


def _rule(sensor: str, code: int, action: dict[str, Any], status: str = "enabled") -> dict[str, Any]:
    return {"name": f"r {sensor} {code}", "status": status, "owner": "key:a",
            "conditions": [{"address": f"/sensors/{sensor}/state/buttonevent", "operator": "eq", "value": str(code)},
                           {"address": f"/sensors/{sensor}/state/lastupdated", "operator": "dx"}],
            "actions": [action]}


# ------------------------------------------------------------------------------------------- the four fixtures
def test_every_source_object_is_accounted_individually(full: stg.Plan, sources: list[stg.Source]) -> None:
    s = full.summary()
    assert {c: s[c]["entries"] - s[c]["synthesized"] for c in
            ("rules", "scenes", "schedules", "behaviors", "resourcelinks")} == \
        {"rules": 796, "scenes": 508, "schedules": 94, "behaviors": 9, "resourcelinks": 58}
    keys = Counter((e.bridge, e.cls, e.src_id) for e in full.ledger)
    assert max(keys.values()) == 1  # one entry per source object, none twice
    for src in sources:
        for cls, ids in stg._source_ids(src).items():
            for i in ids:
                assert (src.bridge_id, cls, i) in keys, (src.bridge_id, cls, i)
    assert {e.disposition for e in full.ledger} <= set(stg.DISPOSITIONS)


def test_a_dropped_entry_refuses_the_plan(full: stg.Plan, sources: list[stg.Source]) -> None:
    p = copy.copy(full)
    p.ledger = [e for e in full.ledger if not (e.cls == "rules" and e.src_id == "1")]
    with pytest.raises(stg.StageRefused, match="accounting: missing"):
        stg._check_accounted(p, sources)


def test_ids_are_namespaced_and_references_rewritten_per_bridge(full: stg.Plan, sources: list[stg.Source]) -> None:
    eids = [(e.cls, e.engine_id) for e in full.ledger if e.engine_id and e.cls in stg.V1_CLASSES]
    assert len(eids) == len(set(eids))
    for src in sources:
        for rid, body in (src.v1.get("rules") or {}).items():
            eid = full.idmap[src.bridge_id]["rules"][str(rid)]
            got = full.writes[("rules", eid)]
            assert got["_import"] == {**got["_import"], "bridge": src.bridge_id, "id": str(rid)}
            for c0, c1 in zip(body.get("conditions") or [], got.get("conditions") or [], strict=True):
                m0, m1 = stg._ADDR.match(c0["address"]), stg._ADDR.match(c1["address"])
                if m0 is None:
                    assert c1["address"] == c0["address"]
                    continue
                assert m1 is not None and m1.group(2) == m0.group(2) and m1.group(4) == m0.group(4)
                mapped = full.idmap[src.bridge_id][m0.group(2)].get(m0.group(3))
                assert m1.group(3) == (mapped or f"stale-{src.bridge_id}-{m0.group(3)}")


def test_disabled_state_is_preserved(full: stg.Plan, sources: list[stg.Source]) -> None:
    for src in sources:
        for cls in ("rules", "schedules"):
            for rid, body in (src.v1.get(cls) or {}).items():
                got = full.writes[(cls, full.idmap[src.bridge_id][cls][str(rid)])]
                if body.get("status") != "enabled":
                    assert got["status"] == body["status"]
                else:
                    assert got["status"] in ("enabled", "quarantined")
                    assert (got["status"] == "quarantined") == bool(got["_import"].get("quarantine"))
    beh = [e for e in full.ledger if e.cls == "behaviors"]
    for e in beh:
        src = next(s for s in sources if s.bridge_id == e.bridge)
        x = next(x for x in src.v2_items("behavior_instance") if str(x["id"]) == e.src_id)
        assert full.writes[("_behaviors", e.engine_id)]["enabled"] == x["enabled"]  # type: ignore[index]


def test_bundles_carry_the_existing_importer_verdict(full: stg.Plan) -> None:
    ip_of = {v: k for k, v in BRIDGES.items()}
    got = {(ip_of[e.bridge], e.name): e.extra["preview"] for e in full.ledger
           if e.cls == "resourcelinks" and e.extra["preview"] != "not_a_cluster"}
    assert got == EXPECTED  # every baseline iConnectHue bundle: the same refusal the preview gives
    assert sum(1 for e in full.ledger if e.cls == "resourcelinks") == 58


def test_group_zero_and_hardware(full: stg.Plan) -> None:
    g0 = full.writes[("groups", "0")]
    assert g0["lights"] == sorted(full.meta["lightmap"].values(), key=int)
    lights = [e for e in full.ledger if e.cls == "lights" and e.disposition == "staged"]
    assert len(full.meta["lightmap"]) == len(lights)
    for k, h in full.meta["import:hardware"].items():
        assert h["ieee"].startswith("0x") and h["endpoint"]
        assert k.split("/")[0] in ("lights", "sensors")


# ------------------------------------------------------------------------------------- synthetic behaviours
A, B = "AAAAAAFFFE000001", "AAAAAAFFFE000002"


def _pair() -> list[stg.Source]:
    a = _src(A, lights={"1": _light(1), "2": _light(2)}, sensors={"5": _switch(5)},
             groups={"1": {"name": "Room", "type": "Room", "lights": ["1", "2"]}},
             rules={"1": _rule("5", 1002, {"address": "/groups/0/action", "method": "PUT", "body": {"on": True}}),
                    "2": _rule("5", 4002, {"address": "/groups/1/action", "method": "PUT", "body": {"on": False}},
                               status="disabled"),
                    "3": _rule("9", 1002, {"address": "/lights/1/state", "method": "PUT", "body": {"on": True}})})
    b = _src(B, lights={"1": _light(3)}, sensors={"5": _switch(6)},
             rules={"1": _rule("5", 1002, {"address": "/lights/1/state", "method": "PUT", "body": {"on": True}}),
                    "2": _rule("7", 1002, {"address": "/lights/1/state", "method": "PUT", "body": {"on": True}},
                               status="disabled")})
    return [a, b]


def test_stale_reference_is_quarantined_not_dropped() -> None:
    p = stg.plan(_pair(), preview=False)
    e = {(x.bridge, x.cls, x.src_id): x for x in p.ledger}
    q = e[(A, "rules", "3")]
    assert q.disposition == "quarantined" and q.stale == ["/sensors/9"]
    body = p.writes[("rules", q.engine_id)]  # type: ignore[index]
    assert body["status"] == "quarantined" and body["_import"]["source_status"] == "enabled"
    assert body["conditions"][0]["address"] == f"/sensors/stale-{A}-9/state/buttonevent"
    d = e[(B, "rules", "2")]  # disabled with a stale ref: quarantined in the ledger, still `disabled`
    assert d.disposition == "quarantined" and p.writes[("rules", d.engine_id)]["status"] == "disabled"  # type: ignore[index]


def test_same_local_ids_on_two_bridges_do_not_collide() -> None:
    p = stg.plan(_pair(), preview=False)
    ra, rb = p.idmap[A]["rules"]["1"], p.idmap[B]["rules"]["1"]
    assert ra != rb
    sa, sb = p.idmap[A]["sensors"]["5"], p.idmap[B]["sensors"]["5"]
    assert p.writes[("rules", rb)]["conditions"][0]["address"] == f"/sensors/{sb}/state/buttonevent"
    assert p.writes[("rules", rb)]["actions"][0]["address"] == f"/lights/{p.idmap[B]['lights']['1']}/state"
    assert sa != sb and p.writes[("rules", ra)]["_owner"] == f"{stg._alias(A, 'key:a')}@{A}"


def test_bridge_group_zero_becomes_its_own_group() -> None:
    p = stg.plan(_pair(), preview=False)
    g = p.idmap[A]["groups"]["0"]
    assert g != "0" and "0" not in p.idmap[B]["groups"]
    assert p.writes[("groups", g)]["lights"] == [p.idmap[A]["lights"]["1"], p.idmap[A]["lights"]["2"]]
    assert p.writes[("rules", p.idmap[A]["rules"]["1"])]["actions"][0]["address"] == f"/groups/{g}/action"
    assert sorted(p.writes[("groups", "0")]["lights"], key=int) == sorted(
        [p.idmap[A]["lights"]["1"], p.idmap[A]["lights"]["2"], p.idmap[B]["lights"]["1"]], key=int)


def test_duplicate_bridge_and_capacity_refuse(tmp_path: Path) -> None:
    d = tmp_path / "x"
    d.mkdir()
    (d / "v1_full.json").write_text(json.dumps({"config": {"bridgeid": A}}))
    with pytest.raises(stg.StageRefused, match="twice"):
        stg.load_sources([d, d])
    many = _src(A, rules={str(i): _rule("1", 1002, {"address": "/lights/1/state", "body": {"on": True}})
                          for i in range(1, 2002)})
    with pytest.raises(stg.StageRefused, match="capacity"):
        stg.plan([many], preview=False)


# ------------------------------------------------------------------- group capacity: four bridges, one engine
BRIDGES4 = [f"AAAAAAFFFE00001{i}" for i in range(4)]


def _grouped(bid: str, k: int, n_groups: int, *, refs0: bool) -> stg.Source:
    """A bridge with 2 lights, one switch and `n_groups` groups; short-on recalls group 0 (`refs0`) or its last group."""
    target = "/groups/0/action" if refs0 else f"/groups/{n_groups}/action"
    return _src(bid, lights={"1": _light(2 * k + 1), "2": _light(2 * k + 2)}, sensors={"5": _switch(k + 1)},
                groups={str(i): {"name": f"G{k}-{i}", "type": "LightGroup", "lights": ["1", "2"]}
                        for i in range(1, n_groups + 1)},
                rules={"1": _rule("5", 1002, {"address": target, "method": "PUT", "body": {"on": True}})})


def _gcount(p: stg.Plan) -> int:
    return sum(1 for c, _ in p.writes if c == "groups")


def test_sixty_eight_groups_stage_execute_rerun_rollback(tmp_path: Path) -> None:
    from hue_bridge_ui.engine.core import LIMITS
    srcs = [_grouped(b, k, n, refs0=(k == 0)) for k, (b, n) in enumerate(zip(BRIDGES4, (17, 17, 16, 16)))]
    p = stg.plan(srcs, preview=False)
    assert _gcount(p) == 68 > 64 and LIMITS["groups"] >= 68  # 66 source groups + A's group 0 + the engine's 0
    for k, s in enumerate(srcs):  # every source group stays its own engine group, none merged across bridges
        ids = {p.idmap[s.bridge_id]["groups"][str(i)] for i in range(1, len(s.v1["groups"]) + 1)}
        assert len(ids) == len(s.v1["groups"])
        for other in srcs[k + 1:]:
            assert not ids & set(p.idmap[other.bridge_id]["groups"].values())
    g0a = p.idmap[BRIDGES4[0]]["groups"]["0"]
    assert g0a != "0" and all("0" not in p.idmap[b]["groups"] for b in BRIDGES4[1:])
    assert sorted(p.writes[("groups", "0")]["lights"], key=int) == sorted(p.meta["lightmap"].values(), key=int)
    d = tmp_path / "stage"
    pre = _store_image(d)
    r1 = stg.stage(d, p)
    assert r1["status"] == "staged"
    r2 = stg.stage(d, stg.plan(srcs, preview=False))
    assert r2["status"] == "already_staged" and r2["head"] == r1["head"] and r2["drift"] == []
    with Replay(d, tmp_path / "replay") as rp:
        assert rp.engine.gate() is None
        assert {gid for c, gid in p.writes if c == "groups"} <= set(rp.engine.res["groups"])
        sw = dict(rp.switches())
        for k, s in enumerate(srcs):
            r = rp.press(sw[p.idmap[s.bridge_id]["sensors"]["5"]], "on")
            assert r["fired"] == [p.idmap[s.bridge_id]["rules"]["1"]], (k, r)
            ls = rp.light_states()
            assert all(ls[p.idmap[s.bridge_id]["lights"][x]]["on"] for x in ("1", "2")), k
        assert len(rp.engine.res["groups"]) == 68
    rb = stg.rollback(d)
    assert rb["status"] == "rolled_back" and rb["kept"] == [] and rb["pre_image_restored"] is True
    assert _store_image(d) == pre


def test_group_capacity_is_four_full_bridges_and_refuses_past_it() -> None:
    from hue_bridge_ui.engine.core import LIMITS
    full4 = [_grouped(b, k, 64, refs0=True) for k, b in enumerate(BRIDGES4)]
    assert _gcount(stg.plan(full4, preview=False)) == LIMITS["groups"]  # 4 x (64 + group 0) + the engine's 0
    over = [_grouped(b, k, 65 if k == 3 else 64, refs0=True) for k, b in enumerate(BRIDGES4)]
    with pytest.raises(stg.StageRefused, match=r"capacity: .*'groups': \(262, 261\)"):
        stg.plan(over, preview=False)


# ------------------------------------------------------------------------------------ execute: stage/rollback
def _store_image(d: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    st = Store(d)
    try:
        return stg._snapshot(st)
    finally:
        st.close()


def test_stage_rerun_rollback_restage(tmp_path: Path, full: stg.Plan) -> None:
    d = tmp_path / "stage"
    pre = _store_image(d)
    r1 = stg.stage(d, full)
    assert r1["status"] == "staged" and r1["drift"] == []
    r2 = stg.stage(d, full)  # idempotent: same plan, nothing written
    assert r2["status"] == "already_staged" and r2["head"] == r1["head"] and r2["drift"] == []
    other = stg.plan(_pair(), preview=False)
    with pytest.raises(stg.StageRefused, match="roll it back first"):
        stg.stage(d, other)
    rb = stg.rollback(d)
    assert rb["status"] == "rolled_back" and rb["kept"] == [] and rb["pre_image_restored"] is True
    assert _store_image(d) == pre
    assert stg.rollback(d)["status"] == "nothing_to_roll_back"
    assert stg.stage(d, full)["status"] == "staged"


def test_a_fault_mid_stage_writes_nothing(tmp_path: Path) -> None:
    d = tmp_path / "stage"
    pre = _store_image(d)
    p = stg.plan(_pair(), preview=False)

    def boom(n: int) -> None:
        if n == 5:
            raise OSError("injected")

    with pytest.raises(OSError, match="injected"):
        stg.stage(d, p, fault=boom)
    assert _store_image(d) == pre
    assert stg.stage(d, p)["status"] == "staged"


def test_stage_refuses_a_store_that_is_not_isolated(tmp_path: Path) -> None:
    d = tmp_path / "live"
    st = Store(d)
    with st.txn() as t:
        t.write("lights", "1", {"name": "x"})
    st.close()
    with pytest.raises(stg.StageRefused, match="not an isolated"):
        stg.stage(d, stg.plan(_pair(), preview=False))


def test_rollback_keeps_what_someone_else_added(tmp_path: Path) -> None:
    d = tmp_path / "stage"
    stg.stage(d, stg.plan(_pair(), preview=False))
    st = Store(d)
    with st.txn() as t:
        t.write("rules", "900", {"name": "added later"})
    st.close()
    rb = stg.rollback(d)
    assert rb["kept"] == ["rules/900"] and rb["pre_image_restored"] is False
    assert _store_image(d)[0] == {"rules": {"900": {"name": "added later"}}}


# ---------------------------------------------------------------------------------------------- actual replay
def test_replay_runs_staged_rules_and_keeps_staged_groups(tmp_path: Path) -> None:
    d = tmp_path / "stage"
    p = stg.plan(_pair(), preview=False)
    stg.stage(d, p)
    before = _store_image(d)
    with Replay(d, tmp_path / "replay") as rp:
        assert rp.engine.gate() is None
        sw = dict(rp.switches())
        assert set(sw) == {p.idmap[A]["sensors"]["5"], p.idmap[B]["sensors"]["5"]}
        # A's rule 1 (on short) recalls A's synthesized group 0: both A lights on, B's light untouched
        r = rp.press(sw[p.idmap[A]["sensors"]["5"]], "on")
        assert r["fired"] == [p.idmap[A]["rules"]["1"]]
        ls = rp.light_states()
        la1, la2, lb1 = (p.idmap[A]["lights"]["1"], p.idmap[A]["lights"]["2"], p.idmap[B]["lights"]["1"])
        assert ls[la1]["on"] and ls[la2]["on"] and not ls[lb1]["on"]
        # A's rule 2 (off short) is disabled: nothing fires
        assert rp.press(sw[p.idmap[A]["sensors"]["5"]], "off")["fired"] == []
        r = rp.press(sw[p.idmap[B]["sensors"]["5"]], "on")
        assert r["fired"] == [p.idmap[B]["rules"]["1"]] and rp.light_states()[lb1]["on"]
        # no implicit retirement: Z2M reports no groups, the staged groups stay
        assert {p.idmap[A]["groups"]["1"], p.idmap[A]["groups"]["0"]} <= set(rp.engine.res["groups"])
    assert _store_image(d) == before  # replay ran on a copy


def test_replay_on_the_four_fixtures(tmp_path: Path, full: stg.Plan) -> None:
    d = tmp_path / "stage"
    stg.stage(d, full)
    with Replay(d, tmp_path / "replay") as rp:
        assert rp.engine.gate() is None
        sws = rp.switches()
        assert len(sws) == sum(1 for e in full.ledger if e.cls == "sensors" and e.disposition == "staged"
                               and e.extra.get("type") == "ZLLSwitch")
        fired = set()
        for _sid, ieee in sws:
            for b in ("on", "off"):
                for g in ("short", "long"):
                    fired |= set(rp.press(ieee, b, gesture=g)["fired"])
        assert fired
        staged = {e.engine_id: e for e in full.ledger if e.cls == "rules"}
        for rid in fired:  # only enabled, non-quarantined rules ever run
            assert full.writes[("rules", rid)]["status"] == "enabled", staged[rid].as_dict()
        assert len(rp.engine.res["groups"]) == 1 + sum(1 for e in full.ledger if e.cls == "groups")


# ------------------------------------------------------------------------------------------ ledger and v2 scenes
def _ledger(p: stg.Plan) -> dict[tuple[str, str, str], stg.Entry]:
    return {(x.bridge, x.cls, x.src_id): x for x in p.ledger}


def test_duplicate_bridge_refused_by_plan_itself() -> None:
    a = _src(A, lights={"1": _light(1)})
    b = _src(A, lights={"1": {**_light(2), "name": "other"}})
    with pytest.raises(stg.StageRefused, match="twice"):
        stg.plan([a, b], preview=False)


def test_scene_naming_group_zero_gets_the_bridge_group() -> None:
    a = _src(A, lights={"1": _light(1)},
             scenes={"s": {"name": "S", "type": "GroupScene", "group": "0", "lights": ["1"]}})
    a = stg.Source(a.bridge_id, a.name, a.v1, None, {"s": {"1": {"on": True, "bri": 10}}})
    p = stg.plan([a], preview=False)
    e = _ledger(p)[(A, "scenes", "s")]
    assert e.disposition == "staged", e.as_dict()
    assert p.writes[("scenes", e.engine_id)]["group"] == p.idmap[A]["groups"]["0"]  # type: ignore[index]


def test_empty_v1_lightstates_fall_back_to_v2() -> None:
    v2 = {"data": [{"type": "light", "id": "L1", "id_v1": "/lights/1"},
                   {"type": "scene", "id": "scene-1", "id_v1": "/scenes/s", "metadata": {"name": "S"},
                    "actions": [{"target": {"rid": "L1", "rtype": "light"},
                                 "action": {"on": {"on": True}, "dimming": {"brightness": 50.0}}}]}]}
    a = _src(A, lights={"1": _light(1)}, scenes={"s": {"name": "S", "lights": ["1"]}}, _v2=v2)
    a = stg.Source(a.bridge_id, a.name, a.v1, a.v2, {"s": {}})
    p = stg.plan([a], preview=False)
    e = _ledger(p)[(A, "scenes", "s")]
    assert e.extra["lightstates_from"] == "v2" and e.disposition != "quarantined"
    assert p.writes[("_lightstates", e.engine_id)] == {p.idmap[A]["lights"]["1"]: {"on": True, "bri": 127}}  # type: ignore[index]
    # neither source supplies states: the scene with members is quarantined
    a2 = stg.Source(a.bridge_id, a.name, a.v1, None, {"s": {}})
    assert _ledger(stg.plan([a2], preview=False))[(A, "scenes", "s")].disposition == "quarantined"


def test_v2_scene_without_v1_is_held_as_data() -> None:
    act = {"target": {"rid": "L1", "rtype": "light"}, "action": {"on": {"on": True}}}
    v2 = {"data": [{"type": "light", "id": "L1", "id_v1": "/lights/1"},
                   {"type": "scene", "id": "scene-9", "metadata": {"name": "v2 only"}, "actions": [act],
                    "palette": {"color": [{"color": {"xy": {"x": 0.3, "y": 0.3}}}]}}]}
    p = stg.plan([_src(A, lights={"1": _light(1)}, _v2=v2)], preview=False)
    e = _ledger(p)[(A, "v2_scenes", "scene-9")]
    assert e.disposition == "quarantined" and e.engine_id
    body = p.writes[("_v2_scenes", e.engine_id)]
    assert body["actions"] == [act] and body["palette"]["color"] and body["_import"]["quarantine"] == ["no_v1_scene"]


def test_group_sensor_members_are_rewritten() -> None:
    a = _src(A, lights={"1": _light(1)}, sensors={"4": _switch(4), "7": _switch(7)},
             groups={"1": {"name": "Room", "type": "Room", "lights": ["1"], "sensors": ["7", "8"]}})
    b = _src(B, sensors={"7": _switch(9)})
    p = stg.plan([a, b], preview=False)
    e = _ledger(p)[(A, "groups", "1")]
    assert p.writes[("groups", e.engine_id)]["sensors"] == [p.idmap[A]["sensors"]["7"]]  # type: ignore[index]
    assert e.stale == ["/sensors/8"] and e.disposition == "quarantined"


def test_fixture_group_sensors_are_engine_ids(full: stg.Plan, sources: list[stg.Source]) -> None:
    n = 0
    for src in sources:
        for gid, g in (src.v1.get("groups") or {}).items():
            got = full.writes[("groups", full.idmap[src.bridge_id]["groups"][str(gid)])]
            want = sorted((full.idmap[src.bridge_id]["sensors"][str(x)] for x in g.get("sensors") or []
                           if str(x) in full.idmap[src.bridge_id]["sensors"]), key=int)
            assert got.get("sensors", []) == want
            n += bool(g.get("sensors"))
    assert n > 0


def test_source_credentials_never_reach_the_store(tmp_path: Path) -> None:
    key = "TEST_SOURCE_KEY_0123456789"
    a = _src(A, lights={"1": _light(1)}, sensors={"1": {**_switch(1), "owner": key}},
             rules={"1": {**_rule("1", 1002, {"address": "/lights/1/state", "body": {"on": True}}), "owner": key}},
             scenes={"s": {"name": "S", "lights": ["1"], "owner": key}},
             resourcelinks={"1": {"name": "R", "owner": key, "links": ["/rules/1"]}},
             schedules={"1": {"name": "T", "status": "enabled", "localtime": "W127/T07:00:00",
                              "command": {"address": f"/api/{key}/sensors/1/state", "method": "PUT",
                                          "body": {"status": 1}}}})
    d = tmp_path / "stage"
    stg.stage(d, stg.plan([a], preview=False))
    blob = "".join(f.read_bytes().decode("utf-8", "replace") for f in d.rglob("*") if f.is_file())
    assert key not in blob
    sch = stg.plan([a], preview=False).writes[("schedules", "1")]
    assert sch["command"]["address"] == f"/api/{stg._alias(A, key)}/sensors/1/state"


def test_ledger_cannot_overwrite_an_input(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    d = tmp_path / "dump"
    d.mkdir()
    v1 = json.dumps({"config": {"name": "x", "bridgeid": A}})
    (d / "v1_full.json").write_text(v1)
    (tmp_path / "alias").symlink_to(d)
    assert stg.main(["plan", str(d), "--no-preview", "--ledger", str(tmp_path / "alias" / "v1_full.json")]) == 2
    assert (d / "v1_full.json").read_text() == v1 and "input files" in capsys.readouterr().err
    assert stg.main(["plan", str(d), "--no-preview", "--ledger", str(tmp_path / "led.json")]) == 0


def test_rerun_reports_records_added_since_the_stage(tmp_path: Path) -> None:
    d = tmp_path / "stage"
    p = stg.plan(_pair(), preview=False)
    stg.stage(d, p)
    st = Store(d)
    with st.txn() as t:
        t.write("schedules", "1", {"name": "added later"})
    st.close()
    assert stg.stage(d, p)["drift"] == ["schedules/1 (added)"]


def test_rollback_keeping_a_record_keeps_its_counter(tmp_path: Path) -> None:
    d = tmp_path / "stage"
    p = stg.plan([_src(A, lights={"1": _light(1)}, sensors={"5": _switch(5)},
                       rules={"1": _rule("5", 1002, {"address": "/lights/1/state", "body": {"on": True}})})],
                 preview=False)
    stg.stage(d, p)
    st = Store(d)
    rid = st.next_id("rules")  # an engine create after the stage
    with st.txn() as t:
        t.write("rules", rid, {"name": "added later"})
    st.close()
    assert stg.rollback(d)["kept"] == [f"rules/{rid}"]
    st = Store(d)
    try:
        assert int(st.next_id("rules")) > int(rid)  # the kept rule is never overwritten by a new create
    finally:
        st.close()


def test_firings_report_refused_actions() -> None:
    recs = [{"seq": 1, "kind": "intent", "rule_id": "3"},
            {"seq": 2, "kind": "result", "of": 1, "actions": [{"address": "/schedules/1", "publish": "refused:3"}]},
            {"seq": 3, "kind": "intent", "rule_id": "4"},
            {"seq": 4, "kind": "result", "of": 3, "actions": [{"address": "/lights/1/state", "publish": "ok"},
                                                              {"address": "/lights/9/state", "publish": "refused:3"}]},
            {"seq": 5, "kind": "intent", "rule_id": "5"},
            {"seq": 6, "kind": "result", "of": 5, "actions": [{"address": "/lights/1/state", "publish": "ok"}]}]
    assert [(f["rule"], f["outcome"], len(f["failed"])) for f in firings(recs)] == \
        [("3", "refused", 1), ("4", "partial", 1), ("5", "ok", 0)]


def test_replay_reports_a_rule_whose_only_action_is_refused(tmp_path: Path) -> None:
    a = _src(A, lights={"1": _light(1)}, sensors={"5": _switch(5)},
             schedules={"1": {"name": "T", "status": "disabled", "localtime": "W127/T07:00:00",
                              "command": {"address": "/lights/1/state", "method": "PUT", "body": {"on": True}}}},
             rules={"1": _rule("5", 1002, {"address": "/schedules/1", "method": "PUT", "body": {"status": "enabled"}})})
    d = tmp_path / "stage"
    p = stg.plan([a], preview=False)
    stg.stage(d, p)
    with Replay(d, tmp_path / "replay") as rp:
        r = rp.press(dict(rp.switches())[p.idmap[A]["sensors"]["5"]], "on")
    assert r["fired"] == [p.idmap[A]["rules"]["1"]]
    assert [f["outcome"] for f in r["firings"]] == ["refused"], r["firings"]


# ------------------------------------------------------------------------------------------ more staging cases
def test_firings_count_a_half_published_action_as_partial() -> None:
    recs = [{"seq": 1, "kind": "intent", "rule_id": "3"},
            {"seq": 2, "kind": "result", "of": 1, "actions": [{"address": "/groups/1/action", "publish": "ok,dropped"}]}]
    assert [(f["outcome"], len(f["failed"])) for f in firings(recs)] == [("partial", 1)]


def test_ledger_inside_the_store_is_refused(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    d = tmp_path / "dump"
    d.mkdir()
    (d / "v1_full.json").write_text(json.dumps({"config": {"name": "x", "bridgeid": A}}))
    st = tmp_path / "s"
    assert stg.main(["stage", str(d), "--no-preview", "--state", str(st)]) == 0
    victim = next(f for f in st.rglob("*") if f.is_file() and f.name != stg.LEDGER_FILE)
    before = victim.read_bytes()
    assert stg.main(["stage", str(d), "--no-preview", "--state", str(st), "--ledger", str(victim)]) == 2
    assert victim.read_bytes() == before and "inside the store" in capsys.readouterr().err


def _scene_with_a_stale_member() -> stg.Source:
    return _src(A, lights={"1": _light(1)}, sensors={"5": _switch(5)},
                scenes={"7": {"name": "Half", "type": "LightScene", "lights": ["1", "9"]}},
                rules={"1": _rule("5", 1002, {"address": "/groups/0/action", "method": "PUT", "body": {"scene": "7"}})})


def test_a_quarantined_scene_is_inert_and_its_recall_is_reported(tmp_path: Path) -> None:
    a = _scene_with_a_stale_member()
    a = stg.Source(a.bridge_id, a.name, a.v1, a.v2, scene_lightstates={"7": {"1": {"on": True}, "9": {"on": True}}})
    p = stg.plan([a], preview=False)
    e = {(x.cls, x.src_id): x for x in p.ledger}
    sc = p.idmap[A]["scenes"]["7"]
    assert e[("scenes", "7")].disposition == "quarantined"
    assert p.writes[("_lightstates", sc)] == {}  # nothing a recall could actuate
    assert p.writes[("scenes", sc)]["_import"]["held_lightstates"] == {p.idmap[A]["lights"]["1"]: {"on": True}}
    r = e[("rules", "1")]
    assert r.disposition == "staged_gaps" and any(g.startswith(f"recalls_quarantined_scene:{sc}:") for g in r.gaps)
    d = tmp_path / "stage"
    stg.stage(d, p)
    with Replay(d, tmp_path / "replay") as rp:
        rp.press(dict(rp.switches())[p.idmap[A]["sensors"]["5"]], "on")
        assert rp.light_states()[p.idmap[A]["lights"]["1"]].get("on") is False


def test_entertainment_stream_owner_is_aliased() -> None:
    key = "Zq7cK2mJ9pX4vB8nW1tR6yL3sD5fH0gA"
    a = _src(A, lights={"1": _light(1)},
             groups={"1": {"name": "TV", "type": "Entertainment", "lights": ["1"],
                           "stream": {"active": True, "owner": key}}})
    p = stg.plan([a], preview=False)
    assert key not in json.dumps(p.writes[("groups", p.idmap[A]["groups"]["1"])])


def test_a_rerun_with_a_different_audit_reports_it_and_keeps_the_staged_ledger(tmp_path: Path) -> None:
    d = tmp_path / "dump"
    d.mkdir()
    (d / "v1_full.json").write_text(json.dumps({"config": {"name": "x", "bridgeid": A}, "lights": {"1": _light(1)}}))
    st = tmp_path / "s"
    assert stg.main(["stage", str(d), "--no-preview", "--state", str(st)]) == 0
    led = (st / stg.LEDGER_FILE).read_text()
    p = stg.plan(stg.load_sources([d]), preview=False)
    p.ledger[0].extra["preview"] = "refused:x"  # same writes, different audit
    r = stg.stage(st, p)
    assert r["status"] == "already_staged" and any(x.startswith("ledger:") for x in r["drift"])
    assert stg.main(["stage", str(d), "--no-preview", "--state", str(st)]) == 0
    assert (st / stg.LEDGER_FILE).read_text() == led


def test_rollback_keeps_the_hardware_binding_of_a_kept_light(tmp_path: Path) -> None:
    d = tmp_path / "stage"
    stg.stage(d, stg.plan(_pair(), preview=False))
    st = Store(d)
    with st.txn() as t:
        t.write("lights", "99", {"name": "added later"})
        t.meta("lightmap", {**dict(st.meta.get("lightmap") or {}), "0x0017880153ee51c4": "99"})
    st.close()
    assert stg.rollback(d)["kept"] == ["lights/99"]
    st = Store(d)
    try:
        assert dict(st.meta.get("lightmap") or {}) == {"0x0017880153ee51c4": "99"}
    finally:
        st.close()


# ------------------------------------------------------------------------------------------ staging refusals
def _dump(tmp_path: Path) -> Path:
    d = tmp_path / "dump"
    d.mkdir()
    (d / "v1_full.json").write_text(json.dumps({"config": {"name": "x", "bridgeid": A}, "lights": {"1": _light(1)}}))
    return d


def test_an_already_staged_rerun_exports_the_requested_ledger(tmp_path: Path,
                                                              capsys: pytest.CaptureFixture[str]) -> None:
    d, st = _dump(tmp_path), tmp_path / "s"
    a, b = tmp_path / "audit-a.json", tmp_path / "audit-b.json"
    assert stg.main(["stage", str(d), "--no-preview", "--state", str(st), "--ledger", str(a)]) == 0
    capsys.readouterr()
    assert stg.main(["stage", str(d), "--no-preview", "--state", str(st), "--ledger", str(b)]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "already_staged" and out["ledger_file"] == str(b) and out["ledger_export"] == "written"
    assert json.loads(b.read_text()) == json.loads(a.read_text())
    assert stg.main(["stage", str(d), "--no-preview", "--state", str(st), "--ledger", str(b)]) == 0  # verified
    assert json.loads(capsys.readouterr().out)["ledger_export"].startswith("unchanged")


def test_an_already_staged_rerun_never_overwrites_a_different_ledger(tmp_path: Path,
                                                                     capsys: pytest.CaptureFixture[str]) -> None:
    d, st = _dump(tmp_path), tmp_path / "s"
    other = tmp_path / "other.json"
    other.write_text('{"not": "this import"}')
    assert stg.main(["stage", str(d), "--no-preview", "--state", str(st)]) == 0
    capsys.readouterr()
    assert stg.main(["stage", str(d), "--no-preview", "--state", str(st), "--ledger", str(other)]) == 3
    cap = capsys.readouterr()
    assert json.loads(cap.out)["ledger_file"] is None and "LEDGER NOT EXPORTED" in cap.err
    assert other.read_text() == '{"not": "this import"}'


def test_a_rerun_with_a_different_audit_exports_the_staged_ledger_or_says_it_did_not(
        tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    d, st = _dump(tmp_path), tmp_path / "s"
    v1 = json.loads((d / "v1_full.json").read_text())
    v1["resourcelinks"] = {"1": {"name": "R", "classid": 1, "links": ["/lights/1"]}}  # its preview verdict differs
    (d / "v1_full.json").write_text(json.dumps(v1))
    assert stg.main(["stage", str(d), "--no-preview", "--state", str(st)]) == 0
    staged = (st / stg.LEDGER_FILE).read_text()
    c = tmp_path / "c.json"
    assert stg.main(["stage", str(d), "--state", str(st), "--ledger", str(c)]) == 0  # preview on: audit differs
    assert c.read_text() == staged  # the staged ledger, copied: not this run's different audit
    (st / stg.LEDGER_FILE).unlink()
    e = tmp_path / "e.json"
    capsys.readouterr()
    assert stg.main(["stage", str(d), "--state", str(st), "--ledger", str(e)]) == 3
    assert not e.exists() and "not_written" in capsys.readouterr().err


def test_a_ledger_destination_that_is_a_symlink_is_refused(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    d, st = _dump(tmp_path), tmp_path / "s"
    st.mkdir()
    journal = st / "engine-journal" / "journal.jsonl"
    (st / stg.LEDGER_FILE).symlink_to(journal)  # the default ledger linked at the journal
    assert stg.main(["stage", str(d), "--no-preview", "--state", str(st)]) == 2
    assert "symlink" in capsys.readouterr().err and not journal.exists()
    outside = tmp_path / "keep.txt"
    outside.write_text("keep")
    (tmp_path / "led.json").symlink_to(outside)
    assert stg.main(["plan", str(d), "--no-preview", "--ledger", str(tmp_path / "led.json")]) == 2
    assert outside.read_text() == "keep" and (tmp_path / "led.json").is_symlink()


def test_a_ledger_destination_hardlinked_to_a_store_file_is_refused(tmp_path: Path,
                                                                    capsys: pytest.CaptureFixture[str]) -> None:
    d, st = _dump(tmp_path), tmp_path / "s"
    assert stg.main(["stage", str(d), "--no-preview", "--state", str(st)]) == 0
    victim = next(f for f in st.rglob("*") if f.is_file() and f.name != stg.LEDGER_FILE)
    before = victim.read_bytes()
    hl = tmp_path / "hl.json"
    os.link(victim, hl)
    capsys.readouterr()
    assert stg.main(["stage", str(d), "--no-preview", "--state", str(st), "--ledger", str(hl)]) == 2
    assert victim.read_bytes() == before and "store files" in capsys.readouterr().err


def test_the_ledger_is_written_atomically(tmp_path: Path) -> None:
    d = _dump(tmp_path)
    led = tmp_path / "out" / "led.json"
    assert stg.main(["plan", str(d), "--no-preview", "--ledger", str(led)]) == 0
    assert json.loads(led.read_text())["entries"] and sorted(p.name for p in led.parent.iterdir()) == ["led.json"]


def test_replay_does_not_credit_a_quarantined_scene_recall(tmp_path: Path) -> None:
    a = _scene_with_a_stale_member()
    a = stg.Source(a.bridge_id, a.name, a.v1, a.v2, scene_lightstates={"7": {"1": {"on": True}, "9": {"on": True}}})
    p = stg.plan([a], preview=False)
    sc = p.idmap[A]["scenes"]["7"]
    d = tmp_path / "stage"
    stg.stage(d, p)
    with Replay(d, tmp_path / "replay") as rp:
        r = rp.press(dict(rp.switches())[p.idmap[A]["sensors"]["5"]], "on")
    assert [f["outcome"] for f in r["firings"]] == ["refused"], r["firings"]
    assert r["firings"][0]["failed"][0]["publish"] == f"quarantined_scene:{sc}"


def test_a_scene_keeps_its_saved_per_light_transitions(tmp_path: Path) -> None:
    a = _src(A, lights={"1": _light(1)}, sensors={"5": _switch(5)},
             scenes={"7": {"name": "Slow", "type": "LightScene", "lights": ["1"]}},
             rules={"1": _rule("5", 1002, {"address": "/groups/0/action", "method": "PUT", "body": {"scene": "7"}})})
    a = stg.Source(a.bridge_id, a.name, a.v1, a.v2,
                   scene_lightstates={"7": {"1": {"on": True, "bri": 200, "transitiontime": 47}}})
    p = stg.plan([a], preview=False)
    l1, sc = p.idmap[A]["lights"]["1"], p.idmap[A]["scenes"]["7"]
    assert p.writes[("_lightstates", sc)] == {l1: {"on": True, "bri": 200, "transitiontime": 47}}
    d = tmp_path / "stage"
    stg.stage(d, p)
    with Replay(d, tmp_path / "replay") as rp:
        r = rp.press(dict(rp.switches())[p.idmap[A]["sensors"]["5"]], "on")
    sets = [b for t, b in r["published"] if t.endswith("/set") and b.get("state") == "ON"]
    assert sets and sets[0]["transition"] == 4.7, r["published"]


def test_an_owned_clip_sensor_keeps_owner_enforcement(tmp_path: Path) -> None:
    a = _src(A, lights={"1": _light(1)}, sensors={
        "5": _switch(5),
        "6": {"name": "Mem", "type": "CLIPGenericStatus", "owner": "key:a", "state": {"status": 0},
              "config": {"on": True}}},
        rules={"1": _rule("5", 1002, {"address": "/sensors/6/state", "method": "PUT", "body": {"status": 3}})})
    p = stg.plan([a], preview=False)
    s6 = p.idmap[A]["sensors"]["6"]
    rule_owner = p.writes[("rules", p.idmap[A]["rules"]["1"])]["_owner"]
    assert p.writes[("sensors", s6)]["_owner"] == rule_owner and "key:a" not in json.dumps(p.writes[("sensors", s6)])
    d = tmp_path / "stage"
    stg.stage(d, p)
    with Replay(d, tmp_path / "replay") as rp:
        r = rp.press(dict(rp.switches())[p.idmap[A]["sensors"]["5"]], "on")
        assert [f["outcome"] for f in r["firings"]] == ["ok"]  # the same owner's rule still writes it
        assert rp.engine.res["sensors"][s6]["state"]["status"] == 3
        with pytest.raises(V1Error) as ex:
            rp.engine.apply_v1_write(SimpleNamespace(key_id="someone-else"), "PUT", f"/sensors/{s6}/state",
                                     {"status": 7})
        assert ex.value.type == 1


def test_replay_refuses_a_workdir_inside_the_stage(tmp_path: Path) -> None:
    d = tmp_path / "stage"
    stg.stage(d, stg.plan(_pair(), preview=False))
    with pytest.raises(ValueError, match="inside the stage"):
        Replay(d, d / "w")
    assert not (d / "w").exists()


def test_loopback_parses_a_nested_base() -> None:
    got: list[Any] = []
    lb = Loopback([], {"0xaa": {"state": "OFF"}}, base="home/zigbee2mqtt")
    lb._on_message = got.append
    lb.publish("home/zigbee2mqtt/0xaa/set", json.dumps({"state": "ON"}).encode())
    assert lb.state["0xaa"]["state"] == "ON" and got and got[0].topic == "home/zigbee2mqtt/0xaa"


def test_a_stage_to_an_explicit_ledger_keeps_a_copy_in_the_store(tmp_path: Path) -> None:
    d, st = _dump(tmp_path), tmp_path / "s"
    v1 = json.loads((d / "v1_full.json").read_text())
    v1["resourcelinks"] = {"1": {"name": "R", "classid": 1, "links": ["/lights/1"]}}
    (d / "v1_full.json").write_text(json.dumps(v1))
    a, c = tmp_path / "a.json", tmp_path / "c.json"
    assert stg.main(["stage", str(d), "--no-preview", "--state", str(st), "--ledger", str(a)]) == 0
    assert (st / stg.LEDGER_FILE).read_text() == a.read_text()
    assert stg.main(["stage", str(d), "--state", str(st), "--ledger", str(c)]) == 0  # audit differs: copied
    assert c.read_text() == a.read_text() and oct(c.stat().st_mode & 0o777) == oct(a.stat().st_mode & 0o777)


# ------------------------------------------------- native scene capture (v1_scene_details.json) + analysis labels
def _details_dump(tmp_path: Path, ip: str = "192.0.2.193") -> tuple[Path, str]:
    """One fixture bridge as the November capture lays it out: v1_full + v2_all + v1_scene_details.json (scene id ->
    the GET /scenes/<id> body, lightstates included). One scene's capture is a Hue error reply (no evidence)."""
    d = tmp_path / "dump"
    d.mkdir()
    for f in ("v1_full.json", "v2_all.json"):
        (d / f).write_bytes((FIXTURES / ip / f).read_bytes())
    scenes = json.loads((FIXTURES / ip / "v1_full.json").read_text())["scenes"]
    details: dict[str, Any] = {}
    for sid, body in scenes.items():
        details[sid] = {**body, "lightstates": {str(lid): {"on": True, "bri": 200} for lid in body.get("lights") or []}}
    before = stg.plan([stg.load_source(FIXTURES / ip)], preview=False)
    missing = min(e.src_id for e in before.ledger if e.cls == "scenes" and e.reasons == ["no_lightstate_source"])
    details[missing] = [{"error": {"type": 3, "address": f"/scenes/{missing}", "description": "not available"}}]
    (d / "v1_scene_details.json").write_text(json.dumps(details))
    return d, missing


def test_native_scene_details_supply_lightstates(tmp_path: Path) -> None:
    d, missing = _details_dump(tmp_path)
    before = stg.plan([stg.load_source(FIXTURES / "192.0.2.193")], preview=False)
    assert sum(1 for e in before.ledger if e.cls == "scenes" and e.reasons == ["no_lightstate_source"]) == 24
    p = stg.plan([stg.load_source(d)], preview=False)
    scenes = [e for e in p.ledger if e.cls == "scenes"]
    assert len(scenes) == sum(1 for e in before.ledger if e.cls == "scenes") == 128
    no_src = [e.src_id for e in scenes if "no_lightstate_source" in e.reasons]
    assert no_src == [missing]  # a capture with no lightstates is still missing evidence: still quarantined
    got = {e.src_id: e for e in scenes}
    lit = [e for e in scenes if e.src_id != missing and e.extra["lightstates_from"] == "v1_scene_details"]
    assert len(lit) == len(scenes) - 1
    e = next(x for x in lit if x.disposition != "quarantined")
    assert p.writes[("_lightstates", e.engine_id)]  # executable per-light states, mapped to engine light ids
    assert all(k in p.idmap[got[e.src_id].bridge]["lights"].values() for k in p.writes[("_lightstates", e.engine_id)])
    st = tmp_path / "stage"
    r1 = stg.stage(st, p)
    r2 = stg.stage(st, stg.plan([stg.load_source(d)], preview=False))
    assert r1["status"] == "staged" and r2["status"] == "already_staged" and r2["drift"] == []
    rb = stg.rollback(st)
    assert rb["status"] == "rolled_back" and rb["kept"] == [] and rb["pre_image_restored"] is True


def test_scene_details_list_form_and_bad_shape(tmp_path: Path) -> None:
    d = tmp_path / "d"
    d.mkdir()
    (d / "v1_full.json").write_text(json.dumps({"config": {**CONFIG, "bridgeid": A}, "lights": {"1": _light(1)},
                                                "scenes": {"s1": {"name": "S", "lights": ["1"]}}}))
    (d / "v1_scene_details.json").write_text(json.dumps([{"id": "s1", "name": "S", "lights": ["1"],
                                                          "lightstates": {"1": {"on": True, "bri": 9}}}]))
    p = stg.plan([stg.load_source(d)], preview=False)
    e = next(x for x in p.ledger if x.cls == "scenes")
    assert e.disposition == "staged" and e.extra["lightstates_from"] == "v1_scene_details"
    assert list(p.writes[("_lightstates", e.engine_id)].values()) == [{"on": True, "bri": 9}]
    (d / "v1_scene_details.json").write_text(json.dumps("not a scene map"))
    with pytest.raises(stg.StageRefused, match="v1_scene_details.json"):
        stg.load_source(d)


def test_disagreeing_scene_captures_quarantine_and_hold_both(tmp_path: Path) -> None:
    d = tmp_path / "d"
    d.mkdir()
    v1 = {"config": {**CONFIG, "bridgeid": A}, "lights": {"1": _light(1)},
          "scenes": {"s1": {"name": "S", "lights": ["1"]}, "s2": {"name": "T", "lights": ["1"]}}}
    (d / "v1_full.json").write_text(json.dumps(v1))
    (d / "v1_scene_lightstates.json").write_text(json.dumps({"s1": {"1": {"on": True}}, "s2": {"1": {"bri": 5}}}))
    (d / "v1_scene_details.json").write_text(json.dumps({"s1": {"lightstates": {"1": {"on": False}}},
                                                         "s2": {"lightstates": {"1": {"bri": 5}}}}))
    p = stg.plan([stg.load_source(d)], preview=False)
    e1, e2 = (next(x for x in p.ledger if x.cls == "scenes" and x.src_id == k) for k in ("s1", "s2"))
    assert e1.disposition == "quarantined" and e1.reasons == ["lightstate_sources_disagree"]
    assert p.writes[("_lightstates", e1.engine_id)] == {}  # inert: a recall changes no light
    cand = p.writes[("scenes", e1.engine_id)]["_import"]["lightstate_candidates"]
    assert set(cand) == {"v1_scene_lightstates", "v1_scene_details"}
    assert e2.disposition == "staged" and e2.extra["lightstates_from"] == "v1,v1_scene_details"


def test_ledger_cannot_overwrite_the_scene_details_capture(tmp_path: Path,
                                                           capsys: pytest.CaptureFixture[str]) -> None:
    d, _ = _details_dump(tmp_path)
    before = (d / "v1_scene_details.json").read_bytes()
    assert stg.main(["plan", str(d), "--no-preview", "--ledger", str(d / "v1_scene_details.json")]) == 2
    assert (d / "v1_scene_details.json").read_bytes() == before and "input files" in capsys.readouterr().err


def test_resourcelink_analysis_methods_are_labelled_per_link(full: stg.Plan) -> None:
    links = [e for e in full.ledger if e.cls == "resourcelinks"]
    assert len(links) == 58
    assert all(set(e.extra["analysis"]) == {"cluster_preview", "direct_decompile"} for e in links)
    assert all(e.extra["analysis"]["cluster_preview"] == e.extra["preview"] for e in links)
    a = full.summary()["resourcelinks"]["analysis"]
    assert {k: v for k, v in a["cluster_preview"].items() if k != "method"} == {"not_a_cluster": 39, "refused": 19}
    assert {k: v for k, v in a["direct_decompile"].items() if k != "method"} == {"decompiled": 14, "refused": 44}
    assert a["cluster_preview"]["method"] == stg.ANALYSIS_METHODS["cluster_preview"]
    off = stg.plan(stg.load_sources([FIXTURES / ip for ip in IPS]), preview=False)
    assert {e.extra["analysis"]["direct_decompile"] for e in off.ledger if e.cls == "resourcelinks"} == {"not_run"}


# ------------------------------------------------------------------ imported Tap Dial identity
DIAL = "0x0017880100000a04"


def _dial_source() -> stg.Source:
    uid = ":".join(DIAL[2:][i:i + 2] for i in range(0, 16, 2))
    rot_rule = {"name": "dial turn", "status": "enabled", "owner": "key:a",
                "conditions": [{"address": "/sensors/6/state/expectedrotation", "operator": "gt", "value": "0"},
                               {"address": "/sensors/6/state/lastupdated", "operator": "dx"}],
                "actions": [{"address": "/sensors/7/state", "method": "PUT", "body": {"status": 1}}]}
    return _src(A, sensors={
        "5": {"name": "Tap dial switch", "type": "ZLLSwitch", "modelid": "RDM002", "uniqueid": f"{uid}-01-fc00",
              "state": {"buttonevent": None}},
        "6": {"name": "Tap dial rotary", "type": "ZLLRelativeRotary", "modelid": "RDM002",
              "uniqueid": f"{uid}-01-fc00-0014", "state": {"rotaryevent": None, "expectedrotation": None}},
        "7": {"name": "memory", "type": "CLIPGenericStatus", "modelid": "m", "manufacturername": "m",
              "swversion": "1", "uniqueid": "m7", "state": {"status": 0}, "config": {"on": True}}},
        rules={"1": rot_rule})


def test_imported_tap_dial_keeps_its_sensor_ids_across_discovery_and_reconnect(tmp_path: Path) -> None:
    from tests.engine.conftest import make_rig
    from tests.engine.fake_z2m import FakeBroker, device
    p = stg.plan([_dial_source()], preview=False)
    sw, rot, mem = (p.idmap[A]["sensors"][k] for k in ("5", "6", "7"))
    rid = p.idmap[A]["rules"]["1"]
    led = {(x.cls, x.src_id): x for x in p.ledger}
    assert led[("sensors", "6")].disposition == "staged" and led[("rules", "1")].disposition == "staged"
    d = tmp_path / "stage"
    stg.stage(d, p)
    r = make_rig(d, zb=FakeBroker(devices=[device("Tap dial", DIAL, "RDM002", "accessory")]))
    try:
        assert r.e.gate() is None
        r.zb._deliver("bridge/devices", r.zb.devices, retain=True)  # discovered a second time
        r.settle(0.5)
        r.zb.drop_connection()
        r.settle()
        r.zb.reconnect()  # and a third, from the retained set after a reconnect
        r.settle(11)
        assert r.e.gate() is None
        assert r.e.store.meta["sensormap"][f"{DIAL}/switch"] == sw
        assert r.e.store.meta["sensormap"][f"{DIAL}/rotary"] == rot
        uids = [s.get("uniqueid") for s in r.e.res["sensors"].values()]
        assert len(uids) == len(set(uids)), uids  # no duplicate sensor for the dial
        assert r.e.res["sensors"][rot]["type"] == "ZLLRelativeRotary"
        r.zb.report(DIAL, action="dial_rotate_right_step", action_type="step", action_time=5,
                    action_direction="right")
        r.settle(0.5)
        assert r.e.res["sensors"][rot]["state"]["rotaryevent"] == 1
        assert r.e.res["sensors"][mem]["state"]["status"] == 1
        assert [x for _, x in r.e.fired] == [rid]  # the staged rule, once
    finally:
        r.e.store.close()


# ------------------------------------------------- replay CLI presses each model's own buttons
def test_replay_cli_presses_a_wall_switch_with_its_own_buttons(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from hue_bridge_ui.importer.replay import main
    wall = {"name": "Wall switch", "type": "ZLLSwitch", "modelid": "RDM004",
            "uniqueid": "00:17:88:01:00:00:02:01-01-fc00", "state": {"buttonevent": None}}
    rule = {"name": "left short", "status": "enabled", "owner": "key:a",
            "conditions": [{"address": "/sensors/5/state/buttonevent", "operator": "eq", "value": "1002"},
                           {"address": "/sensors/5/state/lastupdated", "operator": "dx"}],
            "actions": [{"address": "/groups/0/action", "method": "PUT", "body": {"on": True}}]}
    p = stg.plan([_src(A, lights={"1": _light(1)}, sensors={"5": wall}, rules={"1": rule})], preview=False)
    d = tmp_path / "stage"
    stg.stage(d, p)
    assert main(["--state", str(d), "--settle", "0.5"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["switches"] == 1
    assert {r["button"] for r in out["rows"]} == {"left", "right"}
    assert out["rules_fired"] == 1 and out["presses_firing"] >= 1
    assert [r["button"] for r in out["rows"] if r["fired"]] == ["left"]
