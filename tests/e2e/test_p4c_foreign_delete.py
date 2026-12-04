"""foreign delete e2e: the foreign-delete door on Middle, decoys only, through the recording proxy.

The canary key (`hue_bridge_ui#canary`, foreign to Hue Bridge UI) creates every resource this file touches:
  deletable DECOYS: 3 zombie rules (each reads a canary sensor the planter then deletes) + 2 orphan sensors;
  TRAPS that must never be listed: a zombie linked by a canary resourcelink, a zombie with `recycle:true`, a
  Generic sensor named only in a canary rule CONDITION, one only in a canary rule ACTION, one only in a canary
  SCHEDULE command, a `CLIPSwitch` with no references, a disabled-but-healthy canary rule; and a canary bundle
  whose cascade set holds a `recycle:true` canary scene.
Dry run -> every decoy listed, no trap listed, Middle's 6 real zombies listed and NEVER ticked. Execute the 5
decoys -> 5 deleted, receipt `complete` with pre-images. Then the arms:
  (a) a decoy mutated between dry run and execute -> `aborted`, 0 deletes;
  (b) transport dropped after item 2 of 4 (proxy fault injection) -> `partial(2/4)`, the next dry run lists
      the remaining 2;
  (c) the cascade bundle row is not tickable unless its scene row is ticked, and a bundle whose cascade set grew
      after the dry run aborts at write time.
Proxy gate: every `source=Hue Bridge UI` DELETE line targets a canary-ledger resource AND a journaled batch row.

The door lists foreign resources only; a canary bundle is foreign, so arm (c) exercises the cascade through
`core.cleanup` + the writer with the bundle as an `adopted`/`retired_adopted` row (the only predicate a
resourcelink can hold), using a test-local ownership seam: nothing outside the canary ledger is ever a row.

    pytest tests/e2e/test_p4c_foreign_delete.py                              # offline tier (writable fake)
    pytest tests/e2e/test_p4c_foreign_delete.py --bridge EC5EEDFFFEAF55DC --mode acceptance --proxy  # coordinator
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from hue_bridge_ui.cleanup import DELETE_FENCE, WRITE_FENCE, Door, Fences, StoredList, row_key
from hue_bridge_ui.core.address import Address, Class, Resource
from hue_bridge_ui.core.cleanup import Predicate, Row, digest, tickable
from hue_bridge_ui.core.ownership import Ownership, classify
from hue_bridge_ui.writer.errors import Code, WriteRefused
from tests.e2e.conftest import LiveRig
from tests.harness.canary import CanaryPlanter

NAME = "Middle Bridge"
_CLASSES = (Class.lights, Class.groups, Class.scenes, Class.rules, Class.schedules, Class.sensors,
            Class.resourcelinks)
# kept in the shared `tests.e2e.rig` module: pytest imports this file under its own name, so the session hook in
# conftest.py would otherwise grade a second, empty copy (record green, session exit 1)
from tests.e2e.rig import RESULTS as _SHARED  # noqa: E402

RESULT: dict[str, Any] = _SHARED.setdefault("p4c", {})
CASES = frozenset({"decoys", "abort", "partial", "cascade"})


def _env(bid: str) -> dict[str, str]:
    return {DELETE_FENCE: bid, WRITE_FENCE: bid}


@pytest.fixture(scope="module")
def planter(p2: LiveRig) -> Iterator[CanaryPlanter]:
    led = p2.tmp / "p4c-canary.jsonl"
    # Middle returns an app id to web GETs but the raw owner key to its own GET.
    # Learn that equivalence before any dry-run fingerprint, in both independent readers.
    raw = p2.canary_key.read_text().strip()
    p2.w.reader.learn_aliases([raw])
    if p2.proxy is not None:
        p2.proxy.reader.learn_aliases([raw])
    with CanaryPlanter(p2.ip, p2.bridge_id, p2.canary_key, ca=p2.ca, port=p2.port, ledger=led) as cp:
        yield cp


@pytest.fixture(scope="module")
def door(p2: LiveRig) -> Door:
    return Door({p2.bridge_id: p2.w}, lambda b: NAME, p2.tmp / "p4c-lists", fences=Fences(lambda: _env(p2.bridge_id)))


@pytest.fixture(scope="module", autouse=True)
def evidence(p2: LiveRig) -> Iterator[dict[str, Any]]:
    if p2.tier != "live":
        pytest.skip("live only: the fake bridge does not model `resourcedeleted` or resourcelink GC")
    if p2.proxy is not None:  # a foreign DELETE passes the proxy only against the writer's journaled row
        p2.proxy.journal = p2.tmp / "journal" / "j.jsonl"
    from tests.harness.p4c_recovery import normalise
    from tests.harness.snapshot import snapshot
    from tests.harness.coordinator import require_owner, save
    directory = require_owner(p2.ip, p2.bridge_id)
    if directory is not None:
        save(directory / "bridge-before.json", normalise(snapshot(p2.w.reader)))
    before = _ids(p2)
    RESULT.update({"pid": os.getpid(), "tier": p2.tier, "passed": []})
    try:
        yield RESULT
    finally:
        RESULT["byte_equal_ids"] = _ids(p2) == before  # every canary resource gone, nothing else changed
        _proxy_gate(p2)
        out = os.environ.get("HUE_BRIDGE_UI_RIG_COMPLETION_RECORD")
        if out:
            from tests.harness.coordinator import save
            save(Path(out), {"run": os.environ.get("HUE_BRIDGE_UI_COORDINATOR_RUN"), "tier": p2.tier,
                             "selection": "p4c_foreign_delete", **finish_record()})


def _ids(p2: LiveRig) -> dict[str, list[str]]:
    full = p2.w.reader.full()
    return {c.value: sorted((full.get(c.value) or {}).keys()) for c in _CLASSES}


def _view(p2: LiveRig) -> dict[tuple[Class, str], Resource]:
    full = p2.w.reader.full()
    return {(c, str(i)): Resource(c, str(i), b) for c in _CLASSES for i, b in (full.get(c.value) or {}).items()}


def _proxy_gate(p2: LiveRig) -> None:
    if p2.proxy is None:
        RESULT["proxy_gate"] = "offline (no proxy)"
        return
    bad = non_canary_deletes(p2.proxy.lines, p2.tmp / "p4c-canary.jsonl", p2.proxy.journal)
    deletes = [ln for ln in p2.proxy.lines if ln.method == "DELETE" and ln.source == "Hue Bridge UI"]
    RESULT["non_canary_delete"] = len(bad)
    RESULT["hue_bridge_ui_deletes"] = len(deletes)
    RESULT["unexplained"] = [ln.as_json() for ln in p2.proxy.unexplained()]


def _jsonl(path: Path | None) -> list[dict[str, Any]]:
    out = []
    for line in path.read_text(encoding="utf-8").splitlines() if path is not None and path.exists() else []:
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict):
            out.append(rec)
    return out


def canary_identities(ledger: Path) -> dict[str, list[tuple[str, str]]]:
    """Canonical path -> every (field, value) identity the planter stamped on a resource it created there, from its
    fsynced ledger (not memory): the `intent` carries the stamp, the `created` line the id the bridge gave it."""
    intents = {r.get("n"): r for r in _jsonl(ledger) if r.get("op") == "intent"}
    out: dict[str, list[tuple[str, str]]] = {}
    for r in _jsonl(ledger):
        i = intents.get(r.get("n")) if r.get("op") == "created" else None
        if i is not None and i.get("field") and i.get("value"):
            out.setdefault(f"/{r['cls']}/{r['id']}", []).append((str(i["field"]), str(i["value"])))
    return out


def non_canary_deletes(lines: Any, ledger: Path, journal: Path | None) -> list[str]:
    """Every foreign DELETE the proxy forwarded (and every resource it garbage-collected) whose JOURNALED pre-image
    is not a planter resource by identity: an address alone is not identity (ids are reused)."""
    ids = canary_identities(ledger)
    pre: dict[str, list[dict[str, Any]]] = {}  # path -> journaled pre-images (DELETE rows + CASCADE victims)
    for rec in _jsonl(journal):
        b = rec.get("payload")
        if rec.get("kind") == "intent" and isinstance(b, dict) and b.get("method") in ("DELETE", "CASCADE"):
            pre.setdefault(str(b.get("path")), []).append(b)
    bad = []
    for ln in lines:
        if ln.method != "DELETE" or ln.reason != "foreign_delete_journaled_row":
            continue
        hits = pre.get(ln.addr, [])
        victims = [v for vs in pre.values() for v in vs if v.get("method") == "CASCADE" and v.get("cascade_of") == ln.addr]
        parents = [h for h in hits if h.get("method") == "DELETE"] or [{"path": ln.addr}]
        for b in [*parents, *victims]:
            img = b.get("pre_image")
            path = str(b.get("path"))
            if not isinstance(img, dict) or not any(img.get(f) == v for f, v in ids.get(path, [])):
                bad.append(path)
    return bad


def verify_canary_batch(planter: CanaryPlanter, rows: list[Row], view: Any, normalise: Any = lambda body: body) -> None:
    """One raw response proves identity AND, after reader normalization, the approved fingerprint.
    The separate writer snapshot must agree too; never combine identity from B with fingerprint from A.
    """
    from hue_bridge_ui.core.cleanup import fingerprint
    from tests.harness.canary import CanaryError
    for row in rows:
        targets = [(row.cls.value, row.id, row.fingerprint)]
        targets += [(c.strip("/").split("/")[0], c.strip("/").split("/")[1], None) for c in row.cascade]
        for cls, rid, fp in targets:
            live = view.get((Class(cls), rid))
            mine = planter.rows.get((cls, rid))
            # identity on the planter's OWN raw read (Hue Bridge UI's reader tokenises `owner`, so the view cannot prove it)
            status, raw = planter._get(f"/{cls}/{rid}") if mine is not None else (0, None)
            if live is None or mine is None or status != 200 or not planter.is_ours(raw, mine):
                raise CanaryError(f"refused batch: /{cls}/{rid} is not a planter resource by identity")
            verified = Resource(Class(cls), rid, normalise(raw))
            expected = fp if fp is not None else next((r.fingerprint for r in rows if r.cls.value == cls and r.id == rid), None)
            if expected is None or fingerprint(verified) != expected or fingerprint(live) != expected:
                raise CanaryError(f"refused batch: /{cls}/{rid} changed since the dry run")
            view[(Class(cls), rid)] = verified


def finish_record() -> dict[str, Any]:
    ok = (set(RESULT.get("passed", [])) == CASES and RESULT.get("non_canary_delete", 1) == 0
          and RESULT.get("unexplained", [1]) == [] and RESULT.get("byte_equal_ids") is True)
    return {"pid": RESULT.get("pid"), "passed": len(RESULT.get("passed", [])),
            "restored": bool(RESULT.get("byte_equal_ids")), "green": ok,
            "summary": summary()}


def summary() -> str:
    return (f"decoys {RESULT.get('decoys_deleted', '?')}/5 deleted; traps {RESULT.get('traps_listed', '?')} listed; "
            f"abort {RESULT.get('abort', '?')}, partial {RESULT.get('partial', '?')}, cascade {RESULT.get('cascade', '?')}; "
            f"{RESULT.get('non_canary_delete', '?')} non-canary DELETE")


# ------------------------------------------------------------------------------------------- planting

def _sensor_body(t: str = "CLIPGenericStatus", name: str = "p4c") -> dict[str, Any]:
    # modelid/swversion/manufacturername as the 4.0 probes sent them (a 3-char modelid is error 7)
    return {"name": name, "type": t, "modelid": "HueBridgeUIStandIn", "manufacturername": "hue-bridge-ui-test",
            "swversion": "1.0", "uniqueid": "p4c", "state": {"status": 0} if "Status" in t
            else {"flag": False} if "Flag" in t else {"buttonevent": 0}, "config": {"on": True, "reachable": True}}


PACE_S = 0.25  # the bridge answers HTTP 429 to a write burst; the 4.0 probes paced the same way


def _sensor(cp: CanaryPlanter, t: str = "CLIPGenericStatus", name: str = "p4c") -> str:
    time.sleep(PACE_S)
    return cp.create("sensors", _sensor_body(t, name))


def _rule(cp: CanaryPlanter, conds: list[dict[str, Any]], acts: list[dict[str, Any]], name: str = "p4c",
          status: str = "enabled", recycle: bool = False) -> str:
    body: dict[str, Any] = {"name": name, "conditions": conds, "actions": acts, "status": status}
    if recycle:
        body["recycle"] = True
    time.sleep(PACE_S)
    return cp.create("rules", body)


def _zombie(cp: CanaryPlanter, *, recycle: bool = False) -> tuple[str, str]:
    """A canary rule on a canary sensor, then the sensor deleted (by the planter, on leaving `temporary`): the
    bridge marks the rule resourcedeleted."""
    sink = _sensor(cp)
    with cp.temporary("sensors", _sensor_body()) as s:
        r = _rule(cp, [{"address": f"/sensors/{s}/state/status", "operator": "dx"}],
                  [{"address": f"/sensors/{sink}/state", "method": "PUT", "body": {"status": 1}}], recycle=recycle)
    time.sleep(1.0)  # 4.0 `resourcedeleted`: the rule flips <= 0.41 s after the sensor DELETE returns
    return r, sink


def plant(p2: LiveRig, cp: CanaryPlanter) -> dict[str, Any]:
    decoy_rules = []
    sinks = []
    for _ in range(3):
        r, sink = _zombie(cp)
        decoy_rules.append(r)
        sinks.append(sink)
    orphans = [_sensor(cp), _sensor(cp, "CLIPGenericFlag")]
    linked, lsink = _zombie(cp)
    recyc, rsink = _zombie(cp, recycle=True)
    cond_only = _sensor(cp)
    act_only = _sensor(cp)
    sched_only = _sensor(cp)
    switch = _sensor(cp, "CLIPSwitch")
    trigger = _sensor(cp)
    _rule(cp, [{"address": f"/sensors/{cond_only}/state/status", "operator": "eq", "value": "1"},
               {"address": f"/sensors/{trigger}/state/lastupdated", "operator": "dx"}],
          [{"address": f"/sensors/{trigger}/state", "method": "PUT", "body": {"status": 0}}])
    _rule(cp, [{"address": f"/sensors/{trigger}/state/lastupdated", "operator": "dx"}],
          [{"address": f"/sensors/{act_only}/state", "method": "PUT", "body": {"status": 1}}])
    disabled = _rule(cp, [{"address": f"/sensors/{trigger}/state/lastupdated", "operator": "dx"}],
                     [{"address": f"/sensors/{trigger}/state", "method": "PUT", "body": {"status": 2}}],
                     status="disabled")
    # disabled, so it never fires; a W-form takes no `autodelete` key (4.0), a 2099 F2 date is error 7
    time.sleep(PACE_S)
    cp.create("schedules", {"name": "p4c", "description": "p4c", "localtime": "W127/T03:00:00",
                            "status": "disabled",
                            "command": {"address": f"/api/{p2.canary_key.read_text().strip()}/sensors/{sched_only}/state",
                                        "method": "PUT", "body": {"status": 1}}})
    link = cp.create("resourcelinks", {"name": "p4c trap", "description": "p4c", "type": "Link", "classid": 10011,
                                       "links": [f"/rules/{linked}"]})
    scene = cp.create("scenes", {"name": "p4c", "type": "LightScene", "lights": ["8"],  # the test light; no state write
                                 "recycle": True})
    bundle = cp.create("resourcelinks", {"name": "p4c bundle", "description": "p4c", "type": "Link", "classid": 10011,
                                         "recycle": False, "links": [f"/scenes/{scene}"]})
    spec = {"decoys": [f"rules/{r}" for r in decoy_rules] + [f"sensors/{s}" for s in orphans],
            "traps": [f"rules/{linked}", f"rules/{recyc}", f"sensors/{cond_only}", f"sensors/{act_only}",
                      f"sensors/{sched_only}", f"sensors/{switch}", f"rules/{disabled}"],
            "sinks": sinks + [lsink, rsink], "bundle": bundle, "scene": scene, "link": link}
    return spec


@pytest.fixture(scope="module")
def spec(p2: LiveRig, planter: CanaryPlanter) -> dict[str, Any]:
    return plant(p2, planter)


def _go(d: Door, lst: StoredList, keys: list[str], planter: CanaryPlanter, view: Any) -> Any:
    from tests.harness.canary import CanaryError

    rows = d.select(lst, keys)
    writer = d._writers[lst.bridge_id]
    snapshot = writer._snapshot

    def verified_snapshot() -> Any:
        fresh = snapshot()
        present = [r for r in rows if (r.cls, r.id) in fresh]
        try:
            verify_canary_batch(planter, present, fresh, writer.reader.tokenise)
        except CanaryError as e:
            raise WriteRefused(Code.DIVERGED, "recheck_fingerprint", str(e)) from None
        return fresh

    writer._snapshot = verified_snapshot
    try:
        dg = digest(rows)
        return d.execute(lst.list_id, keys, dg, f"{NAME} {dg[:8]}", "ace")
    finally:
        writer._snapshot = snapshot


def _forget(cp: CanaryPlanter, keys: list[str]) -> None:
    """Resources the door deleted leave the planter's cleanup list (its delete would 404-refuse)."""
    for k in keys:
        c, i = k.split("/")
        if (c, i) in cp.created:
            cp.created.remove((c, i))
            cp._note({"op": "deleted", "cls": c, "id": i})


# ------------------------------------------------------------------------------------------- the tests

def test_decoys(p2: LiveRig, door: Door, planter: CanaryPlanter, spec: dict[str, Any]) -> None:
    lst, seen = door.dry_run(p2.bridge_id, "ace"), _view(p2)
    listed = {row_key(r) for r in lst.rows}
    assert set(spec["decoys"]) <= listed, sorted(set(spec["decoys"]) - listed)
    traps = listed & set(spec["traps"])
    RESULT["traps_listed"] = len(traps)
    assert not traps, sorted(traps)
    real = sorted(listed - set(spec["decoys"]))
    RESULT["real_listed_untouched"] = real
    assert all(k.startswith("rules/") for k in real), real  # Middle's real zombies; no real orphan on Middle
    rc = _go(door, lst, spec["decoys"], planter, seen)
    ok = [o for o in rc.ops if o.outcome.value == "ok" and o.pre_image]
    _forget(planter, sorted(f"{o.addr.cls.value}/{o.addr.id}" for o in ok))  # only what the receipt says is gone
    RESULT["decoys_deleted"] = len(ok)
    assert rc.source_snapshot["state"] == "complete" and len(ok) == 5
    after = _view(p2)
    assert all((Class(k.split("/")[0]), k.split("/")[1]) in after for k in real)  # never ticked, still there
    RESULT["passed"].append("decoys")


def test_abort(p2: LiveRig, door: Door, planter: CanaryPlanter, spec: dict[str, Any]) -> None:
    """Two fresh orphan decoys; one is renamed by its own app (the canary key) after the dry run."""
    orphans = [_sensor(planter), _sensor(planter)]
    keys = [f"sensors/{s}" for s in orphans]
    lst, seen = door.dry_run(p2.bridge_id, "ace"), _view(p2)
    assert set(keys) <= {row_key(r) for r in lst.rows}
    planter.mutate("sensors", orphans[1], "", {"name": "p4c renamed"})
    n = len([x for x in (p2.proxy.lines if p2.proxy else []) if x.method == "DELETE"])
    with pytest.raises(WriteRefused) as e:
        _go(door, lst, keys, planter, seen)
    assert e.value.reason == "recheck_fingerprint"
    assert len([x for x in (p2.proxy.lines if p2.proxy else []) if x.method == "DELETE"]) == n
    RESULT["abort"] = "aborted 0 deletes"
    RESULT["passed"].append("abort")


def test_partial(p2: LiveRig, door: Door, planter: CanaryPlanter, spec: dict[str, Any]) -> None:
    rules = [_zombie(planter)[0] for _ in range(4)]
    keys = [f"rules/{r}" for r in rules]
    lst, seen = door.dry_run(p2.bridge_id, "ace"), _view(p2)
    assert p2.proxy is not None
    p2.proxy._fdeletes, p2.proxy.drop_deletes_after = 0, 2  # item 3 of 4: the connection drops, never forwarded
    try:
        rc = _go(door, lst, keys, planter, seen)
    finally:
        p2.proxy.drop_deletes_after = None
    gone = {f"rules/{o.addr.id}" for o in rc.ops if o.outcome.value == "ok"}
    _forget(planter, sorted(gone))
    assert rc.source_snapshot["state"] == "partial(2/4)", rc.source_snapshot
    assert len(gone) == 2 and [o.outcome.value for o in rc.ops] == ["ok", "ok", "unknown"]
    left = {row_key(r) for r in door.dry_run(p2.bridge_id, "ace").rows} & set(keys)
    assert left == set(keys) - gone, left
    RESULT["partial"] = "partial(2/4), next dry run lists the remaining 2"
    RESULT["passed"].append("partial")


def test_cascade(p2: LiveRig, door: Door, planter: CanaryPlanter, spec: dict[str, Any],
                 monkeypatch: pytest.MonkeyPatch) -> None:
    """The bundle row's cascade = its `recycle:true` scene held by no other link; not tickable without the
    scene; and a cascade set that GREW after the dry run aborts the batch at write time (0 deletes)."""
    from hue_bridge_ui.core import cleanup as core
    view = _view(p2)
    bundle = Address(Class.resourcelinks, spec["bundle"])
    scene = Address(Class.scenes, spec["scene"])
    assert core.cascade_set(bundle, view) == frozenset({scene})
    kept = frozenset({bundle})
    ctx = p2.w.ctx(view)

    own = lambda r: Ownership.adopted if r.address in kept else classify(r, ctx).ownership  # noqa: E731
    rows = [r for r in core.dry_run(p2.bridge_id, view, own, kept) if r.address == bundle]
    assert len(rows) == 1 and rows[0].predicate is Predicate.retired_adopted
    row = rows[0]
    assert row.cascade == (f"/scenes/{spec['scene']}",) and not tickable(row, [row])
    # a second canary bundle on the same scene: cascade empty at dry run; deleting it later GROWS row 1's set
    with planter.temporary("resourcelinks", {"name": "p4c bundle2", "description": "p4c", "type": "Link",
                                             "classid": 10011, "recycle": False,
                                             "links": [f"/scenes/{spec['scene']}"]}):
        view = _view(p2)
        row2 = next(r for r in core.dry_run(p2.bridge_id, view, own, kept) if r.address == bundle)
        assert row2.cascade == () and tickable(row2, [row2])
    with pytest.raises(core.RecheckFailed) as e:
        core.recheck(row2, "cascade-arm", [row2], _view(p2), own, kept)
    assert e.value.reason == "cascade"
    # Exercise the execute path as well, using only new canary CLIP resources (scenes are never retired rows).
    victims = [planter.create("sensors", {**_sensor_body(), "recycle": True}) for _ in range(2)]
    parent = planter.create("resourcelinks", {"name": "p4c accounting", "description": "p4c", "type": "Link",
                                             "classid": 10011, "recycle": False,
                                             "links": [f"/sensors/{sid}" for sid in victims]})
    targets = frozenset({Address(Class.resourcelinks, parent), *(Address(Class.sensors, sid) for sid in victims)})
    original = p2.w._owner_of

    def owner_of(view: Any) -> Any:
        base = original(view)
        return lambda r: Ownership.adopted if r.address in targets else base(r)
    monkeypatch.setattr(p2.w, "_owner_of", owner_of)
    accounting = Door({p2.bridge_id: p2.w}, lambda b: NAME, p2.tmp / "cascade-lists",
                      fences=Fences(lambda: _env(p2.bridge_id)), kept=lambda b: targets)
    lst, seen = accounting.dry_run(p2.bridge_id, "ace"), _view(p2)
    rc = _go(accounting, lst, [f"resourcelinks/{parent}", *(f"sensors/{sid}" for sid in victims)], planter, seen)
    gone = [f"{o.addr.cls.value}/{o.addr.id}" for o in rc.ops if o.outcome.value == "ok"]
    _forget(planter, gone)
    assert rc.source_snapshot["state"] == "complete" and len(gone) == 3
    assert all(o.pre_image for o in rc.ops)
    RESULT["cascade"] = "bundle untickable without its scene; grown cascade aborts; accounting complete(3/3)"
    RESULT["passed"].append("cascade")
