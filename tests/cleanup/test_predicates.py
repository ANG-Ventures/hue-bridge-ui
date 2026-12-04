"""Foreign-delete unit: the three foreign-delete predicates over the 4-bridge baseline, the conditions
mutation, fingerprint stability, the cascade set and the item re-check."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from typing import Any

import pytest

from hue_bridge_ui.core import cleanup
from hue_bridge_ui.core.address import Address, Class, Resource
from hue_bridge_ui.core.cleanup import Predicate, RecheckFailed
from hue_bridge_ui.core.ownership import Ownership
from tests._fixtures import load_v1

# the baseline: zombies 26/19/0/6 and orphans 0/9/6/0 on Backyard/Front/Back/Middle
BASELINE = {"192.0.2.193": (26, 0), "192.0.2.122": (19, 9), "192.0.2.93": (0, 6), "192.0.2.201": (6, 0)}
_CLASSES = ("lights", "groups", "scenes", "rules", "schedules", "sensors", "resourcelinks")
Snap = dict[tuple[Class, str], Resource]


def snap(dump: Mapping[str, Any]) -> Snap:
    return {(Class(c), str(i)): Resource(Class(c), str(i), b) for c in _CLASSES for i, b in (dump.get(c) or {}).items()}


foreign: Callable[[Resource], Ownership] = lambda _: Ownership.foreign  # the baseline holds nothing of ours


def counts(rows: list[cleanup.Row]) -> tuple[int, int]:
    return (sum(r.predicate is Predicate.zombie_rule for r in rows),
            sum(r.predicate is Predicate.orphan_virtual for r in rows))


@pytest.mark.parametrize("ip", sorted(BASELINE))
def test_baseline_finds_exactly_the_prd_counts(ip: str) -> None:
    rows = cleanup.dry_run("B", snap(load_v1(ip)), foreign)
    assert counts(rows) == BASELINE[ip]
    assert {r.predicate for r in rows} <= {Predicate.zombie_rule, Predicate.orphan_virtual}
    # defaults: zombies ticked, orphans not
    assert all(r.default is (r.predicate is Predicate.zombie_rule) for r in rows)


def _orphan_skipping_conditions(res: Resource, own: Ownership, idx: cleanup.RefIndex) -> bool:
    """Mutant: an orphan scan that ignores rule CONDITIONS."""
    if res.cls is not Class.sensors or res.body.get("type") not in cleanup.CLIP_GENERIC or own is not Ownership.foreign:
        return False
    return all(where.startswith("conditions") for _, where in idx.get(res.address, ()))


def test_orphan_scan_without_conditions_mutation_is_red(monkeypatch: pytest.MonkeyPatch) -> None:
    """The exact-count test must go red against an orphan scan that skips conditions."""
    monkeypatch.setattr(cleanup, "orphan_virtual", _orphan_skipping_conditions)
    got = {ip: counts(cleanup.dry_run("B", snap(load_v1(ip)), foreign))[1] for ip in BASELINE}
    want = {ip: BASELINE[ip][1] for ip in BASELINE}
    assert got != want and all(got[ip] >= want[ip] for ip in BASELINE)
    assert sum(got.values()) > sum(want.values())


# ---------------------------------------------------------------- synthetic bridge (the decoy/trap set)

def _sensor(t: str = "CLIPGenericStatus", **kw: Any) -> dict[str, Any]:
    return {"type": t, "name": "s", "state": {"status": 0, "lastupdated": "x"}, "recycle": False, **kw}


def _rule(conds: list[str], acts: tuple[str, ...] = (), status: str = "resourcedeleted",
          recycle: bool = False) -> dict[str, Any]:
    return {"name": "r", "owner": "key:canary", "status": status, "recycle": recycle, "timestriggered": 0,
            "conditions": [{"address": a, "operator": "dx"} for a in conds],
            "actions": [{"address": a, "method": "PUT", "body": {"status": 1}} for a in acts]}


def bridge() -> Snap:
    b: dict[str, dict[str, Any]] = {
        "sensors": {"1": _sensor(), "2": _sensor(), "3": _sensor(), "4": _sensor(), "5": _sensor(),
                    "6": _sensor("CLIPSwitch")},
        "rules": {"10": _rule(["/sensors/99/state/lastupdated"]),                 # decoy zombie
                  "11": _rule(["/sensors/98/state/lastupdated"]),                 # trap: linked by a bundle
                  "12": _rule(["/sensors/97/state/lastupdated"], recycle=True),   # trap: recycle:true
                  "13": _rule(["/sensors/3/state/lastupdated"], status="enabled"),  # 3: condition-only
                  "14": _rule(["/sensors/96/state/lastupdated"], ("/sensors/4/state",), status="disabled")},
        "schedules": {"20": {"name": "sc", "localtime": "W127/T01:00:00",
                             "command": {"address": "/api/key:canary/sensors/5/state", "method": "PUT",
                                         "body": {"status": 1}}}},
        "scenes": {"sa": {"name": "x", "recycle": True, "lights": []}, "sb": {"name": "y", "recycle": True, "lights": []}},
        "resourcelinks": {"30": {"name": "b1", "classid": 10011, "recycle": False,
                                 "links": ["/rules/11", "/scenes/sa", "/scenes/sb"]},
                          "31": {"name": "b2", "classid": 10011, "recycle": False, "links": ["/scenes/sb"]}},
    }
    return snap(b)


def test_traps_are_never_listed() -> None:
    """Traps: rule 11 (linked by a bundle), rule 12 (recycle:true), rule 14 (disabled, never a predicate),
    sensor 3 (condition-only), 4 (action-only), 5 (schedule-only), 6 (CLIPSwitch, not Generic)."""
    rows = cleanup.dry_run("B", bridge(), foreign)
    assert sorted((r.cls.value, r.id) for r in rows) == [("rules", "10"), ("sensors", "1"), ("sensors", "2")]


def test_ours_and_claims_are_never_listed() -> None:
    for own in (Ownership.ours, Ownership.recovered_claim, Ownership.shared_unowned):
        assert cleanup.dry_run("B", bridge(), lambda r, o=own: o) == []


def test_fingerprint_ignores_volatile_and_sees_the_rest() -> None:
    r = bridge()[(Class.rules, "10")]
    fp = cleanup.fingerprint(r)
    assert len(fp) == 64 and fp == cleanup.fingerprint(Resource(r.cls, r.id, json.loads(json.dumps(dict(r.body)))))
    assert cleanup.fingerprint(Resource(r.cls, r.id, {**r.body, "timestriggered": 9, "lasttriggered": "y"})) == fp
    assert cleanup.fingerprint(Resource(r.cls, r.id, {**r.body, "name": "r2"})) != fp
    s = bridge()[(Class.sensors, "1")]
    moved = Resource(s.cls, s.id, {**s.body, "state": {"status": 0, "lastupdated": "z"}})
    assert cleanup.fingerprint(moved) == cleanup.fingerprint(s)
    assert cleanup.fingerprint(Resource(s.cls, s.id, {**s.body, "state": {"status": 1, "lastupdated": "x"}})) != \
        cleanup.fingerprint(s)


def test_cascade_set_counts_every_other_link() -> None:
    b = bridge()
    assert cleanup.cascade_set(Address(Class.resourcelinks, "30"), b) == frozenset({Address(Class.scenes, "sa")})
    assert cleanup.cascade_set(Address(Class.resourcelinks, "31"), b) == frozenset()
    del b[(Class.resourcelinks, "30")]
    assert cleanup.cascade_set(Address(Class.resourcelinks, "31"), b) == frozenset({Address(Class.scenes, "sb")})
    assert cleanup.cascade_set(Address(Class.rules, "10"), b) == frozenset()


def _adopting(kept: frozenset[Address]) -> Callable[[Resource], Ownership]:
    return lambda r: Ownership.adopted if r.address in kept else Ownership.foreign


def test_retired_adopted_lists_a_kept_bundle_with_its_cascade() -> None:
    b = bridge()
    kept = frozenset({Address(Class.resourcelinks, "31")})
    row = next(r for r in cleanup.dry_run("B", b, _adopting(kept), kept) if r.cls is Class.resourcelinks)
    assert row.predicate is Predicate.retired_adopted and row.cascade == () and row.default
    assert cleanup.tickable(row, [row])
    del b[(Class.resourcelinks, "30")]
    row = next(r for r in cleanup.dry_run("B", b, _adopting(kept), kept) if r.cls is Class.resourcelinks)
    assert row.cascade == ("/scenes/sb",) and not cleanup.tickable(row, [row])
    # an adopted resource NOT in a kept record is never listed
    assert not [r for r in cleanup.dry_run("B", b, _adopting(kept)) if r.cls is Class.resourcelinks]


def _row(b: Snap, cls: Class, rid: str) -> cleanup.Row:
    return next(r for r in cleanup.dry_run("B", b, foreign) if (r.cls, r.id) == (cls, rid))


def test_recheck_issues_a_genuine_proof() -> None:
    b = bridge()
    row = _row(b, Class.rules, "10")
    proof = cleanup.recheck(row, "batch1", [row], b, foreign)
    assert cleanup.genuine(proof) and proof.address == Address(Class.rules, "10") and proof.batch_id == "batch1"
    assert proof.predicate is Predicate.zombie_rule and proof.fingerprint == row.fingerprint


def _edit(b: Snap, key: tuple[Class, str], **kw: Any) -> None:
    b[key] = Resource(key[0], key[1], {**b[key].body, **kw})


@pytest.mark.parametrize("mutate,why", [
    (lambda b: b.pop((Class.rules, "10")), "gone"),
    (lambda b: _edit(b, (Class.rules, "10"), name="edited"), "fingerprint"),
    (lambda b: b.__setitem__((Class.sensors, "99"), Resource(Class.sensors, "99", {"type": "CLIPGenericStatus"})),
     "predicate"),
    (lambda b: b.__setitem__((Class.resourcelinks, "32"), Resource(Class.resourcelinks, "32",
                                                                   {"links": ["/rules/10"]})), "predicate"),
])
def test_recheck_refuses_any_change(mutate: Callable[[Snap], Any], why: str) -> None:
    b = bridge()
    row = _row(b, Class.rules, "10")
    mutate(b)
    with pytest.raises(RecheckFailed) as e:
        cleanup.recheck(row, "batch1", [row], b, foreign)
    assert e.value.reason == why


def test_recheck_refuses_an_orphan_that_gained_a_reference() -> None:
    b = bridge()
    row = _row(b, Class.sensors, "1")
    b[(Class.rules, "40")] = Resource(Class.rules, "40", _rule(["/sensors/1/state/status"], status="enabled"))
    with pytest.raises(RecheckFailed) as e:
        cleanup.recheck(row, "batch1", [row], b, foreign)
    assert e.value.reason == "predicate"


def test_recheck_refuses_ownership_change_and_cascade_growth() -> None:
    b = bridge()
    row = _row(b, Class.rules, "10")
    with pytest.raises(RecheckFailed) as e:
        cleanup.recheck(row, "batch1", [row], b, lambda r: Ownership.recovered_claim)
    assert e.value.reason == "predicate"
    kept = frozenset({Address(Class.resourcelinks, "31")})
    bundle = next(r for r in cleanup.dry_run("B", b, _adopting(kept), kept) if r.cls is Class.resourcelinks)
    del b[(Class.resourcelinks, "30")]  # sb now held by 31 alone: its cascade grew after the dry run
    with pytest.raises(RecheckFailed) as e:
        cleanup.recheck(bundle, "batch1", [bundle], b, _adopting(kept), kept)
    assert e.value.reason == "cascade"


def test_digest_binds_the_ticked_rows() -> None:
    rows = cleanup.dry_run("B", bridge(), foreign)
    d = cleanup.digest(rows)
    assert len(d) == 64 and d == cleanup.digest(list(reversed(rows)))
    assert cleanup.digest(rows[:1]) != d
    assert cleanup.confirmation("Middle Bridge", d) == f"Middle Bridge {d[:8]}"


def test_group_0_is_present_though_the_dump_omits_it() -> None:
    """A `resourcedeleted` rule whose only 'missing' target is the implicit /groups/0 is no
    zombie (the full dump never lists group 0); one that also names a really absent sensor still is."""
    b = bridge()
    b[(Class.rules, "50")] = Resource(Class.rules, "50", _rule(["/sensors/1/state/lastupdated"], ("/groups/0/action",)))
    b[(Class.rules, "51")] = Resource(Class.rules, "51", _rule(["/sensors/97/state/lastupdated"], ("/groups/0/action",)))
    ids = {r.id for r in cleanup.dry_run("B", b, foreign) if r.cls is Class.rules}
    assert "50" not in ids and "51" in ids


def test_recheck_revalidates_the_cascade_victims() -> None:
    """Batch [L, S], L an adopted bundle linking adopted `recycle:true` sensor S. A
    foreign rule that starts naming S after the batch check must refuse L's proof: deleting L garbage-collects S."""
    b = bridge()
    b[(Class.sensors, "7")] = Resource(Class.sensors, "7", _sensor(recycle=True))
    b[(Class.resourcelinks, "32")] = Resource(Class.resourcelinks, "32", {"name": "b3", "classid": 10011,
                                                                          "recycle": False, "links": ["/sensors/7"]})
    kept = frozenset({Address(Class.resourcelinks, "32"), Address(Class.sensors, "7")})
    own = _adopting(kept)
    rows = [r for r in cleanup.dry_run("B", b, own, kept) if r.predicate is Predicate.retired_adopted]
    assert {(r.cls, r.id) for r in rows} == {(Class.resourcelinks, "32"), (Class.sensors, "7")}
    link = next(r for r in rows if r.cls is Class.resourcelinks)
    assert link.cascade == ("/sensors/7",) and cleanup.tickable(link, rows)
    assert cleanup.genuine(cleanup.recheck(link, "batch1", rows, b, own, kept))
    b[(Class.rules, "60")] = Resource(Class.rules, "60", _rule(["/sensors/7/state/status"], status="enabled"))
    with pytest.raises(RecheckFailed) as e:
        cleanup.recheck(link, "batch1", rows, b, own, kept)
    assert e.value.reason == "cascade" and e.value.detail.startswith("/sensors/7: referenced")
    del b[(Class.rules, "60")]
    _edit(b, (Class.sensors, "7"), name="edited")  # the victim changed since the dry run
    with pytest.raises(RecheckFailed) as e:
        cleanup.recheck(link, "batch1", rows, b, own, kept)
    assert e.value.detail == "/sensors/7: fingerprint"


# ---------------------------------------------------------------- order()

def _r(cls: Class, rid: str, pred: Predicate = Predicate.zombie_rule) -> cleanup.Row:
    return cleanup.Row("B", cls, rid, pred, "f" * 64, True)


def _sched(target: str) -> dict[str, Any]:
    return {"name": "sc", "localtime": "W127/T01:00:00",
            "command": {"address": f"/api/key:x{target}", "method": "PUT", "body": {"status": "disabled"}}}


def test_order_deletes_a_referrer_before_its_referent() -> None:
    """Schedule 10 commands schedule 9: 10 deletes first, although the id tie-break (class order, then id) puts 9
    first. (`refs()` admits no schedule command on /rules/N, so the reviewer's schedule->rule case cannot occur on a
    bridge; this is the shape where tie-break order and dependency order disagree.)"""
    b = snap({"schedules": {"9": _sched("/groups/1/action"), "10": _sched("/schedules/9")}})
    rows = [_r(Class.schedules, "9"), _r(Class.schedules, "10")]
    assert [r.id for r in cleanup.order(rows, b)] == ["10", "9"]
    assert [r.id for r in cleanup.order(rows[::-1], b)] == ["10", "9"]
    b[(Class.schedules, "10")] = Resource(Class.schedules, "10", _sched("/groups/1/action"))
    assert [r.id for r in cleanup.order(rows[::-1], b)] == ["9", "10"]  # no reference: the tie-break decides
    # a referrer OUTSIDE the batch does not constrain the order
    b[(Class.schedules, "11")] = Resource(Class.schedules, "11", _sched("/schedules/9"))
    assert [r.id for r in cleanup.order(rows, b)] == ["9", "10"]


def test_order_refuses_a_reference_cycle() -> None:
    b = snap({"schedules": {"9": _sched("/schedules/10"), "10": _sched("/schedules/9"),
                            "12": _sched("/groups/1/action")}})
    with pytest.raises(cleanup.OrderCycle) as e:
        cleanup.order([_r(Class.schedules, "12"), _r(Class.schedules, "9"), _r(Class.schedules, "10")], b)
    assert {r.id for r in e.value.rows} == {"9", "10"}


# ---------------------------------------------------------------- the report remains read-only after part B
# (the report script, scripts/foreign_delete.py, never ships: tests/private/test_foreign_delete_report.py)

def test_only_writer_rechecks() -> None:
    """Only core issues proofs, only the writer rechecks (hue_bridge_ui/ and every script this tree holds)."""
    import ast
    from pathlib import Path
    root = Path(__file__).resolve().parents[2]
    callers: dict[str, set[str]] = {}
    for p in [*sorted((root / "hue_bridge_ui").rglob("*.py")), *sorted((root / "scripts").glob("*.py"))]:
        rel = str(p.relative_to(root))
        for n in ast.walk(ast.parse(p.read_text(encoding="utf-8"))):
            # `from hue_bridge_ui.core.cleanup import recheck/_issue`, `cleanup.recheck(...)`, and any `_issue(...)`;
            # a local callback that happens to be named `recheck` (the device-config resend) is not the cleanup one
            if isinstance(n, ast.ImportFrom) and n.module == "hue_bridge_ui.core.cleanup":
                for al in n.names:
                    if al.name in ("_issue", "recheck"):
                        callers.setdefault(al.name, set()).add(rel)
            if isinstance(n, ast.Call):
                f = n.func
                if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) and f.value.id == "cleanup" \
                        and f.attr in ("_issue", "recheck"):
                    callers.setdefault(f.attr, set()).add(rel)
                if isinstance(f, ast.Name) and f.id == "_issue":
                    callers.setdefault("_issue", set()).add(rel)
    assert callers == {"_issue": {"hue_bridge_ui/core/cleanup.py"}, "recheck": {"hue_bridge_ui/writer/writer.py"}}, callers


def test_mutants_gate_counts_only_rc1_as_killed() -> None:
    """A mutant is killed only by pytest rc 1; an interrupted/errored/empty run is a
    harness failure that fails the gate, never a kill."""
    import importlib.util
    from pathlib import Path
    p = Path(__file__).resolve().parent / "mutants.py"
    spec = importlib.util.spec_from_file_location("p4c_mutants", p)
    assert spec is not None and spec.loader is not None
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)  # import only: main() runs under __main__
    assert m.verdict(1) == "RED"
    assert m.verdict(0) == "GREEN (survived)" and m.verdict(-1) == "ANCHOR-MISS"
    for rc in (2, 3, 4, 5, -9, 124):
        assert m.verdict(rc).startswith("HARNESS-FAIL"), rc


# ---------------------------------------------------------------- cascade victims and their live referrers

def _cascade_bridge() -> tuple[Snap, list[cleanup.Row], Callable[[Resource], Ownership], frozenset[Address]]:
    """Adopted bundle L (/resourcelinks/32) links adopted `recycle:true` sensor V (/sensors/7); adopted rule R
    (/rules/60) reads V. All three are kept, so all three are batch rows and V is L's cascade victim."""
    b = bridge()
    b[(Class.sensors, "7")] = Resource(Class.sensors, "7", _sensor(recycle=True))
    b[(Class.resourcelinks, "32")] = Resource(Class.resourcelinks, "32", {"name": "b3", "classid": 10011,
                                                                          "recycle": False, "links": ["/sensors/7"]})
    b[(Class.rules, "60")] = Resource(Class.rules, "60", _rule(["/sensors/7/state/status"], status="enabled"))
    kept = frozenset({Address(Class.resourcelinks, "32"), Address(Class.sensors, "7"), Address(Class.rules, "60")})
    own = _adopting(kept)
    rows = [r for r in cleanup.dry_run("B", b, own, kept) if r.predicate is Predicate.retired_adopted]
    assert {(r.cls, r.id) for r in rows} == {(Class.resourcelinks, "32"), (Class.sensors, "7"), (Class.rules, "60")}
    return b, rows, own, kept


def test_order_deletes_a_cascade_victims_referrer_before_the_link() -> None:
    """Deleting L garbage-collects V, so R (which reads V) must be deleted before L, not merely before V."""
    b, rows, _, _ = _cascade_bridge()
    got = [(r.cls, r.id) for r in cleanup.order(rows, b)]
    assert got.index((Class.rules, "60")) < got.index((Class.resourcelinks, "32")), got


def test_item_recheck_refuses_a_link_whose_victim_a_live_batch_row_still_reads() -> None:
    """Batch level: R is a batch row, so L's proof issues. Item level (`item=True`, the rows not yet deleted): R is
    still live and reads V, so deleting L now would leave R pointing at a GC'd sensor; refused. Once R is gone,
    L's proof issues again."""
    b, rows, own, kept = _cascade_bridge()
    link = next(r for r in rows if r.cls is Class.resourcelinks)
    assert cleanup.genuine(cleanup.recheck(link, "batch1", rows, b, own, kept))
    with pytest.raises(RecheckFailed) as e:
        cleanup.recheck(link, "batch1", rows, b, own, kept, item=True)
    assert e.value.reason == "cascade" and e.value.detail == "/sensors/7: referenced (/rules/60)"
    del b[(Class.rules, "60")]
    left = [r for r in rows if r.cls is not Class.rules]
    assert cleanup.genuine(cleanup.recheck(link, "batch1", left, b, own, kept, item=True))


def test_victims_that_reference_each_other_are_no_cycle() -> None:
    """Bundle L links two `recycle:true` victims, rule R reading sensor V. Deleting L
    garbage-collects both together, so R naming V puts no edge on L: order() must not raise, and L's item-level
    proof issues while R and V are both still live."""
    b = bridge()
    b[(Class.sensors, "7")] = Resource(Class.sensors, "7", _sensor(recycle=True))
    b[(Class.rules, "60")] = Resource(Class.rules, "60", _rule(["/sensors/7/state/status"], status="enabled",
                                                              recycle=True))
    b[(Class.resourcelinks, "32")] = Resource(Class.resourcelinks, "32", {"name": "b3", "classid": 10011,
                                                                          "recycle": False,
                                                                          "links": ["/rules/60", "/sensors/7"]})
    kept = frozenset({Address(Class.resourcelinks, "32"), Address(Class.sensors, "7"), Address(Class.rules, "60")})
    own = _adopting(kept)
    rows = [r for r in cleanup.dry_run("B", b, own, kept) if r.predicate is Predicate.retired_adopted]
    link = next(r for r in rows if r.cls is Class.resourcelinks)
    assert set(link.cascade) == {"/rules/60", "/sensors/7"}
    got = [(r.cls, r.id) for r in cleanup.order(rows, b)]
    assert got[0] == (Class.resourcelinks, "32"), got
    assert cleanup.genuine(cleanup.recheck(link, "batch1", rows, b, own, kept, item=True))


def test_link_recheck_revalidates_a_victims_live_batch_referrer() -> None:
    """At batch level a victim's referrer may be a batch row, but only as the row that was
    approved. Rule R (reads victim V) edited since the dry run: L's proof must not issue."""
    b, rows, own, kept = _cascade_bridge()
    link = next(r for r in rows if r.cls is Class.resourcelinks)
    assert cleanup.genuine(cleanup.recheck(link, "batch1", rows, b, own, kept))
    _edit(b, (Class.rules, "60"), name="edited")
    with pytest.raises(RecheckFailed) as e:
        cleanup.recheck(link, "batch1", rows, b, own, kept)
    assert e.value.reason == "cascade" and e.value.detail == "/sensors/7: referrer /rules/60: fingerprint"


def test_item_recheck_refuses_a_batch_row_that_started_naming_the_row() -> None:
    """Adopted, kept schedules 9 and 10; 10 commands /groups/1 at the dry run. After the batch
    check, 10 is edited to command /schedules/9. At item level (the rows not yet deleted) 9 must be refused: deleting
    it would leave 10 pointing at a deleted schedule, and 10's own fingerprint check then refuses 10. At batch level a
    batch referrer is still allowed (every row is re-checked there, 10 included)."""
    b = snap({"schedules": {"9": _sched("/groups/1/action"), "10": _sched("/groups/1/action")}})
    kept = frozenset({Address(Class.schedules, "9"), Address(Class.schedules, "10")})
    own = _adopting(kept)
    rows = [r for r in cleanup.dry_run("B", b, own, kept) if r.predicate is Predicate.retired_adopted]
    nine = next(r for r in rows if r.id == "9")
    assert cleanup.genuine(cleanup.recheck(nine, "batch1", rows, b, own, kept, item=True))
    b[(Class.schedules, "10")] = Resource(Class.schedules, "10", _sched("/schedules/9"))
    assert cleanup.genuine(cleanup.recheck(nine, "batch1", rows, b, own, kept))  # batch level
    with pytest.raises(RecheckFailed) as e:
        cleanup.recheck(nine, "batch1", rows, b, own, kept, item=True)
    assert e.value.reason == "referenced" and e.value.detail == "/schedules/10"
