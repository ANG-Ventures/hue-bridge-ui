"""Read an iConnectHue cluster and propose its Hue Bridge UI replacement. PURE over a
`BridgeView` (read beforehand by the read-only client): no socket, file, clock or randomness.

    clusters(view)                                   -> [Cluster]          step 1, discovery
    read_cluster(view, cluster, owner_labels)        -> ClusterRead        step 1, the refusals
    propose(view, cluster, owner_labels, *, reserve) -> Proposal           steps 2-4

A Proposal is `diffed` only with 0 divergent traces, the coverage floor met and the compiled rule count
fitting the free budget WITH the originals present. Every refusal is `ImportUnsupported` (the whole
cluster refuses, nothing is written) or, for capacity, `ImportCapacity` with the slots-to-free number.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from typing import Any

from hue_bridge_ui.appname import app_names
from hue_bridge_ui.backend import BridgeView, CompiledPlan, CompileError
from hue_bridge_ui.backend.hue_v1_rules.compiler import compile_automation
from hue_bridge_ui.core.address import Address, Class, Resource, canonical, parse
from hue_bridge_ui.core.adopt import (
    FORBIDDEN_IMPORT_LABELS, HUE_BRIDGE_UI_BUNDLE_CLASSID, ICH_BUNDLE_CLASSID, ICH_DESCRIPTION_PREFIX,
    IMPORT_OWNER_LABELS_DEFAULT, adopt_fingerprint,
)
from hue_bridge_ui.core.receipts import AdoptLeg, OpKind, OpOutcome, ReceiptOp
from hue_bridge_ui.core.refs import RefsError, refs
from hue_bridge_ui.core.tag import tag_of
from hue_bridge_ui.importer.decompile import Decompiled, ImportUnsupported, decompile, is_memory, normal_form
from hue_bridge_ui.sim.diff import DEFAULT_BUDGET, DiffResult, Unproven, diff

__all__ = ["Cluster", "ClusterRead", "ImportCapacity", "Proposal", "clusters", "label_of", "owner_labels_from_env",
           "propose", "read_cluster"]

_NAME_MAX = 14  # compiler HUMAN_NAME_MAX (21) - " " - the longest memory symbol (`v_m999`)
_RULE_RESERVE = 5  # hue_bridge_ui.capacity.RESERVE["rules"]; one bridge's exception lowers it for one plan id
_WILD_ACTIONS = frozenset({(Class.groups, ("action",)), (Class.lights, ("state",)), (Class.sensors, ("state",)),
                           (Class.sensors, ("config",)), (Class.schedules, ()), (Class.scenes, ())})


class ImportCapacity(Exception):
    """`CAPACITY`: the compiled program does not fit beside the originals; `slots_to_free` says by how much."""

    def __init__(self, compiled: int, free: int, reserve: int) -> None:
        self.compiled, self.free, self.reserve = compiled, free, reserve
        self.slots_to_free = compiled - (free - reserve)
        super().__init__(f"CAPACITY: compiled {compiled} rules, bridge reports {free} free, reserve {reserve}: "
                         f"free {self.slots_to_free} more rule slot(s) first")


@dataclass(frozen=True, slots=True)
class Cluster:
    bridge_id: str
    bundle: str  # resourcelink id
    name: str
    rules: tuple[str, ...]
    sensors: tuple[str, ...]  # linked sensors (physical + memory)
    scenes: tuple[str, ...]
    schedules: tuple[str, ...] = ()  # linked schedules: the cluster refuses (`linked_schedule`)

    @property
    def import_key(self) -> str:
        return f"{self.bridge_id}/resourcelinks/{self.bundle}"


@dataclass(frozen=True, slots=True)
class ClusterRead:
    cluster: Cluster
    rules: Mapping[str, Mapping[str, Any]]  # every linked rule (enabled or not)
    sensors: Mapping[str, Mapping[str, Any]]  # every sensor a linked rule names, + the linked ones
    switches: Mapping[str, str]  # physical input sensor -> switch | tap | rotary
    buttons: Mapping[str, tuple[int, ...]]
    owner: str  # the owner token every linked rule carries


@dataclass(frozen=True, slots=True)
class Proposal:
    read: ClusterRead
    decompiled: Decompiled
    plan: CompiledPlan
    diff: DiffResult
    fingerprints: Mapping[str, str]  # canonical address -> adopt fingerprint, every adoptable resource
    enabled: tuple[str, ...]  # rule ids enabled at read (the ones step 5 disables and Restore re-enables)
    reserve: int
    free_rules: int
    # outside enabled rules that only also WRITE what the cluster writes (allowed, shown)
    also_controlled_by: tuple[Mapping[str, Any], ...] = ()

    @property
    def compiled_rules(self) -> int:
        return len(self.plan.rules)

    @property
    def original_rules(self) -> int:
        return len(self.read.cluster.rules)

    @property
    def diffed(self) -> bool:
        return not self.diff.divergent and not self.diff.coverage_missing and not self.diff.over_budget

    def record(self) -> dict[str, Any]:
        """The import record's body (journaled by the writer as state `diffed`)."""
        c = self.read.cluster
        return {"bridge_id": c.bridge_id, "bundle": c.bundle, "name": c.name,
                "cluster": sorted(self.fingerprints), "fingerprints": dict(sorted(self.fingerprints.items())),
                "enabled": list(self.enabled), "owner": self.read.owner,
                "automation": self.plan.source_snapshot.get("automation"),
                "compiled_rules": self.compiled_rules, "original_rules": self.original_rules,
                "dead": list(self.decompiled.dead), "divergent": len(self.diff.divergent),
                "coverage_missing": list(self.diff.coverage_missing), "runs": self.diff.runs,
                "also_controlled_by": [dict(x) for x in self.also_controlled_by],
                "digest": self.digest()}

    def digest(self) -> str:
        body = {"fingerprints": dict(sorted(self.fingerprints.items())),
                "ops": [[o.addr.cls.value, o.addr.id, o.body] for o in self.plan.ops]}
        return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def label_of(token: str, view: BridgeView) -> str:
    """The whitelist name behind an owner token (`config.whitelist[token].name`), else the token's own label."""
    cfg = view.get(Address(Class.config, ""))
    wl = cfg.body.get("whitelist") if cfg is not None else None
    entry = wl.get(token) if isinstance(wl, Mapping) else None
    name = entry.get("name") if isinstance(entry, Mapping) else None
    return str(name) if isinstance(name, str) and name else token.removeprefix("key:")


def _label_matches(label: str, wanted: Collection[str]) -> bool:
    """`iConnectHue#iPhone` matches itself and `iConnectHue`; `hue_bridge_ui#canary` (or the same label under a name
    in HUE_BRIDGE_UI_EXTRA_APP_NAMES) matches `canary`."""
    app, _, dev = label.partition("#")
    return label in wanted or app in wanted or (app in app_names() and dev in wanted)


def owner_labels_from_env(env: Mapping[str, str]) -> frozenset[str]:
    """`HUE_BRIDGE_UI_IMPORT_OWNER_LABELS` (comma-separated), default `IMPORT_OWNER_LABELS_DEFAULT`."""
    raw = env.get("HUE_BRIDGE_UI_IMPORT_OWNER_LABELS")
    if raw is None or not raw.strip():
        return IMPORT_OWNER_LABELS_DEFAULT
    return frozenset(x.strip() for x in raw.split(",") if x.strip())


def _id(text: str) -> tuple[Class, str] | None:
    try:
        a = parse(text)
    except Exception:  # noqa: BLE001 - a link shape we do not know is not part of the cluster
        return None
    return a.cls, a.id


def clusters(view: BridgeView) -> list[Cluster]:
    """Every iConnectHue per-accessory bundle on the bridge (classid 10011, `Resources of ` description);
    our own bundles are excluded by classid and by tag."""
    out: list[Cluster] = []
    for (cls, rid), res in sorted(view.resources.items(), key=lambda kv: _natural(kv[0][1])):
        if cls is not Class.resourcelinks:
            continue
        b = res.body
        if b.get("classid") != ICH_BUNDLE_CLASSID or b.get("classid") == HUE_BRIDGE_UI_BUNDLE_CLASSID:
            continue
        if not str(b.get("description", "")).startswith(ICH_DESCRIPTION_PREFIX) or tag_of(res) is not None:
            continue
        by: dict[Class, list[str]] = {Class.rules: [], Class.sensors: [], Class.scenes: [], Class.schedules: []}
        for link in b.get("links") or []:
            hit = _id(str(link))
            if hit is not None and hit[0] in by:
                by[hit[0]].append(hit[1])
        out.append(Cluster(view.bridge_id, rid, str(b.get("name", "")),
                           tuple(sorted(by[Class.rules], key=_natural)), tuple(sorted(by[Class.sensors], key=_natural)),
                           tuple(sorted(by[Class.scenes])), tuple(sorted(by[Class.schedules], key=_natural))))
    return out


def _natural(s: str) -> tuple[int, str]:
    return (int(s), "") if s.isdigit() else (1 << 30, s)


def read_cluster(view: BridgeView, cluster: Cluster, owner_labels: Collection[str]) -> ClusterRead:
    """Step 1. Refuses unless every linked rule exists, is owned by a token whose label is in `owner_labels`,
    and parses to the wild shapes. A linked schedule refuses: its behaviour is neither imported nor
    simulated, so dropping it would make the equivalence claim false."""
    if cluster.schedules:
        raise ImportUnsupported("linked_schedule", ", ".join(f"/schedules/{x}" for x in cluster.schedules))
    rules: dict[str, Mapping[str, Any]] = {}
    owners: set[str] = set()
    for rid in cluster.rules:
        res = view.get(Address(Class.rules, rid))
        if res is None:
            raise ImportUnsupported("missing", f"/rules/{rid}")
        owner = res.body.get("owner")
        if not isinstance(owner, str) or not _label_matches(label_of(owner, view), owner_labels):
            raise ImportUnsupported("owner", f"/rules/{rid} owner {owner!r} ({label_of(str(owner), view)}) "
                                             f"not in {sorted(owner_labels)}")
        owners.add(owner)
        try:
            rr = refs(res)
        except RefsError as e:
            raise ImportUnsupported("shape", str(e)) from None
        for ref in rr:
            if ref.kind.value == "target" and (ref.addr.cls, ref.addr.subpath) not in _WILD_ACTIONS:
                raise ImportUnsupported("shape", f"/rules/{rid} {ref.where} {canonical(ref.addr)}")
        rules[rid] = res.body
    if len(owners) != 1:
        raise ImportUnsupported("owner", f"the cluster's rules carry {len(owners)} owners")
    sensor_ids = set(cluster.sensors)
    for body in rules.values():
        for c in list(body.get("conditions") or []) + list(body.get("actions") or []):
            hit = _id(str(c.get("address", "")))
            if hit is not None and hit[0] is Class.sensors:
                sensor_ids.add(hit[1])
    sensors: dict[str, Mapping[str, Any]] = {}
    for sid in sensor_ids:
        res = view.get(Address(Class.sensors, sid))
        if res is None:
            raise ImportUnsupported("missing", f"/sensors/{sid}")
        sensors[sid] = res.body
    switches: dict[str, str] = {}
    buttons: dict[str, set[int]] = {}
    for sid, b in sensors.items():
        t = str(b.get("type", ""))
        if t.endswith("Rotary"):
            switches[sid] = "rotary"
        elif t.endswith("Switch"):
            switches[sid] = "tap" if str(b.get("modelid", "")).upper() == "ZGPSWITCH" else "switch"
    for body in rules.values():
        for c in body.get("conditions") or []:
            p = str(c.get("address", "")).strip("/").split("/")
            if len(p) == 4 and p[0] == "sensors" and p[3] == "buttonevent" and p[1] in switches:
                try:
                    code = int(str(c.get("value")))
                except ValueError:
                    continue
                if switches[p[1]] == "tap":
                    from hue_bridge_ui.core.buttons import TAP_CODES
                    buttons.setdefault(p[1], set()).update(b for b, v in TAP_CODES.items() if v == code)
                else:
                    buttons.setdefault(p[1], set()).add(code // 1000)
    return ClusterRead(cluster, rules, sensors, switches, {k: tuple(sorted(v)) for k, v in buttons.items()},
                       owners.pop())


def _world(view: BridgeView, exclude: Collection[tuple[Class, str]]) -> dict[str, Any]:
    # the clock pair (`UTC` + bridge-local `localtime`) as the bridge reported it; the simulator ages sensor
    # `lastupdated` (UTC) against it and refuses timers without it
    cfg = view.get(Address(Class.config, ""))
    clock = {k: cfg.body[k] for k in ("UTC", "localtime") if cfg is not None and k in cfg.body}
    if not clock and view.localtime:
        clock = {"localtime": view.localtime, **({"UTC": view.utc} if view.utc else {})}
    dump: dict[str, Any] = {"config": clock, "lights": {}, "groups": {}, "scenes": {}, "sensors": {}}
    for (cls, rid), res in view.resources.items():
        if cls.value in dump and cls is not Class.config and (cls, rid) not in exclude:
            dump[cls.value][rid] = json.loads(json.dumps(dict(res.body)))
    return dump


def _plan_side(plan: CompiledPlan) -> tuple[dict[str, Any], dict[str, Any]]:
    rules: dict[str, Any] = {}
    sensors: dict[str, Any] = {}
    for o in plan.ops:
        body = json.loads(json.dumps(dict(o.body)))
        if o.addr.cls is Class.rules:
            rules[o.addr.id] = body
        elif o.addr.cls is Class.sensors:
            sensors[o.addr.id] = body
    return rules, sensors


def propose(view: BridgeView, cluster: Cluster, owner_labels: Collection[str] = IMPORT_OWNER_LABELS_DEFAULT, *,
            reserve: int = _RULE_RESERVE, budget: int = DEFAULT_BUDGET, max_len: int = 3,
            run_diff: bool = True) -> Proposal:
    """Steps 1-4. Raises `ImportUnsupported` / `ImportCapacity`; returns a Proposal whose `diffed` says
    whether step 5 may run (a divergence is removed only by editing the source, never here).
    `run_diff=False` (step 5's re-read): decompile, compile and fingerprint only; the caller compares the
    digest with the `diffed` record's, which binds the plan to the one that was diffed."""
    if FORBIDDEN_IMPORT_LABELS & set(IMPORT_OWNER_LABELS_DEFAULT):  # pragma: no cover -, asserted by a test
        raise AssertionError("the default import owner set holds a forbidden label")
    if reserve < 0:
        raise ImportCapacity(0, 0, reserve)
    rd = read_cluster(view, cluster, owner_labels)
    also = _closure(view, cluster, rd)
    # the compiler names each resource `<name> <sym>` (sym <= 6: `v_m147`) and the writer adds the 10-char tag
    name = cluster.name[:_NAME_MAX].strip() or f"Import {cluster.bundle}"[:_NAME_MAX]
    dc = decompile(rd.rules, rd.sensors, automation_id=f"imp-{cluster.bundle}", name=name)
    view = _as_adopted(view, cluster, rd)
    try:
        plan = compile_automation(dc.source, view)
    except CompileError as e:
        if e.reason.value == "CAPACITY":
            pass
        else:
            raise ImportUnsupported(f"compile:{e.reason.value}", e.detail) from None
        plan = _compile_ignoring_capacity(dc, view)
    _check_round_trip(dc, plan, view)
    enabled = tuple(r for r in cluster.rules if rd.rules[r].get("status") == "enabled")
    orig_rules = {r: rd.rules[r] for r in enabled}
    orig_sensors = {s: b for s, b in rd.sensors.items() if is_memory(b)}
    # the compiled program keeps its modes in NEW sensors: a rule (or schedule) outside the cluster that reads a
    # cluster memory would lose its input when the originals are disabled, and the diff cannot see it
    for (cls, rid), res in view.resources.items():
        if cls not in (Class.rules, Class.schedules) or (cls is Class.rules and rid in cluster.rules):
            continue
        try:
            named = {x.addr.id for x in refs(res) if x.addr.cls is Class.sensors}
        except RefsError:
            named = set(orig_sensors) & set(json.dumps(res.body).replace('"', "/").split("/"))
        if named & set(orig_sensors):
            raise ImportUnsupported("shared_memory", f"/{cls.value}/{rid} reads cluster memory "
                                                     f"{sorted(named & set(orig_sensors))}")
    world = _world(view, {(Class.rules, r) for r in cluster.rules} | {(Class.sensors, s) for s in orig_sensors})
    c_rules, c_sensors = _plan_side(plan)
    # the coverage floor is over EVERY enabled original rule, the dead ones included: they run on the
    # original side, so a dead rule that fired with a visible effect would show as a divergence
    covered = set(orig_rules)
    mode_map = {sid: f"$ref:v_{name}" for sid, name in dc.memory.items()}
    if not run_diff:
        result = DiffResult((), (), 0, 0)
    else:
        try:
            result = diff(world, (orig_rules, orig_sensors), (c_rules, c_sensors), rd.switches, rd.buttons,
                          max_len=max_len, budget=budget, mode_map=mode_map)
        except Unproven as e:
            raise ImportUnsupported(f"unproven:{e}", "simulation cannot certify this cluster") from None
    result = DiffResult(result.divergent, tuple(r for r in result.coverage_missing if r in covered), result.runs,
                        result.steps, result.over_budget, result.fired_original, result.fired_compiled)
    if result.over_budget:
        raise ImportUnsupported("budget", f"{result.steps} steps > {budget}")
    if result.coverage_missing:
        raise ImportUnsupported("coverage", f"rules never fired by the alphabet: {list(result.coverage_missing)}")
    caps = view.capabilities.get("rules") if isinstance(view.capabilities, Mapping) else None
    free = caps.get("available") if isinstance(caps, Mapping) else None
    if not isinstance(free, int) or isinstance(free, bool):
        raise ImportUnsupported("capacity_unknown", "bridge reported no free rule count")
    if len(plan.rules) > free - reserve:
        raise ImportCapacity(len(plan.rules), free, reserve)
    fps: dict[str, str] = {}
    for rid in cluster.rules:
        fps[f"/rules/{rid}"] = adopt_fingerprint(Resource(Class.rules, rid, rd.rules[rid]))
    for sid in sorted(orig_sensors, key=_natural):
        if sid in cluster.sensors:
            fps[f"/sensors/{sid}"] = adopt_fingerprint(Resource(Class.sensors, sid, rd.sensors[sid]))
    for scid in cluster.scenes:
        sc = view.get(Address(Class.scenes, scid))
        if sc is not None:
            fps[f"/scenes/{scid}"] = adopt_fingerprint(sc)
    bundle = view.get(Address(Class.resourcelinks, cluster.bundle))
    if bundle is not None:
        fps[f"/resourcelinks/{cluster.bundle}"] = adopt_fingerprint(bundle)
    return Proposal(rd, dc, plan, result, fps, enabled, reserve, free, also)


@dataclass(frozen=True, slots=True)
class _Intended:
    """The adoption step 5 will make, as an `AdoptionIndex`, so the compile judges a recall of a cluster scene
    the way the install will (a `body_scene` may resolve to an adopted scene)."""

    ops: Mapping[tuple[str, Class, str], ReceiptOp]

    def adoption(self, bridge_id: str, cls: Class, id: str) -> ReceiptOp | None:
        return self.ops.get((bridge_id, cls, id))


def _as_adopted(view: BridgeView, cluster: Cluster, rd: ClusterRead) -> BridgeView:
    ops: dict[tuple[str, Class, str], ReceiptOp] = {}
    for cls, ids in ((Class.scenes, cluster.scenes), (Class.rules, cluster.rules), (Class.sensors, cluster.sensors)):
        for rid in ids:
            res = view.get(Address(cls, rid))
            if res is None:
                continue
            st = res.body.get("status") if cls is Class.rules else None
            owner = res.body.get("owner") if "owner" in res.body else None
            ops[(view.bridge_id, cls, rid)] = ReceiptOp(
                Address(cls, rid), OpKind.adopt, dict(res.body), dict(res.body), OpOutcome.ok,
                adopt=AdoptLeg(owner if isinstance(owner, str) else None, "proposed",
                               st if isinstance(st, str) else None))
    return BridgeView(view.bridge_id, view.resources, view.capabilities, view.our_key_tokens, view.receipts,
                      view.localtime, sched_token=view.sched_token, adoptions=_Intended(ops), utc=view.utc)


def _check_round_trip(dc: Decompiled, plan: CompiledPlan, view: BridgeView) -> None:
    """The proposal is only as good as the source: decompile the COMPILED program again and require the same
    normalised source. A construct the decompiler lost (a delay, a guard, an order) cannot survive both
    directions unchanged; whatever does not is refused, never approximated."""
    rules, sensors = _plan_side(plan)
    for (cls, sid), res in view.resources.items():
        if cls is Class.sensors:
            sensors.setdefault(sid, json.loads(json.dumps(dict(res.body))))
    rules = {rid: {**r, "status": "enabled"} for rid, r in rules.items()}
    types = {sid: str(b.get("type", "")) for sid, b in sensors.items()}
    try:
        again = decompile(rules, sensors, automation_id=dc.source.id, name=dc.source.name).source
    except ImportUnsupported as e:
        raise ImportUnsupported("not_round_trippable:recompile", e.construct) from None
    want, got = normal_form(dc.source, types), normal_form(again, types)
    if want != got:
        what = next((k for k in sorted(set(want) | set(got)) if want.get(k) != got.get(k)), "source")
        raise ImportUnsupported("not_round_trippable:source", f"field {what!r} differs after recompile")


def _lights_of(view: BridgeView, cls: Class, rid: str) -> set[str]:
    """The lights a group / scene / light address reaches (group 0 = every light)."""
    if cls is Class.lights:
        return {rid}
    if cls is Class.groups and rid == "0":
        return {i for (c, i) in view.resources if c is Class.lights}
    if cls in (Class.groups, Class.scenes):
        res = view.get(Address(cls, rid))
        if res is None or not isinstance(res.body.get("lights"), list):
            raise ImportUnsupported("unproven_dependencies", f"/{cls.value}/{rid} membership unavailable")
        return {str(x) for x in res.body["lights"]}
    return set()


def _touched(view: BridgeView, body: Mapping[str, Any], *, actions_only: bool) -> tuple[set[tuple[Class, str]], set[str]]:
    """(addresses, lights) a rule body names: its action targets (and recalled scenes), plus its condition
    addresses unless `actions_only`."""
    items = list(body.get("actions") or []) + ([] if actions_only else list(body.get("conditions") or []))
    addrs: set[tuple[Class, str]] = set()
    for it in items:
        hit = _id(str(it.get("address", "")))
        b = it.get("body")
        if isinstance(b, Mapping) and "scene" in b:
            scene = str(b["scene"])
            res = view.get(Address(Class.scenes, scene))
            if res is None or not isinstance(res.body.get("lights"), list):
                raise ImportUnsupported("unproven_dependencies", f"scene {scene} membership unavailable")
            addrs.add((Class.scenes, scene))
            # Other action fields still affect the addressed group.
            if hit is not None and set(b) - {"scene"}:
                addrs.add(hit)
        elif hit is not None:
            addrs.add(hit)
    lights: set[str] = set()
    for cls, rid in addrs:
        lights |= _lights_of(view, cls, rid)
    return addrs, lights


def _reads(view: BridgeView, conds: Collection[Mapping[str, Any]]) -> tuple[set[tuple[Class, str]], set[str]]:
    """(addresses, lights) a list of conditions reads; a group or light condition reads its lights (group 0 =
    every light)."""
    addrs: set[tuple[Class, str]] = set()
    for c in conds:
        hit = _id(str(c.get("address", "")))
        if hit is not None:
            addrs.add(hit)
    lights: set[str] = set()
    for cls, rid in addrs:
        if cls in (Class.groups, Class.lights):
            lights |= _lights_of(view, cls, rid)
    return addrs, lights


def _triggers(conds: Collection[Mapping[str, Any]]) -> set[tuple[Class, str]]:
    """All condition resources can trigger a rule on change, including eq-only conditions."""
    out: set[tuple[Class, str]] = set()
    for c in conds:
        hit = _id(str(c.get("address", "")))
        if hit is not None:
            out.add(hit)
    return out


def _closure(view: BridgeView, cluster: Cluster, rd: ClusterRead) -> tuple[dict[str, Any], ...]:
    """Refuse shared condition inputs, sensor dependencies and outside readers of affected lights.

    Equal hop depths cannot prove within-pass ordering. Only independent write-only light overlap is
    allowed and reported as `also_controlled_by`."""
    trig: set[tuple[Class, str]] = set()
    reads_a: set[tuple[Class, str]] = set()
    reads_l: set[str] = set()
    writes_a: set[tuple[Class, str]] = set()
    writes_l: set[str] = set()
    cluster_writes: dict[str, list[frozenset[tuple[str, str]]]] = {}
    for body in rd.rules.values():
        if body.get("status") != "enabled":
            continue
        conds = list(body.get("conditions") or [])
        trig |= _triggers(conds)
        ra, rl = _reads(view, conds)
        reads_a |= ra
        reads_l |= rl
        a, l_ = _touched(view, body, actions_only=True)
        writes_a |= a
        writes_l |= l_
        for key, actions in _writes(view, body).items():
            cluster_writes.setdefault(key, []).extend(actions)
    memory = {(Class.sensors, s) for s, b in rd.sensors.items() if is_memory(b)}
    also: list[dict[str, Any]] = []
    for (cls, rid), res in sorted(view.resources.items(), key=lambda kv: _natural(kv[0][1])):
        if cls is not Class.rules or rid in cluster.rules or res.body.get("status") != "enabled":
            continue
        conds = list(res.body.get("conditions") or [])
        same = sorted(f"/{c.value}/{i}" for c, i in _triggers(conds) & trig)
        if same:
            raise ImportUnsupported(f"outside_rule:same_trigger:{rid}",
                                    f"/rules/{rid} triggers on {', '.join(same)}, which a cluster trigger reads")
        ra, rl = _reads(view, conds)
        if rl & writes_l or _direct(ra & writes_a):
            raise ImportUnsupported(f"outside_light_reader:{rid}",
                                    f"/rules/{rid} reads affected state "
                                    f"{sorted(rl & writes_l, key=_natural) + _direct(ra & writes_a)}")
        rhit = sorted(f"/{c.value}/{i}" for c, i in ra & writes_a if c is Class.sensors)
        if rhit:
            raise ImportUnsupported(f"outside_rule:reads_our_writes:{rid}",
                                    f"/rules/{rid} reads {', '.join(dict.fromkeys(rhit))}, which the cluster writes")
        wa, wl = _touched(view, res.body, actions_only=True)
        mem = sorted(f"/{c.value}/{i}" for c, i in wa & memory)
        if mem:
            raise ImportUnsupported("shared_memory", f"/rules/{rid} writes cluster memory {mem}")
        whit = sorted(f"/{c.value}/{i}" for c, i in wa & reads_a if c is Class.sensors)
        if whit:
            raise ImportUnsupported(f"outside_rule:writes_our_reads:{rid}",
                                    f"/rules/{rid} writes {', '.join(dict.fromkeys(whit))}, which the cluster reads")
        # the group/light address itself is a dependency ALONGSIDE its expanded lights: a membership write to a
        # currently empty group changes the group's state while expanding to no light
        incoming = [f"/lights/{x}" for x in sorted(wl & reads_l, key=_natural)] + _direct(wa & reads_a)
        if incoming:
            raise ImportUnsupported(f"outside_light_writer:{rid}:{incoming[0]}",
                                    f"/rules/{rid} writes cluster condition state {incoming}")
        # a PUT /scenes/<s> (storelightstate or any body) changes what the cluster's recall of s does: never an
        # overlap to show, always a refusal
        put = {x for a in res.body.get("actions") or [] if (x := _id(str(a.get("address", "")))) is not None}
        scenes = sorted(f"/scenes/{i}" for c, i in put & writes_a if c is Class.scenes)
        if scenes:
            raise ImportUnsupported(f"outside_scene_writer:{rid}:{scenes[0]}",
                                    f"/rules/{rid} writes {', '.join(scenes)}, which the cluster recalls")
        shared = wl & writes_l
        if shared or (wa & writes_a):
            # write-only overlap is allowed ONLY when the writes commute (disjoint attributes or one identical
            # value); every enabled outside rule may fire in the same pass and replacement rule ids are not ours
            # to order, so anything else is refused
            theirs = _writes(view, res.body)
            for key in sorted(theirs.keys() & cluster_writes, key=_key_order):
                if not _commute(cluster_writes[key], theirs[key]):
                    raise ImportUnsupported(f"conflicting_write_overlap:{rid}:{key}",
                                            f"/rules/{rid} writes {key} without commuting with the cluster")
            also.append({"rule": rid, "name": str(res.body.get("name", "")),
                         "lights": sorted(shared, key=_natural)})
    return tuple(also)


def _direct(addrs: Collection[tuple[Class, str]]) -> list[str]:
    return sorted((f"/{c.value}/{i}" for c, i in addrs if c in (Class.groups, Class.lights)),
                  key=lambda k: (k.split("/")[1], _natural(k.split("/")[2])))


def _key_order(key: str) -> tuple[bool, str, tuple[int, str]]:
    _, cls, rid = key.split("/", 2)
    return cls != "lights", cls, _natural(rid)


_ALL = "*"  # a scene recall: every attribute of a member light, valued by the scene id


def _writes(view: BridgeView, body: Mapping[str, Any]) -> dict[str, list[frozenset[tuple[str, str]]]]:
    """Ordered atomic action bodies per reached light and direct resource address.

    Keep body grouping too: `on` in the SAME request permits a brightness write to an off light.
    A group membership write must meet actions at the direct group key, even for an empty group.
    """
    out: dict[str, list[frozenset[tuple[str, str]]]] = {}
    action: dict[str, set[tuple[str, str]]] = {}

    def put(key: str, attr: str, value: Any) -> None:
        action.setdefault(key, set()).add((attr, json.dumps(value, sort_keys=True)))

    for it in body.get("actions") or []:
        action = {}
        addr = str(it.get("address", ""))
        hit = _id(addr)
        if hit is None:
            continue
        cls, rid = hit
        b = it.get("body")
        b = b if isinstance(b, Mapping) else {}
        sub = addr.rstrip("/").split("/", 3)[3] if addr.count("/") >= 3 else ""
        for k, val in b.items():
            # a membership write changes which lights every action on the group reaches
            put(f"/{cls.value}/{rid}", _ALL if (cls is Class.groups and not sub and k == "lights") else str(k), val)
        if (cls, sub) not in ((Class.lights, "state"), (Class.groups, "action")):
            for key, values in action.items():
                out.setdefault(key, []).append(frozenset(values))
            continue
        state = {k: val for k, val in b.items() if k != "scene"}
        for light in _lights_of(view, cls, rid) if state else ():
            for k, val in state.items():
                put(f"/lights/{light}", str(k), val)
        if "scene" in b:
            for light in _lights_of(view, Class.scenes, str(b["scene"])):
                put(f"/lights/{light}", _ALL, b["scene"])
        for key, values in action.items():
            out.setdefault(key, []).append(frozenset(values))
    return out


# attribute names are not state: `bri`/`bri_inc` change one brightness, every colour write sets `colormode`
_COLOUR = frozenset({"xy", "hue", "sat", "ct", "colormode", "effect"})


def _family(attr: str) -> str:
    """The bridge state an attribute changes. `on` gates every other light write (the bridge drops `bri` sent
    to an off light), so it shares every family, like a scene recall or a membership write (`*`)."""
    if attr in (_ALL, "on"):
        return _ALL
    base = attr[:-4] if attr.endswith("_inc") else attr
    return "colour" if base in _COLOUR else base


def _commute(ours: list[frozenset[tuple[str, str]]], theirs: list[frozenset[tuple[str, str]]]) -> bool:
    """Structural sufficient proof, not a sampled-state guess. Actions retain their order and body grouping.
    Every shared family must contain only one identical atomic write on both sides, since conditional
    cluster rules can execute a subset of the aggregate. Scene/direct mixtures always refuse.
    """
    def mixed_scene(w: list[frozenset[tuple[str, str]]]) -> bool:
        attrs = {a for action in w for a, _ in action}
        return _ALL in attrs and len(attrs) > 1

    if mixed_scene(ours) or mixed_scene(theirs):
        return False

    def fams(w: list[frozenset[tuple[str, str]]]) -> dict[str, list[frozenset[tuple[str, str]]]]:
        out: dict[str, list[frozenset[tuple[str, str]]]] = {}
        for action in w:
            transition = next((v for a, v in action if a == "transitiontime"), "4")
            for family in {_family(a) for a, _ in action if a != "transitiontime"}:
                values = frozenset((a, v) for a, v in action if _family(a) == family and a != "transitiontime")
                out.setdefault(family, []).append(values | {("transitiontime", transition)})
        return out

    fo, ft = fams(ours), fams(theirs)
    if _ALL in fo or _ALL in ft:
        return len(set(ours)) == 1 and set(ours) == set(theirs)
    return all(len(set(fo[f])) == 1 and set(fo[f]) == set(ft[f]) for f in fo.keys() & ft.keys())


def _compile_ignoring_capacity(dc: Decompiled, view: BridgeView) -> CompiledPlan:
    """Compile against a view that reports room, so the CAPACITY check here (with the originals present and
    the import's own reserve) is the one that refuses, with the slots-to-free number."""
    roomy = dict(view.capabilities) if isinstance(view.capabilities, Mapping) else {}
    # RULE capacity only: a sensor / resourcelink shortfall stays a compile refusal (it is not the rule count
    # `propose` re-checks below, and a plan that needs a sensor the bridge cannot hold cannot be installed)
    e = dict(roomy.get("rules") or {})
    e["available"] = 10_000
    roomy["rules"] = e
    v = BridgeView(view.bridge_id, view.resources, roomy, view.our_key_tokens, view.receipts, view.localtime,
                   sched_token=view.sched_token, adoptions=view.adoptions, utc=view.utc)
    try:
        return compile_automation(dc.source, v)
    except CompileError as e:
        raise ImportUnsupported(f"compile:{e.reason.value}", e.detail) from None

