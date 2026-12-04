"""The ID_POISONED referrer map is journaled with the PLAN, before the first create
and the reap waiver matches the referrer's IDENTITY, not its address.
Plus the concrete-id cycle check gets its own test on the path poison does not cover: a loop
through OUR OWN earlier install (the `concrete-cycle` mutant once survived)."""

from __future__ import annotations

import json
import signal
import subprocess
import sys

import pytest

from hue_bridge_ui.backend import CompileError, Reason
from hue_bridge_ui.core.address import Class
from hue_bridge_ui.model.automation import Automation, Behavior, GroupPower, SetGroup, SetVirtual, Virtual, VirtualValue
from tests._fixtures import DEV_BRIDGE
from tests._fixtures import REPO
from tests.compiler.test_install import CHILD, R, _cycle, _plan, _sw, r  # noqa: F401  (r is the fixture)


def _dead_foreign(sid: str, name: str = "Other app rule") -> dict:
    return {"name": name, "owner": "someoneelse", "status": "resourcedeleted", "recycle": False, "created": "x",
            "conditions": [{"address": f"/sensors/{sid}/state/status", "operator": "eq", "value": "1"}],
            "actions": [{"address": "/groups/82/action", "method": "PUT", "body": {"on": False}}]}


def _crash_after_first_create(r: R, src: Automation) -> None:
    """Install `src` in a child that is SIGKILLed right after op 0's outcome is journaled: the plan stays open in
    the journal (no receipt), exactly the unsettled case the post-failure annotation could not reach."""
    plan = _plan(r, src)
    r.w.close()
    pf = r.tmp / "plan.json"
    pf.write_text(json.dumps({"automation_id": plan.automation_id, "snapshot": dict(plan.source_snapshot),
                              "ops": [{"cls": o.addr.cls.value, "id": o.addr.id, "body": dict(o.body)}
                                      for o in plan.ops]}))
    code = CHILD.format(repo=str(REPO), bid=DEV_BRIDGE, key=str(r.keyfile), journal=str(r.tmp / "j" / "j.jsonl"),
                        db=str(r.tmp / "s.db"), ca=str(r.pki.ca), port=r.port, plan=str(pf))
    code = code.replace('int(payload.get("op", -1)) == 2', 'int(payload.get("op", -1)) == 0')
    p = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
    assert p.returncode == -signal.SIGKILL, p.stderr


def _setup_poisoned_crash(r: R) -> tuple[str, str]:
    sw = _sw(r)
    nxt = str(max(int(i) for i in r.rb.dump["sensors"] if str(i).isdigit()) + 1)  # the id op 0 is handed
    rid = str(max((int(i) for i in r.rb.dump["rules"] if str(i).isdigit()), default=0) + 1)
    r.rb.dump["rules"][rid] = _dead_foreign(nxt)
    _crash_after_first_create(r, _cycle(sw))
    assert ("sensors", nxt) in r.ours_on_bridge(), "the kill should leave op 0's sensor on the poisoned id"
    return nxt, rid


def test_crash_after_a_poisoned_create_still_reaps_with_the_journaled_map(r: R) -> None:  # noqa: F811
    nxt, rid = _setup_poisoned_crash(r)
    before = dict(r.rb.dump["rules"][rid])
    r.reopen()  # the reconciler closes the plan from the journal: its snapshot is the plan's, map included
    rec = next(x for x in (r.w.store.get(i) for i, _, _ in r.w.store.all_rows()) if x and x.automation_id == "auto:cyc")
    assert f"/rules/{rid}" in (rec.source_snapshot.get("poisoned") or {}).get(f"/sensors/{nxt}", {})
    assert r.be.reap_partial(DEV_BRIDGE) == [rec.receipt_id]
    assert r.ours_on_bridge() == [] and nxt not in r.rb.dump["sensors"]
    assert r.rb.dump["rules"][rid] == before  # the foreign rule is never written


def test_a_referrer_replaced_under_the_same_id_is_not_waived(r: R) -> None:  # noqa: F811
    nxt, rid = _setup_poisoned_crash(r)
    original = dict(r.rb.dump["rules"][rid])
    r.rb.dump["rules"][rid] = _dead_foreign(nxt, name="A different rule")  # same id, another rule
    r.reopen()
    assert r.be.reap_partial(DEV_BRIDGE) == []
    assert nxt in r.rb.dump["sensors"], "a replaced referrer must not be waived"
    assert any(k == "install_cleanup_failed" and "reverse_ref" in d for k, _, d in r.alerts), r.alerts
    r.rb.dump["rules"][rid] = original  # the rule that named the id before our create: waived
    assert len(r.be.reap_partial(DEV_BRIDGE)) == 1
    assert r.ours_on_bridge() == []


def test_concrete_cycle_through_our_own_install_is_refused_before_the_first_rule(r: R) -> None:  # noqa: F811
    """Install A reads sensor X and writes group 82; X is then deleted and the bridge hands X to install B's memory
    sensor. Symbolically B (82 on/off -> @m) and A (X -> 82) do not meet; with B's concrete id they loop. A is
    OURS, so poisoned_ids (foreign referrers only) is empty, and the concrete-id cycle check alone refuses it."""
    x = r.rb.add_sensor({"name": "standin", "type": "CLIPGenericStatus", "uniqueid": "standin-v", "modelid": "x",
                         "swversion": "1", "manufacturername": "x", "state": {"status": 0}})
    assert int(x) == max(int(i) for i in r.rb.dump["sensors"] if str(i).isdigit()), "X must be the next id"
    a = r.be.install(_plan(r, Automation("aa", "aa", (Behavior(VirtualValue(x, 1), (SetGroup("82", on=False),)),
                                                       Behavior(VirtualValue(x, 0), (SetGroup("82", on=True),))))))
    del r.rb.dump["sensors"][x]  # deleted in the Hue app; A's rules still name it
    src = Automation("bb", "bb", (Behavior(GroupPower("82", on=True), (SetVirtual("@m", 1),)),
                                  Behavior(GroupPower("82", on=False), (SetVirtual("@m", 0),))), virtuals=(Virtual("m"),))
    plan = _plan(r, src)  # symbolic: @m is nobody's trigger, so compile accepts
    rules_before = sorted(r.rb.dump["rules"])
    with pytest.raises(CompileError) as e:
        r.be.install(plan)
    assert e.value.reason is Reason.CYCLE, e.value
    assert sorted(r.rb.dump["rules"]) == rules_before, "a rule was created"
    rec = next(x_ for x_ in (r.w.store.get(i) for i, _, _ in r.w.store.all_rows())
               if x_ and x_.automation_id == "auto:bb")
    assert [o.addr.id for o in rec.ops if o.addr.cls is Class.sensors] == [x], "the bridge must reuse X for B"
    # A's rules (ours, another automation) still name X, so the writer keeps B's sensor (it still has referrers) and the
    # receipt stays marked; once A is gone the next reap removes it
    assert x in r.rb.dump["sensors"] and rec.source_snapshot.get("cleanup_pending") is True
    r.be.uninstall(a)
    assert r.be.reap_partial(DEV_BRIDGE) == [rec.receipt_id]
    assert r.ours_on_bridge() == []



# ------------------------------------------------------------------ condition identity
def test_dx_on_one_field_is_not_hidden_by_eq_on_another() -> None:
    from hue_bridge_ui.web import programs as prog
    out = prog.describe_rule({"conditions": [{"address": "/groups/1/state/any_on", "operator": "dx"},
                                             {"address": "/groups/1/state/all_on", "operator": "eq", "value": "false"}],
                              "actions": []}, {})
    assert "on/off changes" in out, out
    # the one intended pairing stays implied: lastupdated beside a field of the same sensor
    out = prog.describe_rule({"conditions": [{"address": "/sensors/5/state/buttonevent", "operator": "eq",
                                              "value": "1002"},
                                             {"address": "/sensors/5/state/lastupdated", "operator": "dx"}],
                              "actions": []}, {})
    assert "changes" not in out and out.startswith("button 1 tap"), out


def test_tagged_referrer_rewritten_under_its_tagged_name_is_another_identity() -> None:
    from hue_bridge_ui.core.address import Resource
    from hue_bridge_ui.core.tag import make_tag, place_tag
    from hue_bridge_ui.writer.writer import referrer_identity
    name = place_tag(Class.rules, "Other app", make_tag())
    a = Resource(Class.rules, "9", {"name": name, "owner": "o", "created": "x",
                                    "conditions": [{"address": "/sensors/48/state/status", "operator": "eq",
                                                    "value": "1"}],
                                    "actions": [{"address": "/groups/82/action", "method": "PUT", "body": {"on": False}}]})
    b = Resource(Class.rules, "9", {**a.body, "actions": [{"address": "/groups/1/action", "method": "PUT",
                                                           "body": {"on": True}}]})
    moved = Resource(Class.rules, "9", {**a.body, "status": "resourcedeleted", "lasttriggered": "2026-11-01T00:00:00"})
    assert referrer_identity(a) != referrer_identity(b)
    assert referrer_identity(a) == referrer_identity(moved), "status/lasttriggered are not identity"


def test_poisoned_install_whose_removal_fails_does_not_claim_nothing_stayed(r: R, monkeypatch) -> None:  # noqa: F811
    """The cleanup can fail; the refusal then says the removal did not finish, and the words never
    promise that nothing is installed."""
    from hue_bridge_ui.web import programs as prog
    from hue_bridge_ui.writer.errors import WriteFailed
    sw = _sw(r)
    nxt = str(max(int(i) for i in r.rb.dump["sensors"] if str(i).isdigit()) + 1)
    rid = str(max((int(i) for i in r.rb.dump["rules"] if str(i).isdigit()), default=0) + 1)
    r.rb.dump["rules"][rid] = _dead_foreign(nxt)
    plan = _plan(r, _cycle(sw))

    def boom(w, receipt_id):  # noqa: ANN001
        raise WriteFailed("bridge timeout", receipt_id)
    monkeypatch.setattr(r.be, "_cleanup", boom)
    with pytest.raises(CompileError) as e:
        r.be.install(plan)
    assert e.value.reason is Reason.ID_POISONED and "NOT finished" in e.value.detail, e.value
    assert ("sensors", nxt) in r.ours_on_bridge()
    words = prog.reason_words("ID_POISONED")
    assert "installed nothing" not in words and "retried" in words
    monkeypatch.undo()
    assert r.be.reap_partial(DEV_BRIDGE) and r.ours_on_bridge() == []


# ------------------------------------------------------------------ a poisoned id on the final rule create
class _Crash(BaseException):
    """The process dies here (nothing after it runs, no except clause catches it)."""


def test_final_create_on_a_poisoned_id_closes_failed_before_any_crash_window(r: R, monkeypatch) -> None:  # noqa: F811
    """The FINAL rule create of the plan (only the bundle follows it) is handed a poisoned id. The check runs inside the writer, before the receipt
    closes, so the receipt is closed FAILED with `cleanup_pending` in one record. A crash right after that (before
    any cleanup or annotation) leaves a marked receipt, and the reap after reopen removes the install."""
    sw = _sw(r)
    plan = _plan(r, _cycle(sw))
    n_rules = sum(1 for o in plan.ops if o.addr.cls is Class.rules)
    assert plan.ops[-1].addr.cls is Class.resourcelinks and plan.ops[-2].addr.cls is Class.rules
    fid = str(max((int(i) for i in r.rb.dump["rules"] if str(i).isdigit()), default=0) + 1)
    last = str(int(fid) + n_rules)  # the id the bridge hands the plan's final rule create
    r.rb.dump["rules"][fid] = {**_dead_foreign("0"),
                               "conditions": [{"address": f"/rules/{last}/state/lasttriggered", "operator": "dx"}]}
    plan = _plan(r, _cycle(sw))  # recompiled against the view with the foreign rule

    def crash(*a, **k):  # noqa: ANN002, ANN003
        raise _Crash()
    monkeypatch.setattr(r.w, "annotate", crash)
    monkeypatch.setattr(r.be, "_cleanup", crash)
    with pytest.raises(_Crash):
        r.be.install(plan)
    monkeypatch.undo()
    assert ("rules", last) in r.ours_on_bridge(), "the final create should have landed on the poisoned id"
    r.reopen()
    rec = next(x for x in (r.w.store.get(i) for i, _, _ in r.w.store.all_rows()) if x and x.automation_id == "auto:cyc")
    assert rec.source_snapshot.get("cleanup_pending") is True, rec.source_snapshot
    assert any(o.addr.id == last and o.addr.cls is Class.rules for o in rec.ops)
    # No parseable v1 rule shape names a rule, so the only foreign rule that can name our final (rule) create is
    # one the writer cannot parse, and the writer refuses every write while it is on the bridge (fail closed, not
    # this card). Once the operator removes it, the marked receipt is reaped like any other.
    foreign = r.rb.dump["rules"].pop(fid)
    assert r.be.reap_partial(DEV_BRIDGE) == [rec.receipt_id]
    assert r.ours_on_bridge() == []
    assert foreign["owner"] == "someoneelse"  # it was never written by us


# ------------------------------------------------------------------ timed dim windows
def _dim_room(r: R, start_hms: tuple[int, int, int]) -> tuple[str, dict]:  # noqa: F811
    """Install m=nothing + then=dim + window 22:00-06:00 + after 5 min on group 82, light the room, set the bridge
    clock to `start_hms` on 2026-11-01 (or 10-31 if after noon) and report no motion from then on."""
    from datetime import timedelta

    from hue_bridge_ui.web import programs as prog
    pid = r.rb.add_sensor({"name": "standin pir", "type": "ZLLPresence", "uniqueid": "standin-pir", "modelid": "x",
                           "swversion": "1", "manufacturername": "x", "state": {"presence": True}})
    f = prog.form_from({k: [v] for k, v in {"g": "82", "m": "nothing", "after": "5", "then": "dim",
                                            "ws": "22:00", "we": "06:00"}.items()}, [])
    a = prog.motion_automation(DEV_BRIDGE, pid, "S", pid, None, f)
    assert a is not None, f.errors
    r.be.install(_plan(r, a))
    r.rb._evaluate(r.rb._apply("/groups/82/action", {"on": True, "bri": 254}))
    h, m, s = start_hms
    day = r.rb.t0.replace(hour=0, minute=0, second=0) + timedelta(days=1 if h < 12 else 0)
    r.rb.now = (day.replace(hour=h, minute=m, second=s) - r.rb.t0).total_seconds()
    r.rb.dump["config"]["localtime"] = r.rb.localtime()
    r.rb.ext_set(pid, {"presence": False})
    return pid, r.rb.dump["groups"]["82"]


def _room_on(r: R) -> bool:  # noqa: F811
    return any((r.rb.dump["lights"][str(lid)].get("state") or {}).get("on") for lid in r.rb.dump["groups"]["82"]["lights"])


def test_a_dim_started_inside_the_window_gets_its_off_after_the_window(r: R) -> None:  # noqa: F811
    _dim_room(r, (5, 54, 45))  # dim at 05:59:45 (inside), off at 06:00:15 (outside)
    r.rb.advance(5 * 60 + 5)
    assert r.rb.localtime().endswith("05:59:50") and _room_on(r), "the dim should have run, the room still on"
    r.rb.advance(30)
    assert not _room_on(r), "a dim that started inside the window must be followed by its off"


def test_a_dim_the_window_held_back_never_produces_an_off(r: R) -> None:  # noqa: F811
    _dim_room(r, (21, 54, 50))  # dim at 21:59:50 (outside: suppressed), off at 22:00:20 (inside)
    r.rb.advance(5 * 60 + 40)
    assert r.rb.localtime().endswith("22:00:30")
    assert _room_on(r), "no warning was given, so no off may follow"
    bris = {(r.rb.dump["lights"][str(lid)].get("state") or {}).get("bri") for lid in r.rb.dump["groups"]["82"]["lights"]}
    assert bris == {254}, bris


def test_motion_returning_cancels_the_pending_off(r: R) -> None:  # noqa: F811
    pid, _ = _dim_room(r, (23, 0, 0))
    r.rb.advance(5 * 60 + 10)  # dimmed
    r.rb.ext_set(pid, {"presence": True})
    r.rb.advance(1)
    r.rb.ext_set(pid, {"presence": False})  # a fresh no-motion period: only its own dim/off may act
    r.rb.advance(25)
    assert _room_on(r), "the first dim's off must not fire once motion came back"


# ------------------------------------------------------------------ changes after validation
def _after_validate(r: R, monkeypatch, change) -> None:  # noqa: ANN001, F811
    """Run `change()` on the bridge once, right after the writer validated the reap plan and before any DELETE:
    the window between the snapshot `_validate` judged and the write."""
    orig = r.w._validate
    fired: list[bool] = []

    def wrapped(plan, view, **k):  # noqa: ANN001, ANN003
        orig(plan, view, **k)
        if not fired:
            fired.append(True)
            change()
    monkeypatch.setattr(r.w, "_validate", wrapped)


def test_a_waived_referrer_edited_after_validation_is_rechecked_at_delete_time(r: R, monkeypatch) -> None:  # noqa: F811
    nxt, rid = _setup_poisoned_crash(r)
    r.reopen()
    original = dict(r.rb.dump["rules"][rid])

    def edit() -> None:  # same id, same owner, its actions rewritten: another identity
        r.rb.dump["rules"][rid] = {**original, "actions": [{"address": "/groups/1/action", "method": "PUT",
                                                            "body": {"on": True}}]}
    _after_validate(r, monkeypatch, edit)
    assert r.be.reap_partial(DEV_BRIDGE) == []
    assert nxt in r.rb.dump["sensors"], "a referrer whose identity changed after validation must not be waived"
    assert any(k == "install_cleanup_failed" and "reverse_ref" in d for k, _, d in r.alerts), r.alerts


def test_a_foreign_referrer_added_after_validation_blocks_the_delete(r: R, monkeypatch) -> None:  # noqa: F811
    nxt, rid = _setup_poisoned_crash(r)
    r.reopen()
    new = str(max(int(i) for i in r.rb.dump["rules"] if str(i).isdigit()) + 1)

    def add() -> None:
        r.rb.dump["rules"][new] = _dead_foreign(nxt, name="A rule made just now")
    _after_validate(r, monkeypatch, add)
    assert r.be.reap_partial(DEV_BRIDGE) == []
    assert nxt in r.rb.dump["sensors"], "a referrer that appeared after validation must block the delete"
    assert any(k == "install_cleanup_failed" and "reverse_ref" in d for k, _, d in r.alerts), r.alerts
