"""Bridge sequence service. Installs/reverts use the existing compiler/writer receipt path.

The injected stream engines own the shared op journal and restore capability; this service never
opens a second journal. SIGTERM must leave bridge-resident ops alone. `reconcile` is read-only
while a helper runs, and restores switch-stopped ops only if their final step is still visible.
"""
from __future__ import annotations

import secrets
import threading
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from typing import Any, Protocol

from hue_bridge_ui.backend.hue_v1_rules import HueV1RulesBackend
from hue_bridge_ui.backend.hue_v1_rules.sequence import compile_sequence
from hue_bridge_ui.core.address import Address, Class, Resource, canonical
from hue_bridge_ui.core.ownership import Ownership, classify
from hue_bridge_ui.core.receipts import OpKind, Receipt, landed_create
from hue_bridge_ui.core.sequence import helper_running, installed_helpers
from hue_bridge_ui.core.tag import recorded_tag, tag_of
from hue_bridge_ui.model.effects import Sequence, effect_from_json, effect_to_json
from hue_bridge_ui.stream.journal import HostKind
from hue_bridge_ui.stream.lifecycle import Obs
from hue_bridge_ui.stream.slot import act_refusal, restore_is_safe
from hue_bridge_ui.writer.errors import Code, WriteRefused
from hue_bridge_ui.writer.restore import mint
from hue_bridge_ui.writer.writer import Op, Plan, _gamut_of, light_signature, restore_state, signature_matches
from hue_bridge_ui.config import owner

_NO_MARK = object()


def _fired_since(rule: Mapping[str, Any], mark: Any) -> bool:
    """Whether a rule fired after its activation mark. The trigger counter decides: `lasttriggered` has second
    resolution, so a rule that fired again in the mark's second still shows the mark's stamp. `_NO_MARK` (an op
    journaled before marks existed) keeps the unfiltered behaviour; a mark without a counter compares the stamp."""
    if rule.get("lasttriggered") in (None, "none"):
        return False
    if mark is _NO_MARK:
        return True
    m = mark if isinstance(mark, Mapping) else {"lasttriggered": mark}  # a bare stamp: an op an older version journaled
    now, then = rule.get("timestriggered"), m.get("timestriggered")
    if isinstance(now, int) and isinstance(then, int):
        return now > then
    return str(rule.get("lasttriggered")) != str(m.get("lasttriggered"))


class StreamEngine(Protocol):
    """Shared journal/restore seam; avoids control importing the host transport/service graph."""
    w: Any
    v2: Any
    bridge_id: str
    _lock: Any
    _settle: float
    _retry: float

    def _now(self) -> float: ...
    def _sleep(self, seconds: float, /) -> None: ...
    def _light(self, lid: str) -> dict[str, Any]: ...
    def _log(self, kind: HostKind, payload: Mapping[str, Any]) -> None: ...
    def _state(self, run: Any, state: str, **extra: Any) -> None: ...
    def _observe(self, cid: str | None, lights: Any) -> Obs: ...
    def driven_lights(self) -> frozenset[str]: ...
    def _close_restored(self, op_id: str, reason: str, results: Mapping[str, str], extra: Mapping[str, Any],
                        principal: str) -> None: ...
    def restore_obligation(self, op_id: str, light: str, principal: str) -> dict[str, Any]: ...
    def restoration_debts(self) -> list[dict[str, Any]]: ...
    def sequence_activations(self, op_ids: list[str]) -> dict[str, int]: ...
    def sequence_restore_blocked(self, op_id: str, light: str) -> bool: ...
    def _journal_restore(self, op_id: str, light: str, principal: str, rec: Mapping[str, Any], *,
                         cid: str | None, pre: Mapping[str, Any]) -> dict[str, Any]: ...


class SequenceService:
    def __init__(self, backend: HueV1RulesBackend, engines: Mapping[str, StreamEngine]) -> None:
        self.backend = backend
        self.engines = dict(engines)
        self._lock = threading.RLock()

    def _engine(self, bridge_id: str) -> StreamEngine:
        eng = self.engines.get(bridge_id)
        if eng is None:
            raise WriteRefused(Code.OWNERSHIP, "bridge_not_writable", bridge_id)
        eng.w.allowlist.check_effects(bridge_id)
        return eng

    def _receipt(self, bridge_id: str, receipt_id: str) -> Receipt:
        eng = self._engine(bridge_id)
        r = eng.w.store.get(receipt_id)
        if not isinstance(r, Receipt) or r.bridge_id != bridge_id or not r.automation_id.startswith("auto:sequence:") or \
                not any(landed_create(o) and o.addr.cls is Class.sensors and
                        eng.w.store.lookup(bridge_id, o.addr.cls, o.addr.id) == r for o in r.ops):
            raise WriteRefused(Code.MISSING, "no_such_sequence", receipt_id)
        return r

    def _sensor(self, r: Receipt, typ: str) -> tuple[str, str | None, dict[str, Any]]:
        eng = self._engine(r.bridge_id)
        found = [o for o in r.ops if landed_create(o) and o.addr.cls is Class.sensors and
                 (o.post_image or {}).get("type") == typ]
        if len(found) != 1:
            raise WriteRefused(Code.SHAPE, "sequence_helper", r.receipt_id)
        o = found[0]
        body = eng.w._read(o.addr.resource)
        want = recorded_tag(o)
        if body is None or tag_of(Resource(Class.sensors, o.addr.id, body)) != want or body.get("type") != typ:
            raise WriteRefused(Code.OWNERSHIP, "sequence_helper_changed", o.addr.id)
        return o.addr.id, want, body

    def _helper(self, r: Receipt) -> tuple[str, str | None, dict[str, Any]]:
        """The run-state sensor: the ARMED flag (stage rules fire only while it is true)."""
        return self._sensor(r, "CLIPGenericFlag")

    def _set(self, r: Receipt, running: bool, principal: str) -> None:
        """Stop = armed false FIRST (one write no stage action can undo), then stage 0. Start = stage 0 (a stop
        that raced a stage fire can leave a stale stage), armed true, then stage 1 (the entry rule's `dx`)."""
        eng = self._engine(r.bridge_id)
        fid, ftag, _ = self._helper(r)
        sid, stag, _ = self._sensor(r, "CLIPGenericStatus")

        def stage(v: int) -> Op:
            return Op(OpKind.modify, Address(Class.sensors, sid, ("state",)), {"status": v}, expect_tag=stag)

        def arm(v: bool) -> Op:
            return Op(OpKind.modify, Address(Class.sensors, fid, ("state",)), {"flag": v}, expect_tag=ftag)

        ops = (stage(0), arm(True), stage(1)) if running else (arm(False), stage(0))
        for op in ops:
            eng.w.execute(Plan(r.bridge_id, "sequence:state", (op,)), principal=principal)

    def sequences(self, bridge_id: str) -> list[dict[str, Any]]:
        if bridge_id not in self.engines:
            return []
        eng = self._engine(bridge_id)
        out = []
        with self._lock, eng.w.lock:
            for r in self.backend.inspect(bridge_id):
                if not isinstance(r, Receipt) or not r.automation_id.startswith("auto:sequence:"):
                    continue
                _, _, helper = self._helper(r)
                op = next((o for o in eng.v2.store.open_ops(bridge_id) if o.get("receipt_id") == r.receipt_id), None)
                out.append({"receipt_id": r.receipt_id, "name": r.source_snapshot.get("name"),
                            "spec": r.source_snapshot["sequence"], "rules": sum(o.addr.cls is Class.rules for o in r.ops),
                            "running": helper_running(helper),
                            "op_id": op["op_id"] if op else None})
        return out

    def _budget(self, bridge_id: str, proposed: Sequence, *, excluding: str | None = None) -> None:
        # Include switch-started helpers, not merely journaled ops. At install reserve the proposed
        # load; at start judge it again against the bridge's current running helpers.
        rate = 1.0 / proposed.dwell_s
        for row in self.sequences(bridge_id):
            if row["running"] and row["receipt_id"] != excluding:
                rate += 1.0 / float(row["spec"]["dwell_s"])
        if rate > 0.5 + 1e-12:
            raise WriteRefused(Code.CAPACITY, "sequence_budget", f"{rate:g} group cmds/s > 0.5")

    def install_sequence(self, bridge_id: str, name: str, spec: Sequence, principal: str) -> Receipt:
        eng = self._engine(bridge_id)
        if principal != owner():
            raise WriteRefused(Code.OWNERSHIP, "principal", principal)
        with self._lock, eng.w.lock:
            self._budget(bridge_id, spec)
            plan = compile_sequence("seq_" + secrets.token_hex(8), name, spec, self.backend.view(bridge_id),
                                    seed=secrets.randbits(32))
            # A per-call backend avoids mutating a shared principal used by program installs.
            return HueV1RulesBackend({bridge_id: eng.w}, principal=principal).install(plan)

    def start_sequence(self, bridge_id: str, receipt_id: str, principal: str) -> dict[str, Any]:
        eng = self._engine(bridge_id)
        if principal != owner():
            raise WriteRefused(Code.OWNERSHIP, "principal", principal)
        with self._lock, eng._lock, eng.w.lock:
            r = self._receipt(bridge_id, receipt_id)
            spec = effect_from_json(r.source_snapshot["sequence"])
            if not isinstance(spec, Sequence):
                raise WriteRefused(Code.SHAPE, "sequence_spec", receipt_id)
            _, _, helper = self._helper(r)
            if helper_running(helper) or any(
                    o.get("receipt_id") == receipt_id for o in eng.v2.store.open_ops(bridge_id)):
                raise WriteRefused(Code.HOST_OP_ACTIVE, "sequence_running", receipt_id)
            self._budget(bridge_id, spec, excluding=receipt_id)
            view = self.backend.view(bridge_id)
            group = view.get(Address(Class.groups, spec.target_group))
            lights = tuple(str(l) for l in (group.body.get("lights") or [])) if group else ()
            if not lights or any(l in eng.driven_lights() for l in lights):
                raise WriteRefused(Code.HOST_OP_ACTIVE, "target_in_effect", spec.target_group)
            for lid in lights:
                res = view.get(Address(Class.lights, lid))
                if res is None or classify(res, view.ctx()).ownership is not Ownership.shared_unowned:
                    raise WriteRefused(Code.OWNERSHIP, "sequence_target", lid)
            # Refuse modified installed rule structure before any activation.
            for o in r.ops:
                if landed_create(o) and o.addr.cls is Class.rules:
                    live = eng.w._read(o.addr.resource)
                    if live is None or any(live.get(k) != (o.post_image or {}).get(k)
                                           for k in ("name", "status", "conditions", "actions")):
                        raise WriteRefused(Code.DIVERGED, "sequence_rule_changed", o.addr.id)
            scenes: dict[str, Any] = {}
            ref_tags = r.source_snapshot.get("ref_tags") or {}
            for step in spec.steps:
                if step.scene is not None:
                    scene = eng.w._read(Address(Class.scenes, step.scene))
                    if scene is None or not set(scene.get("lights") or []) <= set(lights):
                        raise WriteRefused(Code.DIVERGED, "sequence_scene_changed", step.scene)
                    # still the scene compiled against (tag) and still ours (owner), not a reused id.
                    res = Resource(Class.scenes, step.scene, scene)
                    want = ref_tags.get(canonical(Address(Class.scenes, step.scene)))
                    if want is None or tag_of(res) != want or \
                            classify(res, view.ctx()).ownership is not Ownership.ours:
                        raise WriteRefused(Code.DIVERGED, "sequence_scene_changed", step.scene)
                    scenes[step.scene] = {k: scene.get(k) for k in ("lights", "lightstates")}
            pre = {lid: light_signature(eng._light(lid).get("state") or {}) for lid in lights}
            # each rule's trigger counter (and `lasttriggered`) before this activation; a rule whose
            # counter has not advanced has not fired in this run, so its command is not this run's. The counter, not
            # the second-resolution stamp: a rule can fire again within the same second (clock-free either way).
            marks = {o.addr.id: {k: (eng.w._read(o.addr.resource) or {}).get(k)
                                 for k in ("lasttriggered", "timestriggered")}
                     for o in r.ops if landed_create(o) and o.addr.cls is Class.rules}
            op_id = "op_" + secrets.token_hex(12)
            eng._log(HostKind.effect_intent, {"op_id": op_id, "residency": "bridge", "bridge_id": bridge_id,
                     "lights": list(lights), "spec": effect_to_json(spec), "seed": r.source_snapshot["seed"],
                     "principal": principal, "pre_images": pre, "channel_map": None,
                     "receipt_id": receipt_id, "sequence_scenes": scenes, "rule_marks": marks,
                     "started_at": eng._now()})
            eng._state(op_id, "activating")
            try:
                self._set(r, True, principal)
                eng._state(op_id, "running")
            except Exception:
                self.stop(op_id, principal)
                raise
            return eng.v2.store.op(op_id) or {}

    def _op(self, op_id: str) -> tuple[StreamEngine, dict[str, Any]]:
        for eng in self.engines.values():
            op = eng.v2.store.op(op_id)
            if op is not None and op.get("residency") == "bridge":
                return eng, op
        raise WriteRefused(Code.MISSING, "no_such_sequence_op", op_id)

    def stop(self, op_id: str, principal: str) -> dict[str, Any]:
        eng, op = self._op(op_id)
        with self._lock, eng._lock, eng.w.lock:
            op = eng.v2.store.op(op_id) or op
            if op["state"] == "closed":
                return op
            r = self._receipt(eng.bridge_id, op["receipt_id"])
            # a helper already stopped (a switch) makes this a deferred restore, judged against the
            # stop time read BEFORE our own stop write moves `lastupdated`; a later manual change is not overwritten.
            # Only a `running` op can have been switch-stopped; `activating` never armed. The stop stamp is journaled
            # with `stopping`, so a Stop retried after a failed stop write is still deferred.
            _, _, helper = self._helper(r)
            deferred = None
            if op["state"] == "running" and not helper_running(helper):
                deferred = self._deferred(eng, op, r, helper)
            elif isinstance(op.get("deferred_at"), (int, float)):
                deferred = self._deferred(eng, op, r, helper, stamp=float(op["deferred_at"]))
            if op["state"] not in ("stopping", "reconciling"):
                eng._state(op_id, "stopping", **({"deferred_at": deferred[0]} if deferred else {}))
            self._set(r, False, principal)
            return self._finish(eng, op, principal, deferred=deferred)

    def _recheck_restore(self, eng: StreamEngine, op: Mapping[str, Any], lights: Any) -> None:
        if eng._observe(None, lights) not in (Obs.ours_inactive, Obs.foreign_elsewhere):
            raise WriteRefused(Code.HOST_OP_ACTIVE, "sequence_restore_slot_busy", op["op_id"])
        _, _, helper = self._helper(self._receipt(eng.bridge_id, op["receipt_id"]))
        if helper_running(helper):
            raise WriteRefused(Code.HOST_OP_ACTIVE, "sequence_running", op["op_id"])
        # a switch-started sequence has no op and no holder; its running helper is the only sign. Any
        # other receipted helper running on the bridge refuses (as the generic retry door does): group membership is
        # live state and can change under a running sequence, so a disjoint-lights exemption is not a proof.
        for receipt, addr in installed_helpers(eng.w.store, eng.bridge_id):
            if receipt.receipt_id == op["receipt_id"]:
                continue
            if helper_running(eng.w._read(addr.resource)):
                raise WriteRefused(Code.HOST_OP_ACTIVE, "sequence_competing_helper", addr.id)

    def _finish(self, eng: StreamEngine, op: dict[str, Any], principal: str,
                *, deferred: tuple[float, Mapping[str, Mapping[str, Any]]] | None = None) -> dict[str, Any]:
        oid, lights = op["op_id"], op["lights"]
        # Never restore over an entertainment holder, including our own host stream.
        obs = eng._observe(None, lights)
        if obs not in (Obs.ours_inactive, Obs.foreign_elsewhere):
            raise WriteRefused(Code.HOST_OP_ACTIVE, "sequence_restore_slot_busy", obs.value)
        def allowed() -> bool:
            self._recheck_restore(eng, op, lights)
            return (eng.v2.store.op(oid) or {}).get("state") in ("stopping", "reconciling")
        handle = mint(eng.w, oid, tuple(lights), allowed)
        results: dict[str, str] = dict((eng.v2.store.op(oid) or {}).get("restore") or {})
        try:
            for lid in lights:
                if results.get(lid) in ("ok", "skipped_stale"):
                    continue
                pre = op["pre_images"][lid]
                if eng.sequence_restore_blocked(oid, lid):
                    eng._journal_restore(oid, lid, principal, {
                        "write": None, "readback": None, "result": "failed", "verified": False}, cid=None, pre=pre)
                    results[lid] = "failed"
                    continue
                light = eng._light(lid)
                rb = light.get("state") or {}
                if deferred is not None and not restore_is_safe(rb, deferred[1].get(lid),
                                                                deferred[0], eng._now(), _gamut_of(light).get("gamut")):
                    result = "failed" if results.get(lid) == "failed" else "skipped_stale"
                    eng._journal_restore(oid, lid, principal, {
                             "write": None, "readback": light_signature(rb), "result": result}, cid=None, pre=pre)
                    results[lid] = result
                    continue
                body = restore_state(pre)
                for attempt in range(2):
                    eng._journal_restore(oid, lid, principal, {
                             "write": body, "readback": None, "result": "failed", "verified": False}, cid=None, pre=pre)
                    self._recheck_restore(eng, op, lights)
                    live = eng._light(lid)
                    if act_refusal("restore_put", light_state=live.get("state")) is not None:
                        results[lid] = "failed"
                        break
                    if deferred is not None and not restore_is_safe(live.get("state") or {}, deferred[1].get(lid),
                            deferred[0], eng._now(), _gamut_of(live).get("gamut")):
                        results[lid] = "failed" if attempt or results.get(lid) == "failed" else "skipped_stale"
                        eng._journal_restore(oid, lid, principal, {
                            "write": None, "readback": light_signature(live.get("state") or {}),
                            "result": results[lid], "cancelled_unsent": not attempt}, cid=None, pre=pre)
                        break
                    handle.write(lid, body)
                    eng._sleep(eng._settle if not attempt else eng._retry)
                    light = eng._light(lid)
                    rb = light.get("state") or {}
                    results[lid] = "ok" if signature_matches(pre, rb, _gamut_of(light).get("gamut")) and \
                        act_refusal("verified_ok", light_state=rb) is None else "failed"
                    record = eng._journal_restore(oid, lid, principal,
                        {"write": body, "readback": light_signature(rb), "result": results[lid]},
                        cid=None, pre=pre)
                    results[lid] = record["result"]
                    if results[lid] == "ok":
                        break
            eng._close_restored(oid, "stopped", results, {}, principal)
        finally:
            handle.release()
        return eng.v2.store.op(oid) or {}

    def restore(self, op_id: str, principal: str) -> dict[str, Any]:
        eng, op = self._op(op_id)
        for lid, result in op.get("restore", {}).items():
            if result == "failed":
                eng.restore_obligation(op_id, lid, principal)
        return eng.v2.store.op(op_id) or {}

    def uninstall_sequence(self, bridge_id: str, receipt_id: str, principal: str) -> Receipt:
        eng = self._engine(bridge_id)
        with self._lock, eng._lock, eng.w.lock:
            r = self._receipt(bridge_id, receipt_id)
            for op in eng.v2.store.open_ops(bridge_id):
                if op.get("receipt_id") == receipt_id:
                    closed = self.stop(op["op_id"], principal)
                    if any(v == "failed" for v in closed.get("restore", {}).values()):
                        raise WriteRefused(Code.DIVERGED, "sequence_restore_failed", op["op_id"])
            if any((eng.v2.store.op(o["op_id"]) or {}).get("receipt_id") == receipt_id
                   for o in eng.restoration_debts()):
                raise WriteRefused(Code.DIVERGED, "sequence_restore_failed", receipt_id)
            # Switch-started sequences have no pre-image: stop, never invent a restore.
            _, _, helper = self._helper(r)
            if helper_running(helper):
                self._set(r, False, principal)
            return HueV1RulesBackend({bridge_id: eng.w}, principal=principal).uninstall(r)

    def stop_recovered_sequence(self, bridge_id: str, sensor_id: str, principal: str, confirm: str) -> Receipt:
        """explicit typed stop only; does not adopt the helper or its rules."""
        eng = self._engine(bridge_id)
        with self._lock, eng.w.lock:
            body = eng.w._read(Address(Class.sensors, sensor_id))
            if body is None:
                raise WriteRefused(Code.MISSING, "sequence_helper_missing", sensor_id)
            receipt: Receipt = eng.w.execute(Plan(bridge_id, "sequence:recovered-stop", (
                Op(OpKind.modify, Address(Class.sensors, sensor_id, ("state",)),
                   {"flag": False} if body.get("type") == "CLIPGenericFlag" else {"status": 0},  #
                   expect_tag=tag_of(Resource(Class.sensors, sensor_id, body))),)),
                principal=principal, confirm=confirm)
            return receipt

    def stop_all(self, principal: str | None = None) -> list[str]:
        """Explicit CLI/deploy stop, unlike SIGTERM: all receipted helpers, including switch starts (default: as
        the owner)."""
        principal = owner() if principal is None else principal
        stopped = []
        with self._lock:
            for bid, eng in self.engines.items():
                with eng._lock, eng.w.lock:
                    # switch-started helpers first: any running helper refuses an op's restore
                    ops = [op for op in eng.v2.store.open_ops(bid) if op.get("residency") == "bridge"]
                    for row in self.sequences(bid):
                        if row["running"] and not any(op.get("receipt_id") == row["receipt_id"] for op in ops):
                            self._set(self._receipt(bid, row["receipt_id"]), False, principal)
                            stopped.append(row["receipt_id"])
                    for op in ops:  # every helper off before any restore, so no op refuses on a sibling
                        r = self._receipt(bid, op["receipt_id"])
                        if helper_running(self._helper(r)[2]):
                            if op["state"] not in ("stopping", "reconciling"):
                                eng._state(op["op_id"], "stopping")
                            self._set(r, False, principal)
                    # Journal sequence is causal; wall clocks and random op ids are not. Missing or
                    # duplicate intents refuse all restores, but only after the helper shutdown prepass.
                    activations = eng.sequence_activations([op["op_id"] for op in ops])
                    for op in sorted(ops, key=lambda op: activations[op["op_id"]], reverse=True):
                        self.stop(op["op_id"], principal)
                        stopped.append(op["op_id"])
        return stopped

    def _deferred(self, eng: StreamEngine, op: Mapping[str, Any], r: Receipt, helper: Mapping[str, Any],
                  *, stamp: float | None = None) -> tuple[float, dict[str, Mapping[str, Any]]] | None:
        """(stop time, last commanded state per light) for a helper stopped outside this service (a switch), after
        the last issued transition has had time to land. None when the op's spec is not a sequence."""
        spec = effect_from_json(op["spec"])
        if not isinstance(spec, Sequence):
            return None
        if stamp is None:
            state = helper.get("state") or {}
            stamp = datetime.fromisoformat(str(state.get("lastupdated"))).replace(tzinfo=UTC).timestamp()
        # The helper's 0 no longer names the previous stage. Read the latest
        # bridge-triggered colour/scene rule (entry or transition), not any step
        # that happens to match the light: a manual change to an older colour is stale.
        candidates: list[tuple[str, dict[str, Any]]] = []
        fade = float(spec.fade_s)
        for rop in r.ops:
            if not landed_create(rop) or rop.addr.cls is not Class.rules:
                continue
            rule = eng.w._read(rop.addr.resource) or {}
            if any(rule.get(k) != (rop.post_image or {}).get(k)
                   for k in ("name", "status", "conditions", "actions")):
                candidates = []
                break
            acts = (rop.post_image or {}).get("actions") or []
            group_actions = [a for a in acts if a.get("address") ==
                             f"/groups/{spec.target_group}/action"]
            for a in group_actions:
                fade = max(fade, float((a.get("body") or {}).get("transitiontime") or 0) / 10)
            marks = op.get("rule_marks")  # absent on ops an older version journaled: no activation filter
            fired = _fired_since(rule, marks.get(rop.addr.id) if isinstance(marks, Mapping) else _NO_MARK)
            if group_actions and fired:
                candidates.append((str(rule["lasttriggered"]), group_actions[0]["body"]))
        # per light, the latest command that reached it. A scene recall moves only the scene's lights;
        # the other members still show the step before it. A scene that no longer matches its snapshot proves
        # nothing for any light it names (old or new), so those lights have no last state (stale).
        last: dict[str, Mapping[str, Any]] = {}
        decided: set[str] = set()
        for _, command in sorted(candidates, key=lambda x: x[0], reverse=True):
            if "scene" in command:
                scene = eng.w._read(Address(Class.scenes, command["scene"])) or {}
                recorded = op.get("sequence_scenes", {}).get(command["scene"]) or {}
                states = recorded.get("lightstates") or {}
                named = {str(x) for x in [*(scene.get("lights") or []), *(recorded.get("lights") or []), *states]}
                if {k: scene.get(k) for k in ("lights", "lightstates")} == {
                        k: recorded.get(k) for k in ("lights", "lightstates")}:
                    # bridge colour priority xy > ct > hs (hs too)
                    last.update({lid: {**st, **({"colormode": "xy"} if "xy" in st else
                                                {"colormode": "ct"} if "ct" in st else
                                                {"colormode": "hs"} if "hue" in st or "sat" in st
                                                else {})}
                                 for lid, st in states.items() if lid not in decided})
                decided |= named
            else:
                last.update({lid: {**command, "colormode": "xy"} for lid in op["lights"] if lid not in decided})
                decided |= set(op["lights"])
        # stopping the helper does not cancel a transition a rule already
        # issued. `lastupdated` has second resolution, so the stop (and a fade issued with it) may have happened up to
        # 1 s after `stamp`: wait out the stage rules' transitiontime + 1 s + one poll before judging a readback.
        settle = stamp + 1.0 + fade + eng._settle - eng._now()
        if fade and settle > 0:
            eng._sleep(settle)
        return stamp, last

    def reconcile(self, bridges: Iterable[str] | None = None) -> list[str]:
        closed = []
        with self._lock:
            for eng in (self.engines.values() if bridges is None else
                        [self.engines[b] for b in bridges if b in self.engines]):
                with eng._lock, eng.w.lock:
                    for op in eng.v2.store.open_ops(eng.bridge_id):
                        if op.get("residency") != "bridge":
                            continue
                        r = self._receipt(eng.bridge_id, op["receipt_id"])
                        _, _, helper = self._helper(r)
                        if helper_running(helper):
                            # an armed helper is not proof of a running op. A start interrupted
                            # between `armed := true` and `stage := 1` (activating, stage 0: no rule can fire) and a
                            # stop interrupted after journaling `stopping` are completed as the stop they owe.
                            interrupted = op["state"] == "stopping" or (op["state"] == "activating" and (
                                self._sensor(r, "CLIPGenericStatus")[2].get("state") or {}).get("status") == 0)
                            if not interrupted:
                                # Reopening a live bridge op is deliberately zero-write.
                                continue
                            self._set(r, False, str(op["principal"]))  # completes that principal's own start/stop
                            _, _, helper = self._helper(r)
                        at = op.get("deferred_at")  # a Stop that journaled the switch-stop stamp
                        deferred = self._deferred(eng, op, r, helper,
                                                  stamp=float(at) if isinstance(at, (int, float)) else None)
                        if deferred is None:
                            continue
                        if op["state"] not in ("stopping", "reconciling"):
                            # journal the stamp with `reconciling`, so a Stop after a refused restore
                            # is still deferred (stop() reads `deferred_at`; the helper is no longer `running`).
                            eng._state(op["op_id"], "reconciling", deferred_at=deferred[0])
                        self._finish(eng, op, "system:reconciler", deferred=deferred)
                        closed.append(op["op_id"])
        return closed
