"""Four-bridge staging: every source bridge's v1 + v2 state into ONE isolated own-engine store, loss-accounted.

The preview (`cluster.propose`) answers "can Hue Bridge UI rewrite this iConnectHue bundle on its bridge". This answers
the migration question: what the own engine (`hue_bridge_ui.engine`) holds once all four bridges are merged into it,
and what each source object became. Nothing here talks to a bridge or to Z2M: the input is read-only dumps (the
inventory's `v1_full.json` / `v2_all.json`, optionally `v1_scene_lightstates.json` and/or the capture's native
`v1_scene_details.json`) and the only write is the
target engine store, which must be empty (an isolated stage, never a running engine).

    load_source(dir)                       -> Source
    plan(sources, *, preview=True)         -> Plan      pure; refuses unless every source object is accounted
    stage(state_dir, sources)              -> report    one journaled transaction; a rerun of the same plan is a no-op
    rollback(state_dir)                    -> report    one compensating transaction; the store returns to its pre-image

Ids. Every v1 id is bridge-local, so each class is renumbered: bridges in bridge-id order, ids in natural order,
the engine's counter per class (`scNNNNNN` for scenes, as `Engine._create` mints them). Every reference (rule
conditions and actions, a rule's `scene` recall, schedule commands, bundle links, group/scene members, v2
behaviour targets) is rewritten through the SAME bridge's map. A bridge's group 0 (all ITS lights) is not the
engine's group 0 (all lights): when a bridge's resources name `/groups/0` it becomes a synthesized group.

Ledger. One entry per source object (lights, groups, sensors, rules, scenes, schedules, resourcelinks, v2 scenes,
v2 behaviours, v2 smart scenes) with one disposition:

    staged        the engine holds it and can run it
    staged_gaps   held; `gaps` names what the engine will not do for it (a schedule write, an inert trigger...)
    staged_inert  held as data only (schedules, Daylight/temperature/rotary sensors, v2 behaviours)
    quarantined   held, never run: a reference to a resource the source no longer has (`stale`), or no source
                  for a scene's per-light states. An ENABLED rule with a stale reference is stored with status
                  `quarantined` (the engine evaluates `enabled` only) and `_import.source_status` keeps the original
    merged        a v2 scene folded into its v1 scene (palette, speed, dynamics carried on the engine scene)

Disabled state is preserved verbatim (rule `status`, schedule `status`, behaviour `enabled`). Nothing is dropped:
`plan` raises `StageRefused` if any source id has no ledger entry, or if a class exceeds the engine's LIMITS.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
import re
import sys
import tempfile
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from hue_bridge_ui.engine.core import CLIP_TYPES, LIMITS
from hue_bridge_ui.engine.devices import MOTION_MODELS, ROTARY_MODELS, SWITCH_MODELS
from hue_bridge_ui.engine.rules import OPERATORS
from hue_bridge_ui.engine.store import Store

__all__ = [
    "ANALYSIS_METHODS",
    "DISPOSITIONS",
    "LEDGER_CLASSES",
    "Plan",
    "Source",
    "StageRefused",
    "check_ledger_path",
    "export_ledger",
    "load_source",
    "load_sources",
    "main",
    "plan",
    "rollback",
    "stage",
]

DISPOSITIONS = ("staged", "staged_gaps", "staged_inert", "quarantined", "merged")
V1_CLASSES = ("lights", "groups", "sensors", "rules", "scenes", "schedules", "resourcelinks")
V2_CLASSES = {"v2_scenes": "scene", "behaviors": "behavior_instance", "smart_scenes": "smart_scene"}
LEDGER_CLASSES = (*V1_CLASSES, *V2_CLASSES)
STORE_V2 = {"behaviors": "_behaviors", "smart_scenes": "_smart_scenes"}  # inert v2 data: `_` = never rendered
IMPORT_META = "import"
LEDGER_FILE = "import-ledger.json"

# a v1 path: optional `/api/<user>` (schedule commands), class, id, rest
_ADDR = re.compile(r"^(/api/[^/]+)?/(lights|groups|sensors|scenes|rules|schedules|resourcelinks)/([^/]+)(/.*)?$")
# physical sensor type -> the engine's sensormap kind (core._devices); every other kind is held inert
_HW_KIND = {"ZLLSwitch": "switch", "ZGPSwitch": "switch", "ZLLPresence": "presence", "ZLLLightLevel": "lightlevel",
            "ZLLRelativeRotary": "rotary"}  # the tap dial's ring: the engine's `<ieee>/rotary` (core._devices)
_HW_SUPPORTED = {"switch": SWITCH_MODELS, "presence": MOTION_MODELS, "lightlevel": MOTION_MODELS,
                 "rotary": ROTARY_MODELS}
_INERT_HW = {"ZLLTemperature": "temperature"}


class StageRefused(RuntimeError):
    """Staging cannot run (or would lose something): nothing was written."""


# ---------------------------------------------------------------------------------------------------- sources
@dataclass(frozen=True)
class Source:
    bridge_id: str
    name: str
    v1: Mapping[str, Any]
    v2: Mapping[str, Any] | None = None
    scene_lightstates: Mapping[str, Any] | None = None
    origin: str = ""
    scene_details: Mapping[str, Any] | None = None  # `v1_scene_details.json`: scene id -> GET /scenes/<id> body

    @property
    def digest(self) -> str:
        d = {"v1": self.v1, "v2": self.v2, "ls": self.scene_lightstates}
        if self.scene_details is not None:  # absent keeps the digest of a source without the capture unchanged
            d["sd"] = self.scene_details
        return _digest(d)

    def v2_items(self, typ: str) -> list[Mapping[str, Any]]:
        data = (self.v2 or {}).get("data") or []
        return [x for x in data if isinstance(x, Mapping) and x.get("type") == typ]


def _read(p: Path) -> Any:
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else None


def load_source(d: Path) -> Source:
    v1 = _read(d / "v1_full.json")
    if not isinstance(v1, Mapping) or not isinstance(v1.get("config"), Mapping):
        raise StageRefused(f"{d}: no v1_full.json with a config")
    bid = str(v1["config"].get("bridgeid") or "").upper()
    if not re.fullmatch(r"[0-9A-F]{16}", bid):
        raise StageRefused(f"{d}: config.bridgeid {bid!r} is not a bridge id")
    ls = _read(d / "v1_scene_lightstates.json")
    if ls is not None and not isinstance(ls, Mapping):
        raise StageRefused(f"{d}: v1_scene_lightstates.json is not a scene id -> lightstates object")
    return Source(bid, str(v1["config"].get("name") or bid), v1, _read(d / "v2_all.json"), ls, str(d),
                  _scene_details(d / "v1_scene_details.json"))


def _scene_details(p: Path) -> Mapping[str, Any] | None:
    """The capture's per-scene detail file: `{scene id: GET /scenes/<id> body}` (a body carries `lightstates`).
    A list of bodies each carrying `id` is accepted too. An entry that is not a scene body (a Hue error reply,
    null) is kept as is: it gives no lightstates, so that scene still has no evidence. Any other shape refuses."""
    raw = _read(p)
    if raw is None:
        return None
    if isinstance(raw, list):
        out: dict[str, Any] = {}
        for x in raw:
            if not isinstance(x, Mapping) or not isinstance(x.get("id"), str) or x["id"] in out:
                raise StageRefused(f"{p}: a list entry without a unique string `id`")
            out[x["id"]] = x
        return out
    if not isinstance(raw, Mapping):
        raise StageRefused(f"{p}: not a scene id -> scene detail object")
    return raw


def _detail_lightstates(s: Source, rid: str) -> Mapping[str, Any] | None:
    body = (s.scene_details or {}).get(rid)
    ls = body.get("lightstates") if isinstance(body, Mapping) else None
    return ls if isinstance(ls, Mapping) and ls else None


SOURCE_FILES = ("v1_full.json", "v2_all.json", "v1_scene_lightstates.json", "v1_scene_details.json")


def _source_dirs(paths: Iterable[Path]) -> tuple[list[Path], list[Path]]:
    """(source dirs, manifest files) for the CLI's inputs."""
    dirs: list[Path] = []
    manifests: list[Path] = []
    for p in paths:
        if p.is_file():
            manifests.append(p)
            m = json.loads(p.read_text(encoding="utf-8"))
            dirs += [(p.parent / x) for x in m.get("sources") or []]
        else:
            dirs.append(p)
    return dirs, manifests


def input_files(paths: Iterable[Path]) -> list[Path]:
    """Every file the inputs name (manifests + each source dir's dump files), present or not."""
    dirs, manifests = _source_dirs(paths)
    return [*manifests, *(d / f for d in dirs for f in SOURCE_FILES)]


def _dup_bridges(sources: Sequence[Source]) -> None:
    dup = sorted(b for b, n in Counter(s.bridge_id for s in sources).items() if n > 1)
    if dup:
        raise StageRefused(f"the same bridge appears twice: {dup}")


def load_sources(paths: Iterable[Path]) -> list[Source]:
    """Source dirs, or a manifest JSON `{"sources": [dir, ...]}` (relative dirs resolve against the manifest)."""
    out = [load_source(d) for d in _source_dirs(paths)[0]]
    _dup_bridges(out)
    return out


# ---------------------------------------------------------------------------------------------------- helpers
def _digest(v: Any) -> str:
    return hashlib.sha256(json.dumps(v, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _natural(s: str) -> tuple[int, int, str]:
    return (0, int(s), "") if s.isdigit() else (1, 0, s)


def _ieee(uniqueid: Any) -> tuple[str, str, str] | None:
    """`00:17:88:01:0a:1b:2c:3d-0b` -> (`0x001788010a1b2c3d`, `0b`, ``); a sensor's `-02-0406` -> (.., `02`, `0406`)."""
    if not isinstance(uniqueid, str):
        return None
    head, _, rest = uniqueid.partition("-")
    h = head.replace(":", "").lower()
    if not re.fullmatch(r"[0-9a-f]{16}", h):
        return None
    ep, _, cluster = rest.partition("-")
    return f"0x{h}", ep, cluster


def _alias(bridge: str, user: Any) -> str:
    """A source bridge username (a credential) -> a stable opaque alias; the raw value is never stored."""
    # `:` keeps the alias off the journal's /api/<username> guard (a real username is refused there)
    return "src:" + hashlib.sha256(f"{bridge}:{user}".encode()).hexdigest()[:12]


_API = re.compile(r"^/api/([^/]+)")


def _redact_api(bridge: str, a: str) -> str:
    return _API.sub(lambda m: f"/api/{_alias(bridge, m.group(1))}", a, count=1)


def _bri(pct: Any) -> int:
    return max(1, min(254, round(float(pct) * 254 / 100)))


@dataclass
class Entry:
    bridge: str
    cls: str
    src_id: str
    name: str
    disposition: str
    engine_id: str | None
    status: Any = None
    reasons: list[str] = field(default_factory=list)
    gaps: list[str] = field(default_factory=list)
    stale: list[str] = field(default_factory=list)
    extra: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {"bridge": self.bridge, "cls": self.cls, "src_id": self.src_id, "name": self.name,
                             "disposition": self.disposition, "engine_id": self.engine_id}
        for k in ("status", "reasons", "gaps", "stale"):
            v = getattr(self, k)
            if v not in (None, []):
                d[k] = v
        d.update(self.extra)
        return d


@dataclass
class Plan:
    writes: dict[tuple[str, str], dict[str, Any]]  # (store class, id) -> body
    meta: dict[str, Any]
    ledger: list[Entry]
    idmap: dict[str, dict[str, dict[str, str]]]  # bridge -> v1 class -> src id -> engine id
    sources: list[dict[str, str]]

    @property
    def digest(self) -> str:
        return _digest({"writes": sorted([[c, i, b] for (c, i), b in self.writes.items()]), "meta": self.meta})

    @property
    def ledger_digest(self) -> str:
        return _digest({"sources": self.sources, "entries": [e.as_dict() for e in self.ledger]})

    def summary(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for cls in LEDGER_CLASSES:
            es = [e for e in self.ledger if e.cls == cls]
            out[cls] = {"entries": len(es), "synthesized": sum(1 for e in es if e.extra.get("synthesized")),
                        **{d: n for d, n in sorted(Counter(e.disposition for e in es).items())}}
        out["resourcelinks"]["preview"] = dict(sorted(Counter(
            str(e.extra.get("preview", "")).split(":", 1)[0] for e in self.ledger if e.cls == "resourcelinks").items()))
        out["resourcelinks"]["analysis"] = {
            m: {"method": desc, **dict(sorted(Counter(
                str((e.extra.get("analysis") or {}).get(m, "not_run")).split(":", 1)[0]
                for e in self.ledger if e.cls == "resourcelinks").items()))}
            for m, desc in ANALYSIS_METHODS.items()}
        out["bridges"] = {s["bridge_id"]: {c: len(_items(s, c)) for c in LEDGER_CLASSES} for s in self._counts}
        return out

    _counts: list[dict[str, Any]] = field(default_factory=list)

    def ledger_doc(self) -> dict[str, Any]:
        return {"digest": self.digest, "sources": self.sources, "summary": self.summary(),
                "entries": [e.as_dict() for e in self.ledger]}


def _items(count: Mapping[str, Any], cls: str) -> list[str]:
    return list(count["ids"].get(cls, []))


# ---------------------------------------------------------------------------------------------------- plan
class _Ctx:
    def __init__(self, sources: Sequence[Source]) -> None:
        self.sources = sorted(sources, key=lambda s: s.bridge_id)
        self.idmap: dict[str, dict[str, dict[str, str]]] = {s.bridge_id: {c: {} for c in V1_CLASSES}
                                                            for s in self.sources}
        self.exists: dict[str, dict[str, set[str]]] = {
            s.bridge_id: {c: {str(i) for i in (s.v1.get(c) or {})} for c in V1_CLASSES} for s in self.sources}
        self.counter: Counter[str] = Counter()

    def alloc(self, bridge: str, cls: str, src: str) -> str:
        self.counter[cls] += 1
        n = self.counter[cls]
        eid = f"sc{n:06d}" if cls == "scenes" else str(n)
        self.idmap[bridge][cls][src] = eid
        return eid

    def addr(self, bridge: str, a: str) -> tuple[str, str | None]:
        """A v1 path through `bridge`'s map: (rewritten, None), or (sentinel, stale ref) for a missing target."""
        m = _ADDR.match(a)
        if m is None:
            return a, None
        api, cls, rid, rest = m.group(1) or "", m.group(2), m.group(3), m.group(4) or ""
        eid = self.idmap[bridge][cls].get(rid)
        if eid is None:
            return f"{api}/{cls}/stale-{bridge}-{rid}{rest}", f"/{cls}/{rid}"
        return f"{api}/{cls}/{eid}{rest}", None

    def scene(self, bridge: str, sid: Any) -> tuple[str, str | None]:
        eid = self.idmap[bridge]["scenes"].get(str(sid))
        return (eid, None) if eid is not None else (f"stale-{bridge}-{sid}", f"/scenes/{sid}")


def _refs_group0(s: Source) -> bool:
    blob = json.dumps({k: s.v1.get(k) for k in ("rules", "schedules", "resourcelinks")})
    if re.search(r'/groups/0(/|")', blob):
        return True
    return any(isinstance(b, Mapping) and str(b.get("group")) == "0" for b in (s.v1.get("scenes") or {}).values())


def plan(sources: Sequence[Source], *, preview: bool = True) -> Plan:
    if not sources:
        raise StageRefused("no sources")
    _dup_bridges(sources)
    cx = _Ctx(sources)
    writes: dict[tuple[str, str], dict[str, Any]] = {}
    ledger: list[Entry] = []
    lightmap: dict[str, str] = {}
    sensormap: dict[str, str] = {}
    hardware: dict[str, dict[str, Any]] = {}
    v2idx: dict[str, dict[str, Mapping[str, Any]]] = {s.bridge_id: {str(x.get("id")): x for x in (s.v2 or {}).get(
        "data") or [] if isinstance(x, Mapping)} for s in cx.sources}

    # 1. ids, class by class (so a reference can always be resolved, whatever order the objects are read in)
    for cls in V1_CLASSES:
        for s in cx.sources:
            for rid in sorted((str(i) for i in (s.v1.get(cls) or {})), key=_natural):
                cx.alloc(s.bridge_id, cls, rid)
        if cls == "groups":
            for s in cx.sources:
                if _refs_group0(s) and "0" not in cx.idmap[s.bridge_id]["groups"]:
                    cx.alloc(s.bridge_id, "groups", "0")
                    cx.exists[s.bridge_id]["groups"].add("0")

    def prov(s: Source, cls: str, rid: str, **kw: Any) -> dict[str, Any]:
        return {"bridge": s.bridge_id, "cls": cls, "id": rid, **kw}

    # 2. lights: hardware identity (ieee + endpoint) -> the engine's lightmap
    for s in cx.sources:
        for rid, body in sorted((s.v1.get("lights") or {}).items(), key=lambda kv: _natural(str(kv[0]))):
            eid = cx.idmap[s.bridge_id]["lights"][str(rid)]
            b = copy.deepcopy(dict(body))
            e = Entry(s.bridge_id, "lights", str(rid), str(b.get("name", "")), "staged", eid)
            hw = _ieee(b.get("uniqueid"))
            if hw is None:
                e.disposition, e.reasons = "quarantined", ["no_hardware_identity"]
            elif hw[0] in lightmap:
                e.disposition, e.reasons = "quarantined", [f"hardware_collision:light {lightmap[hw[0]]}"]
            else:
                lightmap[hw[0]] = eid
                hardware[f"lights/{eid}"] = {"ieee": hw[0], "endpoint": hw[1], "modelid": b.get("modelid"),
                                             "type": b.get("type"), "bridge": s.bridge_id, "src": f"/lights/{rid}"}
                e.extra["ieee"] = hw[0]
            b["_import"] = prov(s, "lights", str(rid))
            if e.reasons:
                b["_import"]["quarantine"] = e.reasons
            writes[("lights", eid)] = b
            ledger.append(e)

    # 3. groups (+ a synthesized per-bridge group 0 where the bridge's resources name it)
    for s in cx.sources:
        groups = dict(s.v1.get("groups") or {})
        if "0" in cx.idmap[s.bridge_id]["groups"] and "0" not in groups:
            groups["0"] = {"name": f"All lights ({s.name})"[:32], "lights": sorted(s.v1.get("lights") or {}, key=_natural),
                           "type": "LightGroup", "class": "Other", "recycle": False,
                           "state": {"any_on": False, "all_on": False}, "action": {}, "_synth": True}
        for rid, body in sorted(groups.items(), key=lambda kv: _natural(str(kv[0]))):
            rid = str(rid)
            eid = cx.idmap[s.bridge_id]["groups"][rid]
            b = copy.deepcopy(dict(body))
            synth = bool(b.pop("_synth", False))
            e = Entry(s.bridge_id, "groups", rid, str(b.get("name", "")), "staged", eid)
            if synth:
                e.extra["synthesized"] = True
                e.reasons.append("bridge group 0 (all of this bridge's lights) as its own group")
            lights = []
            for lid in b.get("lights") or []:
                m = cx.idmap[s.bridge_id]["lights"].get(str(lid))
                if m is None:
                    e.stale.append(f"/lights/{lid}")
                else:
                    lights.append(m)
            b["lights"] = sorted(lights, key=int)
            if "sensors" in b:
                sens = []
                for sid in b.get("sensors") or []:
                    m = cx.idmap[s.bridge_id]["sensors"].get(str(sid))
                    if m is None:
                        e.stale.append(f"/sensors/{sid}")
                    else:
                        sens.append(m)
                b["sensors"] = sorted(sens, key=int)
            if b.get("type") == "Entertainment":
                e.gaps.append("entertainment_streaming")
            if isinstance(b.get("stream"), dict) and b["stream"].get("owner") is not None:
                b["stream"]["owner"] = _alias(s.bridge_id, b["stream"]["owner"])
            b["_import"] = prov(s, "groups", rid, **({"synthesized": True} if synth else {}))
            _settle(e, b)
            writes[("groups", eid)] = b
            ledger.append(e)
    writes[("groups", "0")] = {"name": "Group 0", "lights": sorted(lightmap.values(), key=int), "type": "LightGroup",
                               "class": "Other", "recycle": False, "state": {"any_on": False, "all_on": False},
                               "action": {}}

    # 4. sensors: memory (CLIP) as engine CLIP sensors; physical ones bound to their hardware for the engine's
    #    sensormap; kinds the engine has no adapter for are held inert
    for s in cx.sources:
        for rid, body in sorted((s.v1.get("sensors") or {}).items(), key=lambda kv: _natural(str(kv[0]))):
            rid = str(rid)
            eid = cx.idmap[s.bridge_id]["sensors"][rid]
            b = copy.deepcopy(dict(body))
            typ = str(b.get("type", ""))
            e = Entry(s.bridge_id, "sensors", rid, str(b.get("name", "")), "staged", eid, extra={"type": typ})
            owner = b.pop("owner", None)
            if typ.startswith("CLIP"):
                if typ not in CLIP_TYPES:
                    e.disposition, e.reasons = "staged_inert", [f"clip_type_unsupported:{typ}"]
            elif typ in _HW_KIND or typ in _INERT_HW:
                hw = _ieee(b.get("uniqueid"))
                kind = _HW_KIND.get(typ) or _INERT_HW[typ]
                if hw is None:
                    e.disposition, e.reasons = "quarantined", ["no_hardware_identity"]
                else:
                    key = f"{hw[0]}/{kind}"
                    model = str(b.get("modelid", ""))
                    e.extra.update({"ieee": hw[0], "modelid": model})
                    hardware[f"sensors/{eid}"] = {"ieee": hw[0], "endpoint": hw[1], "cluster": hw[2], "kind": kind,
                                                  "modelid": model, "type": typ, "bridge": s.bridge_id,
                                                  "src": f"/sensors/{rid}"}
                    if typ in _INERT_HW:
                        e.disposition, e.reasons = "staged_inert", [f"no_engine_adapter:{typ}"]
                    elif key in sensormap:
                        e.disposition, e.reasons = "quarantined", [f"hardware_collision:sensor {sensormap[key]}"]
                    else:
                        sensormap[key] = eid
                        if model not in _HW_SUPPORTED.get(kind, frozenset()):
                            e.disposition, e.reasons = "staged_inert", [f"no_engine_adapter:{typ}:{model}"]
            else:
                e.disposition, e.reasons = "staged_inert", [f"no_engine_adapter:{typ}"]
            if owner is not None and typ.startswith("CLIP"):  # the engine's write door enforces `_owner` (as rules)
                b["_owner"] = f"{_alias(s.bridge_id, owner)}@{s.bridge_id}"
            b["_import"] = prov(s, "sensors", rid, **({"owner": _alias(s.bridge_id, owner)} if owner is not None else {}))
            if e.disposition != "staged":
                b["_import"]["inert" if e.disposition == "staged_inert" else "quarantine"] = e.reasons
            writes[("sensors", eid)] = b
            ledger.append(e)
    inert_sensors = {(e.bridge, e.src_id): e.reasons[0] for e in ledger
                     if e.cls == "sensors" and e.disposition in ("staged_inert", "quarantined")}

    # 5. scenes: members, per-light states (v1 GET /scenes/<id>, else the v2 scene's actions), v2 palette/dynamics
    v2_scene_of: dict[tuple[str, str], Mapping[str, Any]] = {}
    for s in cx.sources:
        for x in s.v2_items("scene"):
            sm = re.fullmatch(r"/scenes/(.+)", str(x.get("id_v1") or ""))
            if sm:
                v2_scene_of[(s.bridge_id, sm.group(1))] = x
    quarantined_scenes: dict[tuple[str, str], str] = {}  # (bridge, src scene id) -> reasons
    n2v = 0
    for s in cx.sources:
        rid_light = {str(x.get("id")): str(x.get("id_v1", "")).removeprefix("/lights/") for x in s.v2_items("light")}
        for rid, body in sorted((s.v1.get("scenes") or {}).items(), key=lambda kv: _natural(str(kv[0]))):
            rid = str(rid)
            eid = cx.idmap[s.bridge_id]["scenes"][rid]
            b = copy.deepcopy(dict(body))
            e = Entry(s.bridge_id, "scenes", rid, str(b.get("name", "")), "staged", eid)
            owner = b.pop("owner", None)
            if owner is not None:
                owner = _alias(s.bridge_id, owner)
                b["_owner"] = f"{owner}@{s.bridge_id}"
            lights = []
            for lid in b.get("lights") or []:
                m = cx.idmap[s.bridge_id]["lights"].get(str(lid))
                if m is None:
                    e.stale.append(f"/lights/{lid}")
                else:
                    lights.append(m)
            b["lights"] = lights
            if "group" in b:
                g = cx.idmap[s.bridge_id]["groups"].get(str(b["group"]))
                if g is None:
                    e.stale.append(f"/groups/{b['group']}")
                    b["group"] = f"stale-{s.bridge_id}-{b['group']}"
                else:
                    b["group"] = g
            src_ls = (s.scene_lightstates or {}).get(rid)
            src_ls = src_ls if isinstance(src_ls, Mapping) and src_ls else None
            det_ls = _detail_lightstates(s, rid)
            v2s = v2_scene_of.get((s.bridge_id, rid))
            states: dict[str, dict[str, Any]] = {}
            disagree = None
            if src_ls is not None and det_ls is not None and _digest(dict(src_ls)) != _digest(dict(det_ls)):
                # two captures of one scene disagree: neither is trusted to run; both are held for recovery
                disagree = {"v1_scene_lightstates": dict(src_ls), "v1_scene_details": dict(det_ls)}
            if src_ls is not None or det_ls is not None:
                origin = ("v1,v1_scene_details" if src_ls is not None and det_ls is not None and disagree is None
                          else "v1" if src_ls is not None and det_ls is None else
                          "v1_scene_details" if src_ls is None else "v1_disagree")
                for lid, st in (src_ls if src_ls is not None else det_ls or {}).items():
                    m = cx.idmap[s.bridge_id]["lights"].get(str(lid))
                    if m is None:
                        e.stale.append(f"/lights/{lid}")
                    else:
                        states[m] = dict(st)  # a saved per-light transitiontime is kept: recall sends it
            elif v2s is not None and v2s.get("actions"):
                origin = "v2"
                for act in v2s.get("actions") or []:
                    lid = rid_light.get(str((act.get("target") or {}).get("rid")))
                    m = cx.idmap[s.bridge_id]["lights"].get(str(lid)) if lid else None
                    if m is None:
                        e.stale.append(f"v2 light {(act.get('target') or {}).get('rid')}")
                        continue
                    states[m] = _v2_state(act.get("action") or {})
            else:
                origin = "none"
            e.extra["lightstates_from"] = origin
            if origin == "none" and lights:
                e.disposition, e.reasons = "quarantined", ["no_lightstate_source"]
            if disagree is not None:
                e.disposition, e.reasons = "quarantined", ["lightstate_sources_disagree"]
            if v2s is not None:
                b["_v2"] = {k: v2s.get(k) for k in ("id", "palette", "speed", "auto_dynamic", "recall", "metadata")
                            if k in v2s}
                b["_v2"]["actions"] = [a for a in v2s.get("actions") or []
                                       if set((a.get("action") or {})) - {"on", "dimming", "color", "color_temperature"}]
                pal = v2s.get("palette") or {}
                if any(pal.get(k) for k in ("color", "dimming", "color_temperature", "effects", "effects_v2")):
                    e.gaps.append("v2_palette_not_rendered")
                if v2s.get("auto_dynamic"):
                    e.gaps.append("v2_auto_dynamic")
                if b["_v2"]["actions"]:
                    e.gaps.append("v2_action_fields:" + ",".join(sorted({k for a in b["_v2"]["actions"]
                                                                          for k in a.get("action") or {}} -
                                                                         {"on", "dimming", "color",
                                                                          "color_temperature"})))
            b["_import"] = prov(s, "scenes", rid, lightstates_from=origin,
                                **({"owner": owner} if owner is not None else {}),
                                **({"lightstate_candidates": disagree} if disagree is not None else {}))
            _settle(e, b)
            ordered = dict(sorted(states.items(), key=lambda kv: int(kv[0])))
            if e.disposition == "quarantined":  # quarantine is inert: a recall changes no light
                quarantined_scenes[(s.bridge_id, rid)] = ",".join(e.reasons)
                b["_import"].setdefault("quarantine", list(e.reasons))  # replay refuses to credit its recall
                if ordered:
                    b["_import"]["held_lightstates"], ordered = ordered, {}
            writes[("scenes", eid)] = b
            writes[("_lightstates", eid)] = ordered
            ledger.append(e)
        for x in s.v2_items("scene"):
            sm = re.fullmatch(r"/scenes/(.+)", str(x.get("id_v1") or ""))
            target = cx.idmap[s.bridge_id]["scenes"].get(sm.group(1)) if sm else None
            name = str((x.get("metadata") or {}).get("name", ""))
            if target is None:  # no v1 scene to fold into: the raw v2 scene is held as inert data
                n2v += 1
                eid2 = f"v2s{n2v:04d}"
                body = copy.deepcopy(dict(x))
                refs, _st = _v2_refs(cx, s, v2idx[s.bridge_id], body)
                body["_import"] = prov(s, "v2_scenes", str(x.get("id")), refs=refs, quarantine=["no_v1_scene"])
                writes[("_v2_scenes", eid2)] = body
                ledger.append(Entry(s.bridge_id, "v2_scenes", str(x.get("id")), name, "quarantined", eid2,
                                    reasons=["no_v1_scene"]))
            else:
                ledger.append(Entry(s.bridge_id, "v2_scenes", str(x.get("id")), name, "merged", target))

    # 6. rules: every address through the bridge's map; owner namespaced; status kept
    for s in cx.sources:
        for rid, body in sorted((s.v1.get("rules") or {}).items(), key=lambda kv: _natural(str(kv[0]))):
            rid = str(rid)
            eid = cx.idmap[s.bridge_id]["rules"][rid]
            b = copy.deepcopy(dict(body))
            e = Entry(s.bridge_id, "rules", rid, str(b.get("name", "")), "staged", eid, status=b.get("status"))
            owner = b.pop("owner", None)
            if owner is not None:
                owner = _alias(s.bridge_id, owner)
                b["_owner"] = f"{owner}@{s.bridge_id}"
            deps: set[str] = set()
            for c in b.get("conditions") or []:
                src = _ADDR.match(str(c.get("address", "")))
                if src and src.group(2) == "sensors" and (s.bridge_id, src.group(3)) in inert_sensors:
                    e.gaps.append(f"trigger_inert:/sensors/{src.group(3)}:{inert_sensors[(s.bridge_id, src.group(3))]}")
                a, st = cx.addr(s.bridge_id, str(c.get("address", "")))
                c["address"] = a
                if st:
                    e.stale.append(st)
                if c.get("operator") not in OPERATORS:
                    e.gaps.append(f"operator:{c.get('operator')}")
                am = _ADDR.match(a)
                if am:
                    deps.add(f"/{am.group(2)}/{am.group(3)}")
            for act in b.get("actions") or []:
                a, st = cx.addr(s.bridge_id, str(act.get("address", "")))
                act["address"] = a
                if st:
                    e.stale.append(st)
                body2 = act.get("body")
                if isinstance(body2, dict) and "scene" in body2:
                    orig = str(body2["scene"])
                    sc, st2 = cx.scene(s.bridge_id, orig)
                    body2["scene"] = sc
                    if st2:
                        e.stale.append(st2)
                    elif (s.bridge_id, orig) in quarantined_scenes:
                        e.gaps.append(f"recalls_quarantined_scene:{sc}:{quarantined_scenes[(s.bridge_id, orig)]}")
                    deps.add(f"/scenes/{sc}")
                am = _ADDR.match(a)
                if am:
                    deps.add(f"/{am.group(2)}/{am.group(3)}")
                    if am.group(2) == "schedules":
                        e.gaps.append(f"action_schedule:{a}")
                if str(act.get("method") or "PUT") not in ("PUT", "POST", "DELETE"):
                    e.gaps.append(f"action_method:{act.get('method')}")
            if e.stale and b.get("status") == "enabled":
                b["status"] = "quarantined"
            b["_import"] = prov(s, "rules", rid, source_status=e.status,
                                **({"owner": owner} if owner is not None else {}))
            e.extra["depends"] = sorted(deps)
            e.gaps = sorted(set(e.gaps))
            _settle(e, b)
            writes[("rules", eid)] = b
            ledger.append(e)

    # 7. schedules: held as data (the engine has no scheduler); command rewritten; status kept
    for s in cx.sources:
        for rid, body in sorted((s.v1.get("schedules") or {}).items(), key=lambda kv: _natural(str(kv[0]))):
            rid = str(rid)
            eid = cx.idmap[s.bridge_id]["schedules"][rid]
            b = copy.deepcopy(dict(body))
            e = Entry(s.bridge_id, "schedules", rid, str(b.get("name", "")), "staged_inert", eid,
                      status=b.get("status"), reasons=["engine_has_no_scheduler"])
            cmd = b.get("command")
            if isinstance(cmd, dict):
                a, st = cx.addr(s.bridge_id, str(cmd.get("address", "")))
                cmd["address"] = _redact_api(s.bridge_id, a)
                if st:
                    e.stale.append(st)
                if isinstance(cmd.get("body"), dict) and "scene" in cmd["body"]:
                    cmd["body"]["scene"], st2 = cx.scene(s.bridge_id, cmd["body"]["scene"])
                    if st2:
                        e.stale.append(st2)
            b["_import"] = prov(s, "schedules", rid)
            _settle(e, b)
            writes[("schedules", eid)] = b
            ledger.append(e)

    # 8. resourcelinks: links through the map (stale links set aside on the bundle), the preview verdict attached
    previews = _previews(cx.sources) if preview else {}
    direct = _direct_decompile(cx.sources) if preview else {}
    for s in cx.sources:
        for rid, body in sorted((s.v1.get("resourcelinks") or {}).items(), key=lambda kv: _natural(str(kv[0]))):
            rid = str(rid)
            eid = cx.idmap[s.bridge_id]["resourcelinks"][rid]
            b = copy.deepcopy(dict(body))
            e = Entry(s.bridge_id, "resourcelinks", rid, str(b.get("name", "")), "staged", eid,
                      extra={"classid": b.get("classid"), "preview": previews.get((s.bridge_id, rid), "not_a_cluster")
                             if preview else "not_run"})
            e.extra["analysis"] = {  # two methods, each labelled; neither replaces the other (ANALYSIS_METHODS)
                "cluster_preview": e.extra["preview"],
                "direct_decompile": direct.get((s.bridge_id, rid), "not_run")}
            owner = b.pop("owner", None)
            if owner is not None:
                owner = _alias(s.bridge_id, owner)
                b["_owner"] = f"{owner}@{s.bridge_id}"
            links = []
            for ln in b.get("links") or []:
                a, st = cx.addr(s.bridge_id, str(ln))
                if st:
                    e.stale.append(st)
                else:
                    links.append(a)
            b["links"] = links
            b["_import"] = prov(s, "resourcelinks", rid, **({"owner": owner} if owner is not None else {}))
            if e.stale:
                b["_import"]["stale_links"] = list(e.stale)
            _settle(e, b)
            writes[("resourcelinks", eid)] = b
            ledger.append(e)

    # 9. v2 behaviours and smart scenes: data only, their v2 targets resolved where they name a v1 resource
    n2: Counter[str] = Counter()
    for cls, typ in (("behaviors", "behavior_instance"), ("smart_scenes", "smart_scene")):
        for s in cx.sources:
            for x in sorted(s.v2_items(typ), key=lambda x: str(x.get("id"))):
                n2[cls] += 1
                eid = f"{'bh' if cls == 'behaviors' else 'ss'}{n2[cls]:04d}"
                body = copy.deepcopy(dict(x))
                refs, stale = _v2_refs(cx, s, v2idx[s.bridge_id], body)
                e = Entry(s.bridge_id, cls, str(x.get("id")), str((x.get("metadata") or {}).get("name", "")),
                          "staged_inert", eid, status={"enabled": x.get("enabled")} if "enabled" in x else None,
                          reasons=["engine_has_no_v2_runtime"], stale=stale)
                body["_import"] = prov(s, cls, str(x.get("id")), refs=refs)
                _settle(e, body)
                writes[(STORE_V2[cls], eid)] = body
                ledger.append(e)

    meta: dict[str, Any] = {"lightmap": dict(sorted(lightmap.items())), "sensormap": dict(sorted(sensormap.items())),
                            "import:hardware": dict(sorted(hardware.items()))}
    for cls in V1_CLASSES:
        n = cx.counter[cls]
        if n:
            meta[f"ctr:{cls}"] = n
    p = Plan(writes, meta, ledger, cx.idmap,
             [{"bridge_id": s.bridge_id, "name": s.name, "digest": s.digest, "origin": s.origin} for s in cx.sources])
    p._counts = [{"bridge_id": s.bridge_id, "ids": _source_ids(s)} for s in cx.sources]
    _check_accounted(p, cx.sources)
    _check_capacity(p)
    return p


def _settle(e: Entry, b: dict[str, Any]) -> None:
    """Disposition from stale refs and gaps (quarantine wins), recorded on the stored body too."""
    if e.stale:
        e.stale = sorted(set(e.stale))
        e.disposition = "quarantined"
        e.reasons = sorted(set(e.reasons) | {"stale_reference"})
        b.setdefault("_import", {})["quarantine"] = list(e.stale)
    elif e.disposition == "staged" and e.gaps:
        e.disposition = "staged_gaps"
    if e.gaps:
        b.setdefault("_import", {})["gaps"] = list(e.gaps)


def _v2_state(a: Mapping[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if isinstance(a.get("on"), Mapping) and "on" in a["on"]:
        out["on"] = bool(a["on"]["on"])
    if isinstance(a.get("dimming"), Mapping) and "brightness" in a["dimming"]:
        out["bri"] = _bri(a["dimming"]["brightness"])
    c = a.get("color")
    if isinstance(c, Mapping) and isinstance(c.get("xy"), Mapping):
        out["xy"] = [round(float(c["xy"]["x"]), 4), round(float(c["xy"]["y"]), 4)]
    ct = a.get("color_temperature")
    if isinstance(ct, Mapping) and isinstance(ct.get("mirek"), (int, float)) and "xy" not in out:
        out["ct"] = int(ct["mirek"])
    return out


_V2_V1 = {"light": "lights", "room": "groups", "zone": "groups", "grouped_light": "groups", "scene": "scenes",
          "motion": "sensors", "button": "sensors", "light_level": "sensors", "temperature": "sensors"}


def _v2_refs(cx: _Ctx, s: Source, idx: Mapping[str, Mapping[str, Any]], body: Any) -> tuple[dict[str, str], list[str]]:
    """Every `{rid, rtype}` in a v2 body -> the engine address of the v1 resource behind it (where there is one)."""
    refs: dict[str, str] = {}
    stale: list[str] = []

    def walk(v: Any) -> None:
        if isinstance(v, Mapping):
            if "rid" in v and "rtype" in v:
                rid, rtype = str(v["rid"]), str(v["rtype"])
                tgt = idx.get(rid)
                if tgt is None:
                    if rtype in _V2_V1 or rtype in ("device", "entertainment_configuration"):
                        stale.append(f"v2 {rtype} {rid}")
                    return
                v1 = str(tgt.get("id_v1") or "")
                if rtype in ("room", "zone"):  # the room's grouped_light carries the v1 group id
                    for svc in tgt.get("services") or []:
                        gl = idx.get(str(svc.get("rid"))) if isinstance(svc, Mapping) else None
                        if gl is not None and gl.get("id_v1"):
                            v1 = str(gl["id_v1"])
                a, st = cx.addr(s.bridge_id, v1) if v1 else ("", None)
                if v1 and st is None:
                    refs[rid] = a
                elif st:
                    stale.append(st)
                return
            for x in v.values():
                walk(x)
        elif isinstance(v, list):
            for x in v:
                walk(x)

    walk({k: v for k, v in dict(body).items() if k not in ("id", "id_v1", "owner")})
    return dict(sorted(refs.items())), sorted(set(stale))


def _source_ids(s: Source) -> dict[str, list[str]]:
    out = {c: sorted(str(i) for i in (s.v1.get(c) or {})) for c in V1_CLASSES}
    for cls, typ in V2_CLASSES.items():
        out[cls] = sorted(str(x.get("id")) for x in s.v2_items(typ))
    return out


def _check_accounted(p: Plan, sources: Sequence[Source]) -> None:
    """No silent drop: every source id has exactly one ledger entry, and nothing else does."""
    have = Counter((e.bridge, e.cls, e.src_id) for e in p.ledger if not e.extra.get("synthesized"))
    want = Counter((s.bridge_id, c, i) for s in sources for c, ids in _source_ids(s).items() for i in ids)
    missing, extra = sorted(want - have), sorted(have - want)
    if missing or extra:
        raise StageRefused(f"accounting: missing {missing[:5]} ({len(missing)}), unexpected {extra[:5]} ({len(extra)})")
    bad = [e for e in p.ledger if e.disposition not in DISPOSITIONS]
    if bad:
        raise StageRefused(f"accounting: unknown disposition {bad[0].disposition}")


def _check_capacity(p: Plan) -> None:
    n = Counter(c for c, _ in p.writes)
    n["conditions"] = sum(len(b.get("conditions") or []) for (c, _), b in p.writes.items() if c == "rules")
    n["actions"] = sum(len(b.get("actions") or []) for (c, _), b in p.writes.items() if c == "rules")
    over = {k: (n[k], lim) for k, lim in LIMITS.items() if n[k] > lim}
    if over:
        raise StageRefused(f"capacity: the engine holds fewer than the sources carry: {over}")


ANALYSIS_METHODS = {
    "cluster_preview": "cluster.clusters() keeps iConnectHue bundles only (classid 10011, `Resources of `); each is "
                       "run through cluster.propose(). Every other link is skipped as not_a_cluster.",
    "direct_decompile": "decompile.decompile() run directly on EVERY resourcelink, with only the rules and sensors "
                        "the link itself lists; no cluster filter, no owner or closure step.",
}


def _direct_decompile(sources: Sequence[Source]) -> dict[tuple[str, str], str]:
    """Per resourcelink: `decompiled` or `refused:<construct>` from decompile() on the link's own rules + sensors."""
    from hue_bridge_ui.importer.decompile import ImportUnsupported, decompile

    out: dict[tuple[str, str], str] = {}
    for s in sources:
        rules = s.v1.get("rules") or {}
        sensors = s.v1.get("sensors") or {}
        for rid, b in (s.v1.get("resourcelinks") or {}).items():
            lr: dict[str, Any] = {}
            ls: dict[str, Any] = {}
            for ln in (b or {}).get("links") or []:
                m = re.fullmatch(r"/(rules|sensors)/([^/]+)", str(ln))
                if m and m.group(1) == "rules" and m.group(2) in rules:
                    lr[m.group(2)] = rules[m.group(2)]
                elif m and m.group(1) == "sensors" and m.group(2) in sensors:
                    ls[m.group(2)] = sensors[m.group(2)]
            try:
                decompile(lr, ls, automation_id=f"dd-{rid}", name=str((b or {}).get("name", "")))
                v = "decompiled"
            except ImportUnsupported as ex:
                v = f"refused:{ex.construct}"
            except Exception as ex:  # noqa: BLE001 - recorded per link, never fatal to staging
                v = f"error:{type(ex).__name__}"
            out[(s.bridge_id, str(rid))] = v
    return out


def _previews(sources: Sequence[Source]) -> dict[tuple[str, str], str]:
    """The existing importer's verdict per iConnectHue bundle (`refused:<construct>`, `capacity`, `diffed`...)."""
    from hue_bridge_ui.backend import BridgeView
    from hue_bridge_ui.core.address import Class, Resource
    from hue_bridge_ui.importer.cluster import ImportCapacity, clusters, propose
    from hue_bridge_ui.importer.decompile import ImportUnsupported

    out: dict[tuple[str, str], str] = {}
    for s in sources:
        d = s.v1
        res = {(c, str(i)): Resource(c, str(i), b) for c in (Class.lights, Class.groups, Class.scenes, Class.rules,
                                                             Class.schedules, Class.sensors, Class.resourcelinks)
               for i, b in (d.get(c.value) or {}).items()}
        res[(Class.config, "")] = Resource(Class.config, "", dict(d["config"]))
        caps = {"rules": {"available": 250, "conditions": {"available": 9999}, "actions": {"available": 9999}},
                "sensors": {"available": 250 - len(d.get("sensors") or {})},
                "resourcelinks": {"available": 64 - len(d.get("resourcelinks") or {})}}
        view = BridgeView(s.bridge_id, res, caps, frozenset())
        try:
            found = clusters(view)
        except Exception as ex:  # noqa: BLE001 - a preview failure is recorded per bridge, never fatal to staging
            for rid in d.get("resourcelinks") or {}:
                out[(s.bridge_id, str(rid))] = f"preview_error:{type(ex).__name__}"
            continue
        for c in found:
            try:
                pr = propose(view, c, reserve=0)
                v = "diffed" if pr.diffed else f"not_diffed:{len(pr.diff.divergent)}"
            except ImportUnsupported as ex:
                v = f"refused:{ex.construct}"
            except ImportCapacity as ex:
                v = f"capacity:{ex.slots_to_free}"
            except Exception as ex:  # noqa: BLE001
                v = f"preview_error:{type(ex).__name__}"
            out[(s.bridge_id, c.bundle)] = v
    return out


# ---------------------------------------------------------------------------------------------------- execute
def _snapshot(st: Store) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    return ({c: copy.deepcopy(v) for c, v in st.res.items() if v}, copy.deepcopy(st.meta))


def stage(state_dir: Path, sources: Sequence[Source] | Plan, *,
          fault: Callable[[int], None] | None = None) -> dict[str, Any]:
    """Write the plan into the isolated store at `state_dir` as ONE journaled transaction. A rerun of the same plan
    writes nothing (`already_staged`, with any drift since the stage listed, never overwritten); a different plan
    on a staged store refuses (roll back first); a store holding anything else refuses (not isolated)."""
    p = sources if isinstance(sources, Plan) else plan(sources)
    st = Store(state_dir)
    try:
        cur = st.meta.get(IMPORT_META)
        if isinstance(cur, Mapping):
            if cur.get("digest") != p.digest:
                raise StageRefused(f"{state_dir} holds import {str(cur.get('digest'))[:12]}; roll it back first")
            drift = _drift(st, p)
            if cur.get("ledger_digest") != p.ledger_digest:  # same writes, different audit (e.g. preview mode)
                drift.append(f"ledger: differs from the staged import's ({str(cur.get('ledger_digest'))[:12]}); "
                             "only the staged ledger is ever exported")
            return {"status": "already_staged", "digest": p.digest, "head": list(st.head), "drift": drift,
                    "ledger": p.ledger_doc(), "ledger_digest": cur.get("ledger_digest")}
        occupied = sorted(f"{c}/{i}" for c, v in st.res.items() for i in v if not (c == "groups" and i == "0"))
        if occupied or any(not k.startswith("ctr:") for k in st.meta):
            raise StageRefused(f"{state_dir} is not an isolated engine store (holds {occupied[:3]} "
                               f"{sorted(st.meta)[:3]}); staging writes only into an empty one")
        pre_res, pre_meta = _snapshot(st)
        written = sorted([c, i] for c, i in p.writes)
        with st.txn() as t:
            for n, ((cls, rid), body) in enumerate(sorted(p.writes.items())):
                if fault is not None:
                    fault(n)
                t.write(cls, rid, copy.deepcopy(body))
            for k, v in sorted(p.meta.items()):
                t.meta(k, v)
            t.meta(IMPORT_META, {"digest": p.digest, "ledger_digest": p.ledger_digest, "sources": p.sources,
                                 "written": written,
                                 "pre": {"res": pre_res, "meta": pre_meta}, "summary": p.summary()})
        drift = _drift(st, p)
        if drift:
            raise StageRefused(f"read-back differs from the plan after commit: {drift[:5]}")
        return {"status": "staged", "digest": p.digest, "head": list(st.head), "drift": [], "ledger": p.ledger_doc(),
                "ledger_digest": p.ledger_digest}
    finally:
        st.close()


def _drift(st: Store, p: Plan) -> list[str]:
    out = [f"{c}/{i}" for (c, i), b in sorted(p.writes.items()) if st.res.get(c, {}).get(i) != b]
    out += sorted(f"{c}/{i} (added)" for c, v in st.res.items() for i in v if (c, i) not in p.writes)
    out += [f"meta:{k}" for k, v in sorted(p.meta.items()) if st.meta.get(k) != v]
    return out


def rollback(state_dir: Path) -> dict[str, Any]:
    """One compensating transaction: every resource the import wrote is removed and the meta returns to its
    pre-image (runtime meta the engine added since goes too). Anything created after the stage by someone else is
    kept and listed, never removed implicitly."""
    st = Store(state_dir)
    try:
        cur = st.meta.get(IMPORT_META)
        if not isinstance(cur, Mapping):
            return {"status": "nothing_to_roll_back", "head": list(st.head)}
        pre = cur.get("pre") or {}
        pre_res: Mapping[str, Mapping[str, Any]] = pre.get("res") or {}
        pre_meta: Mapping[str, Any] = pre.get("meta") or {}
        written = {(str(c), str(i)) for c, i in cur.get("written") or []}
        kept_cls = {c for c, v in st.res.items() for i in v if (c, i) not in written and i not in (pre_res.get(c) or {})}
        hold = {f"ctr:{c}": st.meta[f"ctr:{c}"] for c in kept_cls if f"ctr:{c}" in st.meta}  # ids stay unreused
        kept_ids = {c: {i for i in v if (c, i) not in written and i not in (pre_res.get(c) or {})}
                    for c, v in st.res.items()}
        bindings = {k: dict(pre_meta.get(k) or {}) | {hw: i for hw, i in dict(st.meta.get(k) or {}).items()
                                                       if str(i) in kept_ids.get(c, set())}
                    for k, c in (("lightmap", "lights"), ("sensormap", "sensors"))}  # a kept light keeps its hardware
        with st.txn() as t:
            for cls, rid in sorted(written):
                if rid in (pre_res.get(cls) or {}):
                    t.write(cls, rid, copy.deepcopy(dict(pre_res[cls][rid])))
                else:
                    t.remove(cls, rid)
            for k in sorted(set(st.meta) - set(pre_meta)):
                t.meta(k, None)
            for k, v in sorted(pre_meta.items()):
                t.meta(k, copy.deepcopy(v))
            for k, v in sorted(hold.items()):
                t.meta(k, max(int(v), int(pre_meta.get(k, 0) or 0)))
            for k, v in sorted(bindings.items()):
                if v != dict(pre_meta.get(k) or {}):
                    t.meta(k, v)
        kept = sorted(f"{c}/{i}" for c, v in st.res.items() for i in v
                      if (c, i) not in written and i not in (pre_res.get(c) or {}))
        res, meta = _snapshot(st)
        restored = {c: v for c, v in res.items() if c not in {x.split("/")[0] for x in kept}} == dict(pre_res) and \
            meta == dict(pre_meta)
        return {"status": "rolled_back", "digest": cur.get("digest"), "head": list(st.head), "kept": kept,
                "pre_image_restored": restored and not kept}
    finally:
        st.close()


# ---------------------------------------------------------------------------------------------------- CLI
def _ledger_digest_of(doc: Any) -> str | None:
    """The `Plan.ledger_digest` a ledger document carries (None: not a ledger)."""
    if not isinstance(doc, Mapping) or not isinstance(doc.get("entries"), list) or "sources" not in doc:
        return None
    return _digest({"sources": doc["sources"], "entries": doc["entries"]})


def _ledger_file_digest(path: Path) -> str | None:
    try:
        if path.is_symlink() or not path.is_file():
            return None
        return _ledger_digest_of(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return None


def _files_under(d: Path) -> list[Path]:
    return [Path(r) / f for r, _, fs in os.walk(d) for f in fs] if d.is_dir() else []


def check_ledger_path(led: Path, inputs: Iterable[Path], state: Path | None) -> None:
    """Refuse a ledger destination that is a link, a directory, an input file, or a store file. Inside the store
    only the canonical `<state>/import-ledger.json` is allowed (checked on the RESOLVED parent, never the name)."""
    for x in (led, *([state / LEDGER_FILE] if state is not None else [])):
        if x.is_symlink():
            raise StageRefused(f"ledger destination {x} is a symlink; the ledger is never written through a link")
    if led.exists() and not led.is_file():
        raise StageRefused(f"--ledger {led} exists and is not a regular file")
    real = led.parent.resolve() / led.name
    others = list(inputs)
    if state is not None:
        sreal = state.resolve()
        canonical = sreal / LEDGER_FILE
        if real.is_relative_to(sreal) and real != canonical:
            raise StageRefused(f"--ledger {led} is inside the store {state}; only {LEDGER_FILE} at its root is allowed")
        others += [f for f in _files_under(state) if f.resolve() != canonical]
    for f in others:
        if f.exists() and (real == f.resolve() or (led.exists() and os.path.samefile(led, f))):
            raise StageRefused(f"--ledger {led} is (or links to) {f}, one of the input files or store files")


def _write_atomic(path: Path, text: str) -> None:
    """Temp file in the destination dir, fsync, rename over the destination: a reader sees the old file or the new
    one, and a link at the destination is replaced, never followed."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".import-ledger.", suffix=".tmp")
    try:
        mask = os.umask(0)
        os.umask(mask)
        os.fchmod(fd, 0o666 & ~mask)  # the mode a plain write would give, not mkstemp's 0600
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def export_ledger(led: Path, out: Mapping[str, Any], state: Path | None) -> tuple[bool, str]:
    """(the file at `led` now holds the ledger of what the store holds, what happened). `staged`/`planned` write
    it. `already_staged` writes a MISSING file when its ledger is the staged one (or copies the staged ledger from
    the store), keeps an existing file that already holds it, and never overwrites a different one."""
    text = json.dumps(out["ledger"], indent=1, sort_keys=True)
    if out["status"] != "already_staged":
        if state is not None and led != state / LEDGER_FILE:
            _write_atomic(state / LEDGER_FILE, text)  # the store keeps its own copy: a later rerun can export it
        _write_atomic(led, text)
        return True, "written"
    staged = out.get("ledger_digest")
    if led.exists():
        if staged is not None and _ledger_file_digest(led) == staged:
            return True, "unchanged: already holds the staged ledger"
        return False, "kept_existing: the file holds a different ledger than the staged import's; not overwritten"
    if staged is not None and _ledger_digest_of(out["ledger"]) == staged:
        _write_atomic(led, text)
        return True, "written"
    canonical = state / LEDGER_FILE if state is not None else None
    if canonical is not None and canonical != led and _ledger_file_digest(canonical) == staged:
        _write_atomic(led, canonical.read_text(encoding="utf-8"))
        return True, f"written: copied from the staged {canonical}"
    return False, "not_written: this run's ledger differs from the staged import's and no staged copy was found"


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m hue_bridge_ui.importer.stage", description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("plan", "stage"):
        sp = sub.add_parser(name)
        sp.add_argument("sources", nargs="+", type=Path, help="source dirs (v1_full.json ...) or a manifest JSON")
        sp.add_argument("--ledger", type=Path, help="write the full ledger here (default: <state>/import-ledger.json)")
        sp.add_argument("--no-preview", action="store_true", help="skip the per-bundle importer preview")
        if name == "stage":
            sp.add_argument("--state", type=Path, required=True, help="an EMPTY engine state dir (isolated)")
    rb = sub.add_parser("rollback")
    rb.add_argument("--state", type=Path, required=True)
    a = ap.parse_args(argv)
    try:
        if a.cmd == "rollback":
            print(json.dumps(rollback(a.state), indent=1))
            return 0
        state = a.state if a.cmd == "stage" else None
        led = a.ledger or (a.state / LEDGER_FILE if a.cmd == "stage" else None)
        if led is not None:
            check_ledger_path(led, input_files(a.sources), state)
        p = plan(load_sources(a.sources), preview=not a.no_preview)
        out: dict[str, Any] = {"status": "planned", "digest": p.digest, "ledger": p.ledger_doc()} \
            if a.cmd == "plan" else stage(a.state, p)
        ok, how = export_ledger(led, out, state) if led is not None else (True, "not_requested")
        print(json.dumps({k: v for k, v in out.items() if k not in ("ledger", "ledger_digest")} |
                         {"summary": out["ledger"]["summary"], "ledger_file": str(led) if led and ok else None,
                          "ledger_export": how}, indent=1))
        if not ok:
            print(f"LEDGER NOT EXPORTED: {led}: {how}", file=sys.stderr)
            return 3
        return 0
    except StageRefused as e:
        print(f"REFUSED: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
