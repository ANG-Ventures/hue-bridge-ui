"""Schedule units and negatives: model validation, the five localtime forms and their
canonical emit, `key_token` round trip, the command locator, EMBED_REFUSED (refused cases + the v0.1 bodies
that still install), schedule CAPACITY at the reserve boundary, the key-leg ownership negatives, the alerts' pure
core, and the client's generation tokens (two generations stay distinct, owner tokens unchanged)."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

import pytest
from hypothesis import given, strategies as st

from hue_bridge_ui.backend import BridgeView, CompileError, Reason
from hue_bridge_ui.backend.hue_v1_rules.compiler import compile_automation, localtime_of
from hue_bridge_ui.capacity import RESERVE
from hue_bridge_ui.core.address import Class, Resource, canonical, generation_token, key_token, localtime_form, parse
from hue_bridge_ui.core.ownership import Ownership, OwnershipContext, WriteKind, classify, permitted
from hue_bridge_ui.core.receipts import OpKind, OpOutcome, Receipt, ReceiptOp
from hue_bridge_ui.core.refs import check_compiled_schedule, embed_violations, schedule_command_locator
from hue_bridge_ui.core.tag import make_tag, place_tag
from hue_bridge_ui.core.volatility import Role, volatile_fields
from hue_bridge_ui.model.automation import (
    At, Automation, Behavior, Every, ModelError, On, SetGroup, TimeWindow, from_json, to_json,
)
from hue_bridge_ui.schedules import due_times, rekey_plan, schedule_alerts
from hue_bridge_ui.writer.errors import Code, WriteFailed, WriteRefused
from hue_bridge_ui.writer.writer import Op, Plan
from tests.schedules.conftest import SRig

G1, G2 = "0a1b2c3d", "9f8e7d6c"
TOK = f"key:sched@{G1}"


# ------------------------------------------------------------------ model validation
@pytest.mark.parametrize("bad", [
    lambda: At("6:30:00"), lambda: At("24:00:00"), lambda: At("06:30:00", ("xyz",)),
    lambda: At("06:30:00", ("mon", "mon")), lambda: At("06:30:00", random_s=3601), lambda: At("06:30:00", random_s=-1),
    lambda: On("2026-11-03 10:00:00"), lambda: On("2026-02-30T10:00:00x"), lambda: Every(59), lambda: Every(60, 0),
    lambda: Every(60, 100), lambda: Every(60, times="2"),  # type: ignore[arg-type]
    lambda: Every(True),
])
def test_model_refuses(bad: Any) -> None:
    with pytest.raises(ModelError):
        bad()


def test_model_bounds_accepted_and_round_trip() -> None:
    for t in (At("00:00:00"), At("23:59:59", ("sun",), random_s=3600), On("2026-12-31T23:59:59"), Every(60),
              Every(60, 1), Every(359999, 99, random_s=1)):
        a = Automation("m", "M", (Behavior(t, (SetGroup("82", on=True),)),))
        assert from_json(json.loads(json.dumps(to_json(a)))) == a


# ------------------------------------------------------------------ the five forms + canonical emit
@pytest.mark.parametrize("t,want,form", [
    (At("06:30:00", ("mon", "fri")), "W068/T06:30:00", "F1"),
    (At("06:30:00"), "W127/T06:30:00", "F1"),
    (On("2026-11-03T10:00:00"), "2026-11-03T10:00:00", "F2"),
    (Every(600), "R/PT00:10:00", "F3"),
    (Every(60, 3), "R03/PT00:01:00", "F4"),
    (At("22:00:00", random_s=900), "W127/T22:00:00A00:15:00", "F1"),
    (Every(3600, 2, random_s=30), "R02/PT01:00:00A00:00:30", "F4"),
])
def test_localtime_forms(t: Any, want: str, form: str) -> None:
    lt = localtime_of(t)
    assert lt == want
    f = localtime_form(lt)
    assert f is not None and f.form == form and f.jitter_s == t.random_s


@pytest.mark.parametrize("lt", ["W0/T06:30:00", "W128/T06:30:00", "T06:30:00", "R00/PT00:01:00", "R/PT00:00:00",
                                "PT00:01:00", "W127/T06:30:00A00:00:00", "W127/T06:30:00/T07:00:00", "", "R1/PT00:01:00"])
def test_localtime_forms_refuse(lt: str) -> None:
    assert localtime_form(lt) is None


# ------------------------------------------------------------------ key_token + locator
@given(st.from_regex(r"[a-z]{1,8}", fullmatch=True), st.from_regex(r"[0-9a-f]{8}", fullmatch=True))
def test_key_token_round_trip(label: str, h: str) -> None:
    tok = generation_token(label, h)
    assert key_token(tok) == (label, h)
    assert key_token(f"/api/{tok}/sensors/5/state") == (label, h)


@pytest.mark.parametrize("bad", ["key:web", "key:0a1b2c3d", "key:sched@0A1B2C3D", "key:sched@0a1b2c3", "sched@0a1b2c3d",
                                 None, 7])
def test_key_token_refuses(bad: object) -> None:
    assert key_token(bad) is None


def _sched(addr: str = f"/api/{TOK}/sensors/5/state", **kw: Any) -> dict[str, Any]:
    return {"name": "x ha:AAAAAA", "description": "Hue Bridge UI automation x",
            "command": {"address": addr, "method": "PUT", "body": {"status": 1}},
            "localtime": "R/PT00:01:00", "status": "enabled", "recycle": False, **kw}


def test_locator() -> None:
    loc = schedule_command_locator(_sched())
    assert loc is not None and (loc.label, loc.hmac8, loc.sensor) == ("sched", G1, "5")
    assert schedule_command_locator(_sched("/api/key:sched@0a1b2c3d/sensors/$ref:k0/state")) is not None
    for addr in ("/api/key:web/sensors/5/state", "/sensors/5/state", f"/api/{TOK}/groups/5/action",
                 f"/api/{TOK}/sensors/5/config", f"/api/{TOK}/sensors/5/state/x"):
        assert schedule_command_locator(_sched(addr)) is None, addr
    b = _sched()
    b["command"]["method"] = "POST"
    assert schedule_command_locator(b) is None
    # the parsed address is the same resource core.address.parse gives (one address grammar)
    assert canonical(parse(loc.address)) == "/sensors/5/state"


# ------------------------------------------------------------------ EMBED_REFUSED
KEYLIKE = "A" * 20 + "b" * 20


@pytest.mark.parametrize("body,why", [
    (_sched(f"/api/key:canary@{G1}/sensors/5/state"), "label"),
    (_sched(f"/api/key:sched@{G2}/sensors/5/state"), "generation"),
    (_sched("/api/key:193f0277/sensors/5/state"), "command"),
    (_sched(description=f"see {KEYLIKE}"), "description"),
    (_sched(name="/api/x/sensors"), "name"),
    (_sched(name="key:sched@0a1b2c3d"), "name"),
])
def test_embed_refused(body: dict[str, Any], why: str) -> None:
    out = embed_violations(body, frozenset({G1}))
    assert out and any(why in x for x in out), out


def test_embed_diagnostic_never_carries_the_key() -> None:
    for body in ({"command": {"body": {KEYLIKE: 1}}}, _sched(description={KEYLIKE: {"x": 1}})):
        out = embed_violations(body, frozenset())
        assert out and any("key-bearing" in x for x in out), out
        assert KEYLIKE not in json.dumps(out), out


def test_embed_clean() -> None:
    assert embed_violations(_sched(), frozenset({G1})) == []
    assert embed_violations({"status": "disabled"}, frozenset({G1})) == []


def test_embed_refused_at_the_writer_and_the_wire(srig: SRig) -> None:
    """A schedule create with a raw key in its description: refused EMBED_REFUSED before a byte leaves."""
    n = len(srig.rb.writes)
    sensor = Op(OpKind.create, parse("/sensors/$ref:k"),
                {"name": "k", "type": "CLIPGenericStatus", "modelid": "HueBridgeUIMemory", "manufacturername": "hue_bridge_ui",
                 "swversion": "1.0", "uniqueid": "hue-bridge-ui-x", "recycle": False, "state": {"status": 0}})
    bad = _sched(f"/api/{srig.token('g1')}/sensors/$ref:k/state", description=f"x {srig.keys['g1']}")
    with pytest.raises(WriteRefused) as e:
        srig.w.execute(Plan(srig.w.bridge_id, "x", (sensor, Op(OpKind.create, parse("/schedules/$ref:t"), bad))),
                       principal="ace")
    assert e.value.code is Code.EMBED_REFUSED
    assert len(srig.rb.writes) == n
    assert any(k == "EMBED_REFUSED" for k, _, _ in srig.alerts)


@pytest.mark.parametrize("typ,cbody,ok", [("CLIPGenericFlag", {"status": 1}, False),
                                          ("CLIPGenericStatus", {"flag": True}, False),
                                          ("CLIPGenericFlag", {"flag": True}, True)])
def test_command_field_matches_the_sensor_type(srig: SRig, typ: str, cbody: dict[str, Any], ok: bool) -> None:
    """`{status}` into a GenericFlag lands, then the bridge rejects it at every fire."""
    sensor = Op(OpKind.create, parse("/sensors/$ref:k"),
                {"name": "k", "type": typ, "modelid": "HueBridgeUIMemory", "manufacturername": "hue_bridge_ui",
                 "swversion": "1.0", "uniqueid": "hue-bridge-ui-x", "recycle": False,
                 "state": {"flag": False} if typ == "CLIPGenericFlag" else {"status": 0}})
    sched = _sched(f"/api/{srig.token('g1')}/sensors/$ref:k/state")
    sched["command"]["body"] = cbody
    sched["autodelete"] = False
    sched["localtime"] = "R10/PT00:01:00"
    n = len(srig.rb.writes)
    plan = Plan(srig.w.bridge_id, "x", (sensor, Op(OpKind.create, parse("/schedules/$ref:t"), sched)))
    if ok:
        rec = srig.w.execute(plan, principal="ace")
        srig.w.revert(rec.receipt_id, principal="ace")
        return
    with pytest.raises(WriteRefused) as e:
        srig.w.execute(plan, principal="ace")
    assert e.value.code is Code.SHAPE and "schedule_command_field" in str(e.value)
    assert len(srig.rb.writes) == n


def test_v01_bodies_with_key_text_still_install(srig: SRig) -> None:
    """The EMBED scan is field-scoped to schedule bodies: a rule NAME with `key:` text and a scene with
    appdata still install (the tokeniser-miss sweep covers raw keys everywhere)."""
    rule = {"name": "key:web is fine", "status": "enabled", "recycle": False,
            "conditions": [{"address": "/groups/82/state/any_on", "operator": "dx"}],
            "actions": [{"address": "/groups/82/action", "method": "PUT", "body": {"on": True}}]}
    scene = {"name": "key: scene", "lights": ["8"], "type": "LightScene", "recycle": False,
             "lightstates": {"8": {"on": True, "bri": 10}}}
    r = srig.w.execute(Plan(srig.w.bridge_id, "v01", (Op(OpKind.create, parse("/rules/$ref:r"), rule),
                                                       Op(OpKind.create, parse("/scenes/$ref:s"), scene))),
                       principal="ace")
    assert all(o.outcome is OpOutcome.ok for o in r.ops)
    srig.w.revert(r.receipt_id, principal="ace")


# ------------------------------------------------------------------ compiled-shape allowlist
def test_compiled_schedule_shape() -> None:
    def res(b: dict[str, Any]) -> Resource:
        return Resource(Class.schedules, "$ref:t", b)
    assert check_compiled_schedule(res(_sched())) == []
    # unbounded forms (F1 W-mask, F3 `R/`) carry no autodelete: the bridge refuses it (error 6, measured on a bridge)
    for lt in ("W127/T06:30:00", "R/PT00:01:00", "W127/T06:30:00A00:00:30"):
        assert check_compiled_schedule(res(_sched(localtime=lt, autodelete=False))), lt
        assert check_compiled_schedule(res(_sched(localtime=lt))) == [], lt
    # bounded forms (F2 one-shot, F4 `Rnn/`) keep autodelete:false so a spent schedule keeps its slot
    for lt in ("2026-11-03T06:30:00", "R03/PT00:01:00", "2026-11-03T06:30:00A00:00:30"):
        assert check_compiled_schedule(res(_sched(localtime=lt, autodelete=False))) == [], lt
        assert check_compiled_schedule(res(_sched(localtime=lt))), lt
    for bad in (_sched(recycle=True), _sched(localtime="PT00:01:00"), _sched(localtime="R03/PT00:01:00", autodelete=True),
                _sched(extra=1)):
        assert check_compiled_schedule(res(bad)), bad
    b = _sched()
    b["command"]["body"] = {"on": True}
    assert check_compiled_schedule(res(b))


# ------------------------------------------------------------------ CAPACITY at the 100-schedule cap
def _view(sched_available: int, token: str = TOK) -> BridgeView:
    caps = {c: {"total": 250, "available": 100} for c in ("rules", "sensors", "resourcelinks", "scenes")}
    caps["schedules"] = {"total": 100, "available": sched_available}
    return BridgeView("EC5EEDFFFEAF55DC", {(Class.groups, "82"): Resource(Class.groups, "82", {"lights": ["8"]})},
                      caps, frozenset({"key:web"}), sched_token=token)


AUTO = Automation("cap", "Cap", (Behavior(At("06:30:00"), (SetGroup("82", on=True),)),))


@pytest.mark.parametrize("delta_off,ok", [(-1, False), (0, True), (1, True)])
def test_schedule_capacity_boundary(delta_off: int, ok: bool) -> None:
    avail = 1 + RESERVE["schedules"] + delta_off  # delta = 1 schedule
    if ok:
        assert compile_automation(AUTO, _view(avail)).delta["schedules"] == 1
    else:
        with pytest.raises(CompileError) as e:
            compile_automation(AUTO, _view(avail))
        assert e.value.reason is Reason.CAPACITY and f"{avail} free" in e.value.detail


def test_writer_capacity_by_the_bridge_number(srig: SRig) -> None:
    """Negative: a plan leaving 1 schedule free -> CAPACITY by the bridge number (the writer re-reads it)."""
    plan = srig.backend.compile(AUTO, srig.backend.view(srig.w.bridge_id))
    total = 100
    srig.rb.dump["_capabilities"]["schedules"] = {"total": total}
    for i in range(total - len(srig.rb.dump.get("schedules", {})) - 2):  # leave exactly 2 free
        srig.rb.dump["schedules"][str(1000 + i)] = {"name": "pad", "localtime": "PT00:01:00", "status": "disabled",
                                                     "command": {"address": "/api/x/sensors/1/state", "method": "PUT",
                                                                 "body": {"status": 1}}}
    n = len(srig.rb.writes)
    with pytest.raises((WriteRefused, WriteFailed, CompileError)) as e:
        srig.backend.install(plan)
    assert "CAPACITY" in str(e.value) and "available 2" in str(e.value)
    assert len(srig.rb.writes) == n


def test_no_sched_key_refuses() -> None:
    with pytest.raises(CompileError) as e:
        compile_automation(AUTO, _view(50, token=""))
    assert e.value.reason is Reason.SCHEDULE_KEY_MISSING


# ------------------------------------------------------------------ ownership: key leg negatives
class _Idx:
    def __init__(self, r: Resource | None) -> None:
        self.r = r

    def lookup(self, bridge_id: str, cls: Class, id: str) -> Receipt | None:
        if self.r is None or (cls, id) != (self.r.cls, self.r.id):
            return None
        return Receipt("rc", "B", "a", "", "ace", (ReceiptOp(self.r.address, OpKind.create, None, dict(self.r.body),
                                                             OpOutcome.ok),))


def test_renamed_foreign_schedule_is_recovered_claim_and_refused() -> None:
    t = make_tag()
    canary = Resource(Class.schedules, "7", _sched("/api/key:canary/sensors/5/state", name=place_tag(
        Class.schedules, "x", t)))
    v = classify(canary, OwnershipContext(frozenset({"key:web"}), _Idx(None), "B"))
    assert v.ownership is Ownership.recovered_claim
    assert not any(permitted(v.ownership, k, (), cls=Class.schedules) for k in WriteKind)


def test_command_rewritten_to_foreign_key_is_foreign_conflict() -> None:
    ours = Resource(Class.schedules, "7", _sched(name=place_tag(Class.schedules, "x", make_tag())))
    ctx = OwnershipContext(frozenset({"key:web"}), _Idx(ours), "B")
    assert classify(ours, ctx).ownership is Ownership.ours
    hijacked = Resource(ours.cls, ours.id, {**ours.body, "command": {**ours.body["command"],
                                                                    "address": "/api/key:canary@11111111/sensors/5/state"}})
    v = classify(hijacked, ctx)
    assert v.ownership is Ownership.foreign and v.conflict and "key" in v.reason


# ------------------------------------------------------------------ VOLATILE_V2
def test_one_shot_status_volatile_recurring_not() -> None:
    one = Resource(Class.schedules, "1", _sched(localtime="2026-11-03T10:00:00"))
    rec = Resource(Class.schedules, "1", _sched(localtime="R/PT00:01:00"))
    assert "status" in volatile_fields(one, Role.revert_preflight)
    assert "status" in volatile_fields(Resource(Class.schedules, "1", _sched(localtime="R02/PT00:01:00")),
                                       Role.revert_preflight)
    assert "status" not in volatile_fields(rec, Role.revert_preflight)


# ------------------------------------------------------------------ alerts, pure
def _ours_view(lt: str, *, created: str, starttime: str | None, last: str, gen: str = G1) -> tuple[Any, Any]:
    body = _sched(f"/api/key:sched@{gen}/sensors/5/state", localtime=lt, created=created)
    if starttime:
        body["starttime"] = starttime
    sch = Resource(Class.schedules, "7", {**body, "name": place_tag(Class.schedules, "x", make_tag())})
    view = {(Class.schedules, "7"): sch,
            (Class.sensors, "5"): Resource(Class.sensors, "5", {"type": "CLIPGenericStatus", "state": {"lastupdated": last}})}
    return view, OwnershipContext(frozenset({"key:web"}), _Idx(sch), "B")


NOW = datetime(2026, 11, 3, 20, 0, 0)  # UTC; local = 12:00 (PST, 28800 s)


@pytest.mark.parametrize("lt,start,last,missed", [
    ("R/PT00:10:00", "2026-11-03T19:00:00", "2026-11-03T19:50:00", False),  # last fire on time
    ("R/PT00:10:00", "2026-11-03T19:00:00", "2026-11-03T19:40:00", True),   # 19:50 missed (by 19:52)
    ("W127/T11:59:00", None, "2026-11-02T19:59:00", False),                 # due 19:59Z, grace not yet over
    ("W127/T11:50:00", None, "2026-11-02T19:50:00", True),                  # due 19:50Z today, sensor at yesterday's
    ("W127/T11:50:00A00:00:30", None, "2026-11-03T19:49:35", False),        # early fire inside the 2-sided window
    ("W001/T11:50:00", None, "never", True),                                # Sunday 11-01, after creation: missed
    ("W004/T11:50:00", None, "never", False),                               # Friday only: none since creation
    ("2026-11-03T11:50:00", None, "2026-11-03T19:50:00", False),
    ("2026-11-03T11:50:00", None, "none", True),
])
def test_missed_fire_pure(lt: str, start: str | None, last: str, missed: bool) -> None:
    view, ctx = _ours_view(lt, created="2026-11-01T00:00:00", starttime=start, last=last)
    out = schedule_alerts(view, ctx, current=TOK, whitelist=frozenset({G1}), utc_now=NOW, utc_minus_local_s=28800)
    assert ("missed_fire" in [a.kind for a in out]) is missed, out


def test_stale_and_missing_pure() -> None:
    view, ctx = _ours_view("R/PT00:10:00", created="2026-11-03T19:00:00", starttime="2026-11-03T19:00:00",
                           last="2026-11-03T19:50:00")
    def kinds(current: str, whitelist: frozenset[str]) -> list[str]:
        return sorted(a.kind for a in schedule_alerts(view, ctx, current=current, whitelist=whitelist, utc_now=NOW,
                                                      utc_minus_local_s=28800))
    assert kinds(current=TOK, whitelist=frozenset({G1})) == []
    assert kinds(current=f"key:sched@{G2}", whitelist=frozenset({G1, G2})) == ["schedule_key_stale"]
    assert kinds(current=TOK, whitelist=frozenset()) == ["schedule_key_missing", "schedule_key_stale"]
    assert kinds(current=f"key:sched@{G2}", whitelist=frozenset({G1})) == ["schedule_key_missing",
                                                                          "schedule_key_stale"]


def test_rekey_plan_pure() -> None:
    view, ctx = _ours_view("R/PT00:10:00", created="x", starttime=None, last="x")
    [(addr, body, tag)] = rekey_plan(view, ctx, f"key:sched@{G2}")
    assert canonical(addr) == "/schedules/7" and body["command"]["address"] == f"/api/key:sched@{G2}/sensors/5/state"
    assert tag is not None
    assert rekey_plan(view, ctx, TOK) == []


def test_due_times_f4_stops_after_times() -> None:
    f = localtime_form("R02/PT00:10:00")
    assert f is not None
    d = due_times(f, {"starttime": "2026-11-03T19:00:00"}, utc_now=NOW, utc_minus_local_s=28800)
    assert [x.strftime("%H:%M") for x in d] == ["19:10", "19:20"]


# ------------------------------------------------------------------ client: generation tokens
def test_client_generation_tokens(srig: SRig) -> None:
    """Two generations of `sched` are distinct tokens in a schedule command; owner tokens keep their usual form."""
    full = srig.w.reader.full()
    assert srig.w.reader.generation(srig.keys["g1"]) == srig.token("g1")
    assert srig.token("g1") != srig.token("g2")
    assert srig.w.reader.generation(srig.keys["web"]).startswith("key:web@")
    blob = json.dumps(full)
    for raw in srig.keys.values():
        assert raw not in blob
    owners = {r.get("owner") for r in full["rules"].values()}
    assert not any("@" in str(o) for o in owners)


def test_rekeyed_only() -> None:
    from hue_bridge_ui.core.refs import rekeyed_only
    a = _sched()
    assert rekeyed_only(a, _sched(f"/api/key:sched@{G2}/sensors/5/state"))
    assert not rekeyed_only(a, _sched(f"/api/key:canary@{G2}/sensors/5/state"))  # not our label
    assert not rekeyed_only(a, _sched(f"/api/key:sched@{G2}/sensors/6/state"))  # another sensor
    b = _sched(f"/api/key:sched@{G2}/sensors/5/state")
    b["command"]["body"] = {"status": 2}
    assert not rekeyed_only(a, b)


def test_schedule_rename_keeps_the_ownership_tag(srig: SRig) -> None:
    view = srig.backend.view(srig.w.bridge_id)
    rec = srig.backend.install(srig.backend.compile(Automation("rn", "S rn", (Behavior(
        Every(60), (SetGroup("82", on=True, transitiontime=0),)),)), view))
    op = next(o for o in rec.ops if o.addr.cls is Class.schedules)
    tag = op.post_image["name"].rsplit(" ", 1)[1] if op.post_image else ""
    # a schedule modify carries its command (refs parse it); the rename is the name change alongside it
    assert op.post_image is not None
    body = {"name": "renamed", "command": op.post_image["command"]}
    rn = srig.w.execute(Plan(srig.w.bridge_id, "rename", (
        Op(OpKind.modify, parse(f"/schedules/{op.addr.id}"), body, expect_tag=tag),)), principal="ace")
    assert srig.rb.dump["schedules"][op.addr.id]["name"] == f"renamed {tag}"
    assert rn.ops[0].outcome is OpOutcome.ok
    # still ours by tag: a second rename back (expect_tag = the same tag) is accepted, then the install uninstalls
    back = {"name": op.post_image["name"].rsplit(" ", 1)[0], "command": op.post_image["command"]}
    srig.w.execute(Plan(srig.w.bridge_id, "rename back", (
        Op(OpKind.modify, parse(f"/schedules/{op.addr.id}"), back, expect_tag=tag),)), principal="ace")
    assert srig.rb.dump["schedules"][op.addr.id]["name"] == op.post_image["name"]
    srig.backend.uninstall(srig.w.store.get(rec.receipt_id) or rec)
    assert op.addr.id not in srig.rb.dump["schedules"]
