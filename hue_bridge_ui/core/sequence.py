"""Recognition of the compiled timed-rule family; no ownership is granted by shape alone."""
from collections.abc import Mapping
from typing import Any

def timed_sequence_rules(rules: Mapping[str, Mapping[str, Any]]) -> dict[str, Mapping[str, Any]]:
    """Remove only the delayed self-step edges of a complete family for cycle analysis.

    Group actions remain in the graph: feedback through foreign rules is still refused.
    Exact shape recognition also supports; arbitrary ddx loops are not exempted.
    """
    out: dict[str, Mapping[str, Any]] = dict(rules)
    for members in sequence_families(rules):
        for key in members:
            rule = rules[key]
            if rule["conditions"][1]["operator"] == "ddx":
                out[key] = {**rule, "actions": list(rule["actions"][:-1])}
    return out


def sequence_families(rules: Mapping[str, Mapping[str, Any]]) -> list[frozenset[str]]:
    """The keys (entry + timed stages) of every complete family in `rules`. Only edges between members of one
    family are the intentional self-step loop: any other rule reading the helper keeps them."""
    found: list[frozenset[str]] = []
    by_helper: dict[str, list[tuple[str, Mapping[str, Any]]]] = {}
    for key, rule in rules.items():
        cs = rule.get("conditions") or []
        # a third condition `<armed>/state/flag eq true` (the same flag across the family; checked below)
        if len(cs) in (2, 3) and cs[0].get("operator") == "eq" and cs[1].get("operator") in ("dx", "ddx") and \
                (len(cs) == 2 or armed_flag(cs[2]) is not None):
            p = str(cs[0].get("address", ""))
            if p.startswith("/sensors/") and p.endswith("/state/status") and \
                    cs[1].get("address") == p.removesuffix("status") + "lastupdated":
                by_helper.setdefault(p.removesuffix("/status"), []).append((key, rule))
    for path, family in by_helper.items():
        flags = {armed_flag(r["conditions"][2]) if len(r["conditions"]) == 3 else None for _, r in family}
        if len(flags) != 1:
            continue
        flag = next(iter(flags))
        # a non-looping family's final stage disarms (`flag := false`) before `status := 0`
        disarm = None if flag is None else {"address": f"/sensors/{flag}/state", "method": "PUT",
                                            "body": {"flag": False}}
        entries = [(k, r) for k, r in family if r["conditions"][1]["operator"] == "dx"]
        timed = [(k, r) for k, r in family if r["conditions"][1]["operator"] == "ddx"]
        if len(entries) != 1 or not 2 <= len(timed) <= 16:
            continue
        entry = entries[0][1]
        def group_step(action: Mapping[str, Any]) -> bool:
            address = str(action.get("address", ""))
            body = action.get("body") or {}
            return action.get("method") == "PUT" and address.startswith("/groups/") and \
                address.endswith("/action") and (set(body) == {"scene", "transitiontime"} or
                set(body) == {"on", "xy", "bri", "transitiontime"})

        entry_actions = entry.get("actions") or []
        if entry["conditions"][0].get("value") != "1" or len(entry_actions) != 1 or \
                not group_step(entry_actions[0]):
            continue
        target = entry_actions[0]["address"]
        try:
            stages = {int(r["conditions"][0]["value"]): (k, r) for k, r in timed}
        except (KeyError, ValueError, TypeError):
            continue
        if set(stages) != set(range(1, len(timed) + 1)):
            continue
        good = all(r.get("status") == "enabled" and r.get("recycle") is False and
                   all(set(c) == ({"address", "operator"} if c.get("operator") == "dx" else
                                  {"address", "operator", "value"}) for c in r["conditions"])
                   for _, r in family)
        delays = {str(r["conditions"][1].get("value")) for _, r in timed}
        good &= len(delays) == 1
        for i, (_, r) in stages.items():
            acts = r.get("actions") or []
            delay = r["conditions"][1].get("value", "")
            try:
                h, m, s = map(int, delay.removeprefix("PT").split(":"))
                valid_delay = delay.startswith("PT") and h * 3600 + m * 60 + s >= 2
            except (ValueError, AttributeError):
                valid_delay = False
            expected = i + 1 if i < len(timed) else None
            last = acts[-1] if acts else {}
            status = (last.get("body") or {}).get("status")
            finish = disarm is not None and expected is None and status == 0
            # an older version's non-looping family ends in `status := 0` alone; still the same family
            sizes = (2,) if expected else (1, 2) if finish else (1,)
            good &= valid_delay and len(acts) in sizes and last.get("address") == path and \
                (not expected or (group_step(acts[0]) and acts[0]["address"] == target)) and \
                (not finish or len(acts) == 1 or acts[0] == disarm) and \
                last.get("method") == "PUT" and set(last.get("body") or {}) == {"status"} and \
                (status == expected if expected else status in (0, 1))
        if good:
            found.append(frozenset(k for k, _ in family))
    return found


def armed_flag(condition: Mapping[str, Any]) -> str | None:
    """the sensor id of an `/sensors/<id>/state/flag eq true` stage condition, else None."""
    address = str(condition.get("address", ""))
    parts = address.strip("/").split("/")
    if set(condition) != {"address", "operator", "value"} or condition.get("operator") != "eq" or \
            condition.get("value") != "true" or len(parts) != 4 or parts[0] != "sensors" or \
            parts[2:] != ["state", "flag"] or address != f"/sensors/{parts[1]}/state/flag":
        return None
    return parts[1]


def helper_running(body: Mapping[str, Any] | None) -> bool:
    """A sequence's run-state sensor reads running: an armed flag that is not False, or, for an install
    without one, a status that is not 0. A missing sensor is not running; an unreadable value (a disabled CLIP sensor
    reads null) counts as running, so every caller fails closed."""
    if body is None:
        return False
    state = body.get("state") or {}
    if body.get("type") == "CLIPGenericFlag":
        return state.get("flag") is not False
    return state.get("status") != 0


def recovered_sequence_stop(sensor_id: str, sensor: Mapping[str, Any], rules: Mapping[str, Mapping[str, Any]]) -> bool:
    """all referrers must be tagged members of one complete compiled family. For an family the stop is
    the ARMED flag (`flag := false`); its stage status is not a stop (an in-flight stage writes it back)."""
    from hue_bridge_ui.core.address import Class, Resource
    from hue_bridge_ui.core.refs import refs
    from hue_bridge_ui.core.tag import tag_of

    if sensor.get("type") not in ("CLIPGenericStatus", "CLIPGenericFlag") or \
            tag_of(Resource(Class.sensors, sensor_id, sensor)) is None:
        return False
    flag = sensor.get("type") == "CLIPGenericFlag"
    selected = {}
    for key, rule in rules.items():
        try:
            uses = any(r.addr.cls is Class.sensors and r.addr.id == sensor_id
                       for r in refs(Resource(Class.rules, key, rule)))
        except Exception:
            return False
        if uses:
            if tag_of(Resource(Class.rules, key, rule)) is None:
                return False
            selected[key] = rule
    gated = [len(rule.get("conditions") or []) == 3 and armed_flag(rule["conditions"][2]) == sensor_id
             for rule in selected.values()]
    if (not all(gated)) if flag else any(len(rule.get("conditions") or []) != 2 for rule in selected.values()):
        return False
    transformed = timed_sequence_rules(selected)
    changed = sum(transformed[k] != rule for k, rule in selected.items())
    return 2 <= changed <= 16 and len(selected) == changed + 1


def installed_helpers(store: Any, bridge_id: str) -> list[tuple[Any, Any]]:
    """(receipt, run-state sensor address) of every sequence install still in the `created` projection on
    `bridge_id`. The run-state sensor is the armed flag, or the status helper of an install without one;
    read it with `helper_running`.

    Receipt rows outlive their install (uninstall only clears `created`), so a reverted install or a create that
    never landed is not a helper anyone can start."""
    from hue_bridge_ui.core.address import Class
    from hue_bridge_ui.core.receipts import landed_create

    out = []
    for rid, bid, _ in store.all_rows():
        receipt = store.get(rid) if bid == bridge_id else None
        if receipt is None or not receipt.automation_id.startswith("auto:sequence:"):
            continue
        sensors = [rop for rop in receipt.ops if landed_create(rop) and rop.addr.cls is Class.sensors]
        flags = [rop for rop in sensors if (rop.post_image or {}).get("type") == "CLIPGenericFlag"]
        for rop in flags or sensors:
            current = store.lookup(bridge_id, Class.sensors, rop.addr.id)
            if current is not None and current.receipt_id == receipt.receipt_id:
                out.append((receipt, rop.addr))
    return out
