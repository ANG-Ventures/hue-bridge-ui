"""The official Hue app's CLIP v2 surface over the engine: read projections, and switch behaviour.

The app (6.x) programs an accessory as a `behavior_instance` on the bridge-provided "Hue Accessories" script
(real-bridge readback: tests/fixtures/house-a/*/v2_all.json). This adapter does NOT add a second
executor: every instance is compiled into ordinary v1 rules owned by the caller's key, written through the
engine's one write door (`Engine.apply_v1_write`), and run by the engine's own evaluator. The instance body and
the ids of the rules it owns persist in store meta (`v2_behavior_instances`), so they survive a restart with the
rules.

Projections are derived, never stored: every v2 id is a uuid5 of (bridge id, v1 address), so it is stable across
restarts. The key is the v1 username, sent as `hue-application-key`, exactly as on a bridge.

What is refused, and how: a configuration shape this adapter cannot compile into rules (scene cycles, unknown
actions, a button or device it does not serve) is a 400 naming the key; nothing is written. Creating rooms, zones,
scenes or any other v2 resource is a 405. Those are the boundaries a session with the official Hue app recorded.
"""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Iterator, Mapping
from typing import Any

from hue_bridge_ui.engine.core import API_VERSION, Engine, Principal, V1Error
from hue_bridge_ui.engine.devices import SWITCH_MODELS

__all__ = ["SCRIPT_ACCESSORIES", "eventstream", "handle_v2", "resources"]

_NS = uuid.UUID("5d0c6a0e-7a43-4c39-9f0b-2b7a0e1f3c11")  # Hue Bridge UI engine v2 id namespace (any fixed uuid)
SCRIPT_ACCESSORIES = "67d9395b-4403-42cc-b5f0-740b699d67c6"  # "Hue Accessories", same id on every real bridge
_SCRIPTS = [{"id": SCRIPT_ACCESSORIES, "type": "behavior_script", "description": "Generic switches script",
             "configuration_schema": {"$ref": "config.json#"}, "trigger_schema": {},
             "state_schema": {"$ref": "state.json#"}, "version": "0.0.1",
             "metadata": {"name": "Hue Accessories", "category": "accessory"}, "supported_features": []}]
META = "v2_behavior_instances"
_GESTURE_CODE = {"on_initial_press": 0, "on_long_press": 1, "on_repeat": 1, "on_short_release": 2,
                 "on_long_release": 3}
_Z2M_TO_V2 = {"press": "initial_press", "hold": "repeat", "press_release": "short_release",
              "hold_release": "long_release"}
DIM_STEP = 30  # bri_inc per repeat event (RWL022 hold repeats about every 0.8 s)
_RW = frozenset({"behavior_instance"})
_CODE_EVENT = {0: "initial_press", 1: "repeat", 2: "short_release", 3: "long_release"}  # v1 buttonevent % 1000


class V2Error(Exception):
    def __init__(self, status: int, description: str) -> None:
        super().__init__(description)
        self.status = status
        self.description = description


def _rid(e: Engine, kind: str, key: str) -> str:
    return str(uuid.uuid5(_NS, f"{e.bridge_id}:{kind}:{key}"))


def _ref(rid: str, rtype: str) -> dict[str, str]:
    return {"rid": rid, "rtype": rtype}


# ------------------------------------------------------------------ projections
def _switches(e: Engine) -> dict[str, dict[str, Any]]:
    return {sid: s for sid, s in e.res["sensors"].items()
            if s.get("type") == "ZLLSwitch" and str(s.get("modelid")) in SWITCH_MODELS}


def _buttons(e: Engine, sid: str) -> list[tuple[int, str]]:
    return [(n, _rid(e, "button", f"/sensors/{sid}/{n}")) for n in (1, 2, 3, 4)]


def resources(e: Engine) -> list[dict[str, Any]]:
    """Every v2 resource the adapter serves, in a bridge's order (bridge first)."""
    bdev = _rid(e, "device", "bridge")
    bridge = _rid(e, "bridge", "bridge")
    out: list[dict[str, Any]] = [
        {"id": bdev, "type": "device", "metadata": {"name": e.cfg.name, "archetype": "bridge_v2"}, "identify": {},
         "product_data": {"model_id": "hue-bridge-ui-engine", "manufacturer_name": "Hue Bridge UI", "product_name": "Hue Bridge UI engine",
                          "product_archetype": "bridge_v2", "certified": False, "software_version": API_VERSION},
         "services": [_ref(bridge, "bridge")]},
        {"id": bridge, "type": "bridge", "owner": _ref(bdev, "device"), "bridge_id": e.bridge_id.lower(),
         "time_zone": {"time_zone": e.clock.tz}}]
    for lid, lt in sorted(e.res["lights"].items(), key=lambda x: int(x[0])):
        dev, svc, st = _rid(e, "device", f"/lights/{lid}"), _rid(e, "light", f"/lights/{lid}"), lt.get("state") or {}
        out.append({"id": dev, "id_v1": f"/lights/{lid}", "type": "device", "identify": {},
                    "metadata": {"name": lt.get("name", ""), "archetype": "classic_bulb"},
                    "product_data": {"model_id": lt.get("modelid", ""), "manufacturer_name": lt.get("manufacturername", ""),
                                     "product_name": lt.get("productname", ""), "certified": False,
                                     "software_version": lt.get("swversion", "")},
                    "services": [_ref(svc, "light")]})
        out.append({"id": svc, "id_v1": f"/lights/{lid}", "type": "light", "owner": _ref(dev, "device"),
                    "metadata": {"name": lt.get("name", ""), "archetype": "classic_bulb"},
                    "on": {"on": bool(st.get("on"))},
                    "dimming": {"brightness": round(max(1, int(st.get("bri") or 1)) / 254 * 100, 2)}})
    for sid, s in sorted(_switches(e).items(), key=lambda x: int(x[0])):
        dev, pw = _rid(e, "device", f"/sensors/{sid}"), _rid(e, "device_power", f"/sensors/{sid}")
        btns = _buttons(e, sid)
        out.append({"id": dev, "id_v1": f"/sensors/{sid}", "type": "device", "identify": {},
                    "metadata": {"name": s.get("name", ""), "archetype": "unknown_archetype"},
                    "product_data": {"model_id": s.get("modelid", ""), "manufacturer_name": s.get("manufacturername", ""),
                                     "product_name": s.get("productname", ""), "certified": True,
                                     "software_version": s.get("swversion", "")},
                    "services": [_ref(b, "button") for _, b in btns] + [_ref(pw, "device_power")]})
        st = s.get("state") or {}
        code = st.get("buttonevent")
        for n, b in btns:
            body: dict[str, Any] = {"id": b, "id_v1": f"/sensors/{sid}", "type": "button", "owner": _ref(dev, "device"),
                                    "metadata": {"control_id": n}, "button": {}}
            if isinstance(code, int) and code // 1000 == n and code % 1000 in _CODE_EVENT:
                ev = _CODE_EVENT[code % 1000]  # the sensor's own last edge, so it holds with no stream subscriber
                body["button"] = {"last_event": ev, "button_report": {"updated": str(st.get("lastupdated")), "event": ev}}
            out.append(body)
        bat = (s.get("config") or {}).get("battery")
        out.append({"id": pw, "id_v1": f"/sensors/{sid}", "type": "device_power", "owner": _ref(dev, "device"),
                    "power_state": {} if bat is None else {
                        "battery_level": int(bat), "battery_state": "normal" if int(bat) > 20 else "low"}})
    for gid, g in sorted(e.res["groups"].items(), key=lambda x: int(x[0])):
        if gid == "0":
            continue
        room, gl = _rid(e, "room", f"/groups/{gid}"), _rid(e, "grouped_light", f"/groups/{gid}")
        out.append({"id": room, "id_v1": f"/groups/{gid}", "type": "room",
                    "metadata": {"name": g.get("name", ""), "archetype": "other"},
                    "children": [_ref(_rid(e, "device", f"/lights/{x}"), "device") for x in g.get("lights", [])],
                    "services": [_ref(gl, "grouped_light")]})
        out.append({"id": gl, "id_v1": f"/groups/{gid}", "type": "grouped_light", "owner": _ref(room, "room"),
                    "on": {"on": bool((g.get("state") or {}).get("any_on"))}})
    for scid, sc in sorted(e.res["scenes"].items()):
        gid = str(sc.get("group") or "")
        if gid not in e.res["groups"] or gid == "0":
            continue  # only a GroupScene has a room to be recalled in
        out.append({"id": _rid(e, "scene", f"/scenes/{scid}"), "id_v1": f"/scenes/{scid}", "type": "scene",
                    "metadata": {"name": sc.get("name", "")}, "group": _ref(_rid(e, "room", f"/groups/{gid}"), "room"),
                    "actions": [{"target": _ref(_rid(e, "light", f"/lights/{lid}"), "light"),
                                 "action": {"on": {"on": bool(st.get("on", True))}}}
                                for lid, st in sorted((e.res["_lightstates"].get(scid) or {}).items())]})
    out += json.loads(json.dumps(_SCRIPTS))
    for iid, rec in sorted((e.store.meta.get(META) or {}).items()):
        out.append(_render_instance(iid, rec))
    return out


def _render_instance(iid: str, rec: Mapping[str, Any]) -> dict[str, Any]:
    return {"id": iid, "type": "behavior_instance", "script_id": rec["script_id"], "enabled": bool(rec["enabled"]),
            "configuration": json.loads(json.dumps(rec["configuration"])), "metadata": dict(rec.get("metadata") or {}),
            "state": {}, "dependees": [], "status": "running" if rec["enabled"] else "disabled", "last_error": ""}


# ------------------------------------------------------------------ compile: behavior_instance -> v1 rules
def _index(e: Engine) -> tuple[dict[str, str], dict[str, tuple[str, int]], dict[str, str], dict[str, str]]:
    devs = {_rid(e, "device", f"/sensors/{sid}"): sid for sid in _switches(e)}
    btns = {b: (sid, n) for sid in _switches(e) for n, b in _buttons(e, sid)}
    rooms = {_rid(e, "room", f"/groups/{gid}"): gid for gid in e.res["groups"] if gid != "0"}
    scenes = {_rid(e, "scene", f"/scenes/{s}"): s for s in e.res["scenes"]}
    return devs, btns, rooms, scenes


def _where(spec: Any, rooms: Mapping[str, str], at: str) -> list[str]:
    out = []
    for w in spec if isinstance(spec, list) else []:
        g = (w or {}).get("group") if isinstance(w, Mapping) else None
        if not isinstance(g, Mapping) or g.get("rtype") not in ("room", "zone") or g.get("rid") not in rooms:
            raise V2Error(400, f"{at}: where {json.dumps(w)} names no room this bridge serves")
        out.append(rooms[str(g["rid"])])
    return out


def _actions(a: Any, gids: list[str], scenes: Mapping[str, str], e: Engine, at: str) -> list[dict[str, Any]]:
    """One v2 action -> v1 rule actions."""
    act = a.get("action") if isinstance(a, Mapping) else None
    if act == "all_off":
        return [{"address": f"/groups/{g}/action", "method": "PUT", "body": {"on": False}} for g in gids]
    if act == "home_off":
        return [{"address": "/groups/0/action", "method": "PUT", "body": {"on": False}}]
    if isinstance(act, Mapping) and isinstance(act.get("recall"), Mapping):
        rc = act["recall"]
        if rc.get("rtype") != "scene" or rc.get("rid") not in scenes:
            raise V2Error(400, f"{at}: recall {json.dumps(rc)} names no scene this bridge serves")
        sc = scenes[str(rc["rid"])]
        return [{"address": f"/groups/{e.res['scenes'][sc]['group']}/action", "method": "PUT", "body": {"scene": sc}}]
    raise V2Error(400, f"{at}: action {json.dumps(act)} is not supported by the Hue Bridge UI engine")


def _hhmmss(t: Mapping[str, Any]) -> str:
    return f"{int(t.get('hour', 0)):02d}:{int(t.get('minute', 0)):02d}:00"


def _minus_1s(hms: str) -> str:
    h, m, _ = (int(x) for x in hms.split(":"))
    s = (h * 3600 + m * 60 - 1) % 86400
    return f"{s // 3600:02d}:{s // 60 % 60:02d}:{s % 60:02d}"


def _gesture(spec: Any, gids: list[str], scenes: Mapping[str, str], e: Engine,
             at: str) -> list[tuple[list[dict[str, Any]], list[dict[str, Any]]]]:
    """One gesture spec -> [(extra conditions, v1 actions)] (one v1 rule each)."""
    if not isinstance(spec, Mapping) or len(spec) != 1:
        raise V2Error(400, f"{at}: expected exactly one of action, recall_single, time_based_extended")
    (kind, val), = spec.items()
    if kind == "action":
        if val == "do_nothing":
            return []
        if val in ("dim_up", "dim_down"):
            step = DIM_STEP if val == "dim_up" else -DIM_STEP
            return [([], [{"address": f"/groups/{g}/action", "method": "PUT",
                           "body": {"bri_inc": step, "transitiontime": 4}} for g in gids])]
        return [([], _actions({"action": val}, gids, scenes, e, at))]
    if kind == "recall_single":
        acts = [x for a in (val if isinstance(val, list) else []) for x in _actions(a, gids, scenes, e, at)]
        if not acts:
            raise V2Error(400, f"{at}: recall_single carries no action")
        return [([], acts)]
    if kind in ("time_based", "time_based_extended"):
        slots = sorted((val or {}).get("slots") or [], key=lambda s: _hhmmss(s.get("start_time") or {}))
        if not slots:
            raise V2Error(400, f"{at}: {kind} carries no slots")
        with_off = bool(((val or {}).get("with_off") or {}).get("enabled"))
        out: list[tuple[list[dict[str, Any]], list[dict[str, Any]]]] = []
        starts = [_hhmmss(s.get("start_time") or {}) for s in slots]
        off_cond = [{"address": f"/groups/{gids[0]}/state/any_on", "operator": "eq", "value": "false"}] \
            if with_off and gids else []
        for i, s in enumerate(slots):
            acts = [x for a in s.get("actions") or [] for x in _actions(a, gids, scenes, e, f"{at}/slots/{i}")]
            if len(slots) == 1:
                out.append((off_cond, acts))
                continue
            win = f"T{starts[i]}/T{_minus_1s(starts[(i + 1) % len(slots)])}"
            out.append(([{"address": "/config/localtime", "operator": "in", "value": win}, *off_cond], acts))
        if with_off and gids:
            out.append(([{"address": f"/groups/{gids[0]}/state/any_on", "operator": "eq", "value": "true"}],
                        [{"address": f"/groups/{g}/action", "method": "PUT", "body": {"on": False}} for g in gids]))
        return out
    raise V2Error(400, f"{at}: {kind} is not supported by the Hue Bridge UI engine")


def compile_rules(e: Engine, iid: str, cfg: Any) -> list[dict[str, Any]]:
    """A Hue Accessories configuration -> v1 rule bodies. Raises V2Error before anything is written."""
    if not isinstance(cfg, Mapping):
        raise V2Error(400, "configuration must be an object")
    devs, btns, rooms, scenes = _index(e)
    dev = (cfg.get("device") or {}).get("rid") if isinstance(cfg.get("device"), Mapping) else None
    if dev not in devs:
        raise V2Error(400, f"configuration/device {json.dumps(cfg.get('device'))} is no switch this bridge serves")
    sid = devs[str(dev)]
    top_where = _where(cfg.get("where"), rooms, "configuration/where") if "where" in cfg else []
    rules: list[dict[str, Any]] = []
    for brid, bspec in sorted((cfg.get("buttons") or {}).items()):
        at = f"configuration/buttons/{brid}"
        if brid not in btns or btns[brid][0] != sid:
            raise V2Error(400, f"{at}: no button of configuration/device")
        n = btns[brid][1]
        if not isinstance(bspec, Mapping):
            raise V2Error(400, f"{at}: expected an object")
        gids = _where(bspec["where"], rooms, f"{at}/where") if "where" in bspec else top_where
        # the engine sees one v1 event (x001) for the first hold edge and every repeat, so a long press runs on
        # each repeat: refuse the two together, and refuse a long press whose action is not idempotent (dimming)
        if "on_long_press" in bspec and "on_repeat" in bspec:
            raise V2Error(400, f"{at}: on_long_press and on_repeat together are not supported by the Hue Bridge UI engine")
        lp = bspec.get("on_long_press")
        if isinstance(lp, Mapping) and lp.get("action") in ("dim_up", "dim_down"):
            raise V2Error(400, f"{at}/on_long_press: {lp['action']} is supported only as on_repeat")
        if isinstance(lp, Mapping) and any(((v or {}).get("with_off") or {}).get("enabled")
                                           for k, v in lp.items() if k in ("time_based", "time_based_extended")
                                           and isinstance(v, Mapping)):
            raise V2Error(400, f"{at}/on_long_press: with_off (a toggle) is not idempotent across hold repeats")
        for key, spec in sorted(bspec.items()):
            if key == "where":
                continue
            if key not in _GESTURE_CODE:
                raise V2Error(400, f"{at}/{key} is not supported by the Hue Bridge UI engine")
            code = n * 1000 + _GESTURE_CODE[key]
            for extra, acts in _gesture(spec, gids, scenes, e, f"{at}/{key}"):
                if not acts:
                    continue
                rules.append({"name": f"v2 {iid[:8]} {code} {len(rules)}"[:32], "status": "enabled", "recycle": False,
                              "conditions": [{"address": f"/sensors/{sid}/state/buttonevent", "operator": "eq",
                                              "value": str(code)},
                                             {"address": f"/sensors/{sid}/state/lastupdated", "operator": "dx"},
                                             *extra],
                              "actions": acts})
    return rules


def _drop_rules(e: Engine, viewer: Principal, ids: list[str]) -> None:
    for rid in ids:
        if rid in e.res["rules"]:
            e.apply_v1_write(viewer, "DELETE", f"/rules/{rid}", None)


def _write_rules(e: Engine, viewer: Principal, bodies: list[dict[str, Any]]) -> list[str]:
    made: list[str] = []
    try:
        for b in bodies:
            e.last_created = None
            e.apply_v1_write(viewer, "POST", "/rules", b)
            made.append(str(e.last_created))
    except V1Error as x:
        _drop_rules(e, viewer, made)
        raise V2Error(503 if x.type == 901 else 400, f"rule write refused: {x.description}") from None
    return made


def _save(e: Engine, inst: dict[str, Any]) -> None:
    with e.store.txn() as t:
        t.meta(META, inst)


def _put_instance(e: Engine, viewer: Principal, iid: str, body: Mapping[str, Any], create: bool) -> None:
    inst: dict[str, Any] = dict(e.store.meta.get(META) or {})
    cur = dict(inst.get(iid) or {})
    if create:
        if body.get("script_id") != SCRIPT_ACCESSORIES:
            raise V2Error(400, f"script_id {body.get('script_id')!r}: the Hue Bridge UI engine runs only "
                               f"{SCRIPT_ACCESSORIES} (Hue Accessories)")
        cur = {"script_id": SCRIPT_ACCESSORIES, "enabled": bool(body.get("enabled", True)), "rules": [],
               "configuration": {}, "metadata": {}, "owner": viewer.key_id}
    elif cur.get("owner") not in (None, viewer.key_id):
        raise V2Error(403, "behavior_instance belongs to another application key")
    bad = sorted(set(body) - {"type", "script_id", "enabled", "configuration", "metadata", "trigger"})
    if bad:
        raise V2Error(400, f"{bad[0]} is not modifiable")
    if "script_id" in body and body["script_id"] != cur["script_id"]:
        raise V2Error(400, "script_id is not modifiable")
    if "metadata" in body and not isinstance(body["metadata"], Mapping):
        raise V2Error(400, "metadata must be an object")
    nxt = {**cur, **{k: json.loads(json.dumps(body[k])) for k in ("enabled", "configuration", "metadata") if k in body}}
    nxt["enabled"] = bool(nxt["enabled"])
    bodies = compile_rules(e, iid, nxt["configuration"]) if nxt["enabled"] else []
    made = _write_rules(e, viewer, bodies)  # new rules first; old ones go only once the new set is in
    _drop_rules(e, viewer, list(cur.get("rules") or []))
    nxt["rules"] = made
    inst[iid] = nxt
    _save(e, inst)


def _delete_instance(e: Engine, viewer: Principal, iid: str) -> None:
    inst: dict[str, Any] = dict(e.store.meta.get(META) or {})
    cur = inst.get(iid)
    if cur is None:
        raise V2Error(404, "Not Found")
    if cur.get("owner") not in (None, viewer.key_id):
        raise V2Error(403, "behavior_instance belongs to another application key")
    _drop_rules(e, viewer, list(cur.get("rules") or []))
    inst.pop(iid)
    _save(e, inst)


# ------------------------------------------------------------------ HTTP
def _env(data: list[dict[str, Any]], errors: list[str] | None = None) -> dict[str, Any]:
    return {"errors": [{"description": d} for d in errors or []], "data": data}


def handle_v2(e: Engine, method: str, path: str, key: str | None, body: Any) -> tuple[int, Any, str]:
    """One `/clip/v2/resource...` request -> (status, json, the path for the access log)."""
    parts = [p for p in path.split("?", 1)[0].strip("/").split("/") if p]
    viewer = e.keys.authenticate(key) if key else None
    logged = "/" + "/".join(parts) + f" key={viewer.key_id if viewer else '<unknown>'}"
    if viewer is None:
        return 403, _env([], ["unauthorized user"]), logged
    if parts[:3] != ["clip", "v2", "resource"]:
        return 404, _env([], ["Not Found"]), logged
    rest = parts[3:]
    try:
        with e.lock:
            if method == "GET":
                all_ = resources(e)
                if not rest:
                    return 200, _env(all_), logged
                sel = [r for r in all_ if r["type"] == rest[0] and (len(rest) == 1 or r["id"] == rest[1])]
                if len(rest) > 1 and not sel:
                    return 404, _env([], ["Not Found"]), logged
                return 200, _env(sel), logged
            if not rest or rest[0] not in _RW:
                return 405, _env([], [f"method {method} not supported for {'/'.join(rest) or 'resource'} "
                                      f"by the Hue Bridge UI engine"]), logged
            if method == "POST" and len(rest) == 1:
                if not isinstance(body, Mapping):
                    raise V2Error(400, "body contains invalid json")
                iid = str(uuid.uuid4())
                _put_instance(e, viewer, iid, body, create=True)
                return 200, _env([_ref(iid, "behavior_instance")]), logged
            if len(rest) != 2 or rest[1] not in (e.store.meta.get(META) or {}):
                return 404, _env([], ["Not Found"]), logged
            if method == "PUT":
                if not isinstance(body, Mapping):
                    raise V2Error(400, "body contains invalid json")
                _put_instance(e, viewer, rest[1], body, create=False)
            elif method == "DELETE":
                _delete_instance(e, viewer, rest[1])
            else:
                return 405, _env([], [f"method {method} not supported"]), logged
            return 200, _env([_ref(rest[1], "behavior_instance")]), logged
    except V2Error as x:
        return x.status, _env([], [x.description]), logged


# ------------------------------------------------------------------ events
def button_events(e: Engine, seen: Any) -> tuple[Any, list[dict[str, Any]]]:
    """Engine button edges after the entry `seen` of `e.sse` (None = from now on: nothing) -> (the newest entry,
    v2 `update` events). `e.sse` is a bounded deque, so the cursor is the last entry object itself, not an index."""
    with e.lock:
        buf = list(e.sse)
        if seen is None:
            return (buf[-1] if buf else _START), []
        at = next((i + 1 for i in range(len(buf) - 1, -1, -1) if buf[i] is seen), 0)
        evs: list[dict[str, Any]] = []
        for x in buf[at:]:
            if x.get("type") != "button":
                continue
            sid = str(x.get("id_v1", "")).rsplit("/", 1)[-1]
            btn, _, gest = str(x.get("event", "")).partition("_")
            n = {"on": 1, "up": 2, "down": 3, "off": 4}.get(btn)
            ev = _Z2M_TO_V2.get(gest)
            if n is None or ev is None or sid not in e.res["sensors"]:
                continue
            rid = _rid(e, "button", f"/sensors/{sid}/{n}")
            now = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(e.clock.wall()))
            evs.append({"id": str(uuid.uuid4()), "creationtime": now, "type": "update",
                        "data": [{"id": rid, "id_v1": f"/sensors/{sid}", "type": "button",
                                  "owner": _ref(_rid(e, "device", f"/sensors/{sid}"), "device"),
                                  "button": {"last_event": ev, "button_report": {"updated": now, "event": ev}}}]})
        return (buf[-1] if buf else seen), evs


_START: dict[str, Any] = {"type": "_start"}  # cursor for an empty buffer: never in e.sse, so the next read is from 0


def eventstream(e: Engine, key: str | None, alive: Any, poll_s: float = 0.2,
                keepalive_s: float | None = None) -> Iterator[bytes]:
    """`GET /eventstream/clip/v2` body: a `: hi` comment, then one SSE message per batch of button edges.

    With `keepalive_s`, another `: hi` goes out after that long with no message. A real bridge sends only the first
    one (hue_bridge_ui/bridge/sse.py docstring, measured); the repeats exist so the server's write to a client that has
    gone fails within a few intervals, which ends its handler thread (`api._stream`). A comment line is ignored by
    an SSE parser, and `: hi` is the one comment form a real bridge's consumers already see."""
    if e.keys.authenticate(key or "") is None:
        return
    cur, _ = button_events(e, None)  # the cursor is taken BEFORE the client is told it is connected
    yield b": hi\n\n"
    n = 0
    last = time.monotonic()
    while alive():
        cur, evs = button_events(e, cur)
        if evs:
            n += 1
            yield f"id: {int(time.time())}:{n}\ndata: {json.dumps(evs)}\n\n".encode()
            last = time.monotonic()
        elif keepalive_s is not None and time.monotonic() - last >= keepalive_s:
            yield b": hi\n\n"
            last = time.monotonic()
        time.sleep(poll_s)
