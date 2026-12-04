"""Bridge-resident sequences, No I/O or runtime randomness."""
from __future__ import annotations

import hashlib
from collections.abc import Mapping
from typing import Any

from hue_bridge_ui.backend import BridgeView, CompiledPlan, CompileError, PlanOp, Reason
from hue_bridge_ui.backend.hue_v1_rules.compiler import (
    HUMAN_NAME_MAX, _check_capacity, _check_name, _check_rule, _pt, bundle_op, concrete_ref_tags, uniqueid_for,
)
from hue_bridge_ui.core.address import REF_PREFIX, Address, Class
from hue_bridge_ui.core.receipts import OpKind
from hue_bridge_ui.model.effects import Order, Sequence, effect_to_json

# The longest name suffix a sequence resource gets is " armed" (flag; " seq" and " r16" are shorter), so this
# is the longest human name that compiles. The page's form and the install route clamp to it.
SEQUENCE_NAME_MAX = HUMAN_NAME_MAX - len(" armed")


def permutation(spec: Sequence, seed: int) -> tuple[int, ...]:
    indices = range(len(spec.steps))
    return tuple(sorted(indices, key=lambda i: hashlib.sha256(f"{seed}/{i}".encode()).digest())) \
        if spec.order is Order.shuffled else tuple(indices)


def compile_sequence(id_: str, name: str, spec: Sequence, view: BridgeView, *, seed: int = 0) -> CompiledPlan:
    # v1 ddx has second precision. Refuse rather than silently change a requested duration.
    if spec.dwell_s != int(spec.dwell_s) or spec.fade_s * 10 != round(spec.fade_s * 10):
        raise CompileError(Reason.UNSUPPORTED, "sequence dwell needs whole seconds; fade needs tenths")
    helper = REF_PREFIX + "seq"
    path = f"/sensors/{helper}/state"
    # the stage rules also need the ARMED flag. Stop writes armed false, which no stage action writes
    # back, so an in-flight stage's own `s := i+1` cannot resurrect a stopped sequence (measured live).
    armed = REF_PREFIX + "armed"
    armed_cond = {"address": f"/sensors/{armed}/state/flag", "operator": "eq", "value": "true"}
    n = len(spec.steps)
    order = permutation(spec, seed)

    def step(index: int) -> dict[str, Any]:
        s = spec.steps[order[index]]
        body: dict[str, Any] = {"transitiontime": round(spec.fade_s * 10)}
        if s.scene is not None:
            scene = view.get(Address(Class.scenes, s.scene))
            group = view.get(Address(Class.groups, spec.target_group))
            members = set(group.body.get("lights") or []) if group else set()
            if scene is not None and not set(scene.body.get("lights") or []) <= members:
                raise CompileError(Reason.FOREIGN_ADDRESS, "sequence scene leaves the target group")
            body["scene"] = s.scene
        else:
            body.update(on=True, xy=list(s.xy or ()), bri=s.bri)
        return {"address": f"/groups/{spec.target_group}/action", "method": "PUT", "body": body}

    def set_status(value: int) -> dict[str, Any]:
        return {"address": path, "method": "PUT", "body": {"status": value}}

    sensor: dict[str, Any] = {"name": f"{name} seq", "type": "CLIPGenericStatus", "modelid": "HueBridgeUIMemory",
              "manufacturername": "hue_bridge_ui", "swversion": "1.0", "uniqueid": uniqueid_for(id_, "seq"),
              "recycle": False, "state": {"status": 0}}
    flag: dict[str, Any] = {"name": f"{name} armed", "type": "CLIPGenericFlag", "modelid": "HueBridgeUIMemory",
            "manufacturername": "hue_bridge_ui", "swversion": "1.0", "uniqueid": uniqueid_for(id_, "armed"),
            "recycle": False, "state": {"flag": False}}
    _check_name(sensor["name"])
    _check_name(flag["name"])
    ops = [PlanOp(OpKind.create, Address(Class.sensors, helper), sensor),
           PlanOp(OpKind.create, Address(Class.sensors, armed), flag)]
    # a non-looping sequence disarms itself when it finishes, so it does not read running forever.
    disarm = {"address": f"/sensors/{armed}/state", "method": "PUT", "body": {"flag": False}}
    for i in range(n + 1):
        actions = [step(0)] if i == 0 else ([step(i), set_status(i + 1)] if i < n else
                                            [set_status(1)] if spec.loop else [dict(disarm), set_status(0)])
        body: dict[str, Any] = {"name": f"{name} r{i}", "status": "enabled", "recycle": False,
                "conditions": [{"address": path + "/status", "operator": "eq", "value": str(i or 1)},
                               {"address": path + "/lastupdated", "operator": "dx" if i == 0 else "ddx",
                                **({} if i == 0 else {"value": _pt(int(spec.dwell_s))})}, dict(armed_cond)],
                "actions": actions}
        _check_name(body["name"])
        _check_rule(view, f"r{i}", body)
        ops.append(PlanOp(OpKind.create, Address(Class.rules, REF_PREFIX + f"r{i}"), body))
    delta = {"sensors": 2, "rules": n + 1, "resourcelinks": 1}
    _check_capacity(view, delta, 3 * (n + 1), 2 * n + (0 if spec.loop else 1))
    ops.append(bundle_op(view, name, id_, ops))
    snapshot = {"sequence": effect_to_json(spec), "name": name, "seed": seed, "permutation": list(order),
                "compiler": "hue_v1_sequence/1", "ref_tags": concrete_ref_tags((o.body for o in ops[:-1]), view),
                "roles": {"seq": "sequence", "armed": "armed"}}
    return CompiledPlan(view.bridge_id, f"auto:sequence:{id_}", tuple(ops), snapshot,
                        {"seq": "sequence", "armed": "armed"}, delta)


# Shared with the writer exception; shape alone never confers ownership.
from hue_bridge_ui.core.sequence import timed_sequence_rules as timed_sequence_rules
