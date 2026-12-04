"""`DirectControl`: the typed façade `web/` and `model/` use for state writes and
scenes. It builds `Plan`s and hands them to `BridgeWriter`; it never touches a session.

    set_light(bridge, light, on=, bri=, ct=, xy=, transitiontime=)   lights/N/state
    identify(bridge, light)                                           lights/N/state {alert: select}
    set_group(bridge, group, ...)                                     groups/N/action
    recall_scene(bridge, group, scene)                                groups/N/action {scene}
    create_scene(bridge, name, lights, lightstates=None)              POST /scenes (tagged, ours)
    edit_scene(bridge, scene, name=, lights=, lightstates=)           PUT /scenes/<id>   (ours only)
    duplicate_scene(bridge, scene, name=)                             POST /scenes (ours; source only read)
    delete_scene(bridge, scene, confirm=)                             DELETE (ours, typed confirm)
    try_lights(bridge, lightstates)                                   N x lights/N/state, ONE receipt
    revert(bridge, receipt_id)

Device settings (`WriteKind.device_config`, shared_unowned physical devices only):

    rename_light(bridge, light, name)                                 PUT /lights/N {name}
    set_startup(bridge, light, mode=, configured=, customsettings=)   PUT /lights/N/config {startup}
    set_motion_config(bridge, sensor, sensitivity=, ledindication=, on=)   PUT /sensors/N/config (ZLLPresence)
    set_lightlevel_config(bridge, sensor, tholddark=, tholdoffset=)   PUT /sensors/N/config (ZLLLightLevel)
    set_wall_mode(bridge, sensor, devicemode)                         PUT /sensors/N/config (ZLLSwitch)
    rename_sensor(bridge, sensor, name)                               PUT /sensors/N {name} (ZLL)

Every call returns the `Receipt`; every refusal is a `WriteRefused` with a reason code.
"""

from __future__ import annotations

import threading
from collections.abc import Mapping, Sequence
from typing import Any

from hue_bridge_ui.bridge.client import BridgeError
from hue_bridge_ui.core.address import Address, Class, Resource, canonical
from hue_bridge_ui.core.ownership import Ownership, classify
from hue_bridge_ui.core.receipts import OpKind, OpOutcome, Receipt, ReceiptOp, is_sequence_receipt
from hue_bridge_ui.core.tag import tag_of
from hue_bridge_ui.core.volatility import ignored, light_fields
from hue_bridge_ui.writer.errors import Code, WriteFailed, WriteRefused
from hue_bridge_ui.writer.journal import receipt_to_json
from hue_bridge_ui.writer.writer import (BridgeWriter, Op, Plan, _gamut_of, _same_light_attr, bridge_read, drift_signature,
                                   written_mask)

_COLOUR_FIELDS = light_fields({"ct": 0})  # the fields any colour key writes (one definition: volatility)

# Re-exported so `web/` and `model/` import only this seam, never `writer/`.
__all__ = ["Code", "DirectControl", "DiscardPartial", "RevertFailed", "TryFailed", "WriteFailed", "WriteRefused", "receipt_to_json"]

_REPORTED = frozenset({OpOutcome.lost_race, OpOutcome.unknown})
# what a duplicated scene carries per light: the create's lightstate keys (`_lightstates`)
_COPY_KEYS = ("on", "bri", "ct", "xy", "transitiontime")


class TryFailed(WriteFailed):
    """A "Try it" batch the bridge rejected part-way. `failed`: lights not applied; `unsure`: lights the
    bridge may hold but the receipt cannot vouch for (`unknown` / `lost_race`); `revertible`: Discard has
    something to undo (an `ok` op in a closed receipt)."""

    def __init__(self, reason: str, receipt_id: str, *, failed: list[str], unsure: list[str],
                 revertible: bool, refused: Mapping[str, list[str]] | None = None) -> None:
        super().__init__(reason, receipt_id)
        self.failed, self.unsure, self.revertible = failed, unsure, revertible
        # light -> attributes the bridge refused on an op it otherwise applied (a mixed success/error PUT
        # closes `ok` with a narrowed `written` mask)
        self.refused: dict[str, list[str]] = dict(refused or {})


class RevertFailed(WriteFailed):
    """A revert ("Discard") that did not put everything back: the bridge rejected an inverse op part-way, or
    one closed without verifying. `not_back`: the lights (light id; other resources by address) the original
    receipt changed that this revert's receipt does not show restored."""

    def __init__(self, reason: str, receipt_id: str, *, not_back: list[str]) -> None:
        super().__init__(reason, receipt_id)
        self.not_back = not_back


class DiscardPartial(WriteRefused):
    """A Discard that put back only the lights nobody else changed since the try. `changed`:
    lights another app set since (left as it set them); `restored`: lights put back. The trial is over either way."""

    def __init__(self, receipt_id: str, *, changed: list[str], restored: list[str]) -> None:
        super().__init__(Code.DIVERGED, "discard_partial", receipt_id)
        self.changed, self.restored = changed, restored


def _who(a: Address) -> str:
    return a.id if a.cls is Class.lights else canonical(a.resource)


def refused_attrs(want: frozenset[str] | None, got: frozenset[str] | None) -> list[str]:
    """The light-state attributes in `want` (what the op asked to write) the bridge did not take (`got`, the
    receipt op's `written`). `None` = the whole resource: nothing narrowed, nothing to report."""
    if want is None or got is None:
        return []
    return sorted({"colour" if f in _COLOUR_FIELDS else f.removeprefix("state.") for f in want - got})


def _not_back(sent: Sequence[Op], done: Receipt | None) -> list[str]:
    """The lights (other resources by address) of the inverse ops `sent` that the revert receipt `done` does not
    show back: no `ok` op, or an `ok` op whose narrowed mask dropped a field the inverse meant to write (a mixed
    success/error PUT)."""
    meant = {_who(op.addr): written_mask(op.addr, op.body) for op in sent}
    back = {_who(o.addr) for o in (done.ops if done is not None else ())
            if o.outcome is OpOutcome.ok and not refused_attrs(meant.get(_who(o.addr)), o.written)}
    return [x for x in dict.fromkeys(_who(op.addr) for op in sent) if x not in back]


def _refused_of(want: Mapping[str, frozenset[str] | None], ops: Sequence[ReceiptOp]) -> dict[str, list[str]]:
    out = {o.addr.id: refused_attrs(want.get(o.addr.id), o.written) for o in ops if o.outcome is OpOutcome.ok}
    return {lid: attrs for lid, attrs in out.items() if attrs}


def try_verdict(lights: Sequence[str], outcome: Mapping[str, OpOutcome]) -> tuple[list[str], list[str], bool]:
    """(failed, unsure, revertible) of a "Try it" receipt. Absent: rejected before it changed anything, or never
    sent. `lost_race` / `unknown`: the bridge may hold it, the revert will not judge it as ours. Revertible: an
    `ok` op AND no `unknown` one, since the writer refuses the whole revert of a receipt holding an `unknown`
    op without a typed force."""
    failed = [lid for lid in lights if lid not in outcome]
    unsure = [lid for lid in lights if lid in outcome and outcome[lid] is not OpOutcome.ok]
    revertible = (any(o is OpOutcome.ok for o in outcome.values())
                  and not any(o is OpOutcome.unknown for o in outcome.values()))
    return failed, unsure, revertible


def _int(name: str, v: object, lo: int, hi: int) -> int:
    # a JSON bool is an int in Python; it is not a brightness
    if isinstance(v, bool) or not isinstance(v, int):
        raise WriteRefused(Code.SHAPE, f"{name}_type", f"{name} must be an integer, got {type(v).__name__}")
    if not lo <= v <= hi:
        raise WriteRefused(Code.SHAPE, f"{name}_range", str(v))
    return v


def _state(on: object, bri: object, ct: object, xy: object, transitiontime: object) -> dict[str, Any]:
    """Validated light/group state body. Inputs arrive from HTTP JSON, so types are checked, not
    coerced: `bool("false")` is True; `int("abc")`/`xy=[0.3]` would 500."""
    body: dict[str, Any] = {}
    if on is not None:
        if not isinstance(on, bool):
            raise WriteRefused(Code.SHAPE, "on_type", f"on must be a JSON boolean, got {type(on).__name__}")
        body["on"] = on
    if bri is not None:
        body["bri"] = _int("bri", bri, 1, 254)
    if ct is not None:
        body["ct"] = _int("ct", ct, 153, 500)
    if xy is not None:
        if not isinstance(xy, (list, tuple)) or len(xy) != 2 or \
                any(isinstance(v, bool) or not isinstance(v, (int, float)) for v in xy):
            raise WriteRefused(Code.SHAPE, "xy_type", "xy must be two numbers")
        x, y = (float(v) for v in xy)
        if not (0 <= x <= 1 and 0 <= y <= 1):
            raise WriteRefused(Code.SHAPE, "xy_range", str(list(xy)))
        body["xy"] = [round(x, 4), round(y, 4)]
    if transitiontime is not None:
        body["transitiontime"] = _int("transitiontime", transitiontime, 0, 65535)
    if not body:
        raise WriteRefused(Code.SHAPE, "empty_state")
    return body


def _str(name: str, v: object) -> str:
    if not isinstance(v, str):
        raise WriteRefused(Code.SHAPE, f"{name}_type", f"{name} must be a string")
    return v


_STARTUP_MODES = frozenset({"safety", "powerfail", "lastonstate", "custom"})


def _name(v: object) -> str:
    """A device name: a non-blank string of at most 32 characters (v1 `name` max)."""
    name = _str("name", v).strip()
    if not name or len(name) > 32:
        raise WriteRefused(Code.SHAPE, "name_length", "name must be 1-32 characters")
    return name


def _ids(v: object) -> list[str]:
    if not isinstance(v, (list, tuple)) or not all(isinstance(x, (str, int)) and not isinstance(x, bool) for x in v):
        raise WriteRefused(Code.SHAPE, "lights_type", "lights must be a list of ids")
    return [str(x) for x in v]


def _lightstates(v: object) -> dict[str, dict[str, Any]]:
    if not isinstance(v, Mapping):
        raise WriteRefused(Code.SHAPE, "lightstates_type", "lightstates must be an object")
    out: dict[str, dict[str, Any]] = {}
    for k, st in v.items():
        if not isinstance(st, Mapping):
            raise WriteRefused(Code.SHAPE, "lightstates_type", f"lightstates.{k} must be an object")
        extra = sorted(set(st) - {"on", "bri", "ct", "xy", "transitiontime"})
        if extra:
            raise WriteRefused(Code.SHAPE, "lightstates_keys", f"lightstates.{k}: {extra}")
        out[str(k)] = _state(st.get("on"), st.get("bri"), st.get("ct"), st.get("xy"), st.get("transitiontime"))
    return out


class DirectControl:
    def __init__(self, writers: Mapping[str, BridgeWriter], *, principal: str,
                 _locks: Mapping[str, threading.Lock] | None = None) -> None:
        self._writers = {k.upper(): v for k, v in writers.items()}
        self.principal = principal
        # one plan at a time per bridge: a BridgeWriter owns one journal and one session, and the
        # web layer runs writes on a thread pool
        self._locks = dict(_locks) if _locks is not None else {k: threading.Lock() for k in self._writers}

    def as_principal(self, principal: str) -> DirectControl:
        """Same writers (and locks), acting for `principal` (the Caddy-pinned header, recorded in receipts)."""
        return DirectControl(self._writers, principal=principal, _locks=self._locks)

    def writable(self) -> frozenset[str]:
        """Bridge ids this façade has a writer for AND the writer's allowlist names (the UI's
        hint only; every write is still checked by the writer)."""
        return frozenset(b for b, w in self._writers.items() if b in w.allowlist.writable)

    def owns(self, bridge_id: str, cls: Class, rid: str, body: Mapping[str, Any]) -> bool:
        """Is this resource `ours` on that bridge (the writer's receipts)? Read-only."""
        w = self._writers.get(bridge_id.upper())
        if w is None:
            return False
        return classify(Resource(cls, rid, dict(body)), w.ctx({})).ownership is Ownership.ours

    def read_scene(self, bridge_id: str, scene: str) -> dict[str, Any] | None:
        """The scene as the bridge stores it, lightstates included (the full read omits them), or None."""
        w = self._writers.get(bridge_id.upper())
        if w is None:
            return None
        try:
            body = w.reader.get_class(f"scenes/{scene}")
        except Exception:  # a read for display only: a failure renders "not read", never a write path
            return None
        return dict(body) if isinstance(body, Mapping) and "lights" in body else None

    def _w(self, bridge_id: str) -> BridgeWriter:
        w = self._writers.get(bridge_id.upper())
        if w is None:
            # Not configured for writes at all: same refusal as a bridge outside the allowlist.
            raise WriteRefused(Code.OWNERSHIP, "bridge_not_writable", bridge_id)
        return w

    def _tag(self, bridge_id: str, scene: str) -> str | None:
        """The scene's live tag (None: none, or not readable), pinned on the edit/delete so the writer
        refuses it if the id holds another scene by the time it writes."""
        body = self.read_scene(bridge_id, scene)
        return None if body is None else tag_of(Resource(Class.scenes, scene, body))

    def _run(self, bridge_id: str, auto: str, ops: Sequence[Op], **kw: Any) -> Receipt:
        w = self._w(bridge_id)
        with self._locks[bridge_id.upper()]:
            # interactive control: a light/scene write another client raced is REPORTED to the user
            # (each op's outcome is in the returned receipt, and its revert pre-flight refuses the
            # diverged state), not hidden behind an error. An explicit allow
            return w.execute(Plan(bridge_id.upper(), auto, tuple(ops)), principal=self.principal,
                             allow=_REPORTED, **kw)

    def set_light(self, bridge_id: str, light: str, *, on: bool | None = None, bri: int | None = None,
                  ct: int | None = None, xy: Sequence[float] | None = None,
                  transitiontime: int | None = None) -> Receipt:
        body = _state(on, bri, ct, xy, transitiontime)
        return self._run(bridge_id, f"direct:light:{light}",
                         [Op(OpKind.modify, Address(Class.lights, light, ("state",)), body, expect_tag=None)])

    def identify(self, bridge_id: str, light: str) -> Receipt:
        """Blink the light once (`alert: select`): one state modify, permitted today (`alert` is a
        light-state key, `refs._LIGHT_KEYS`). The readback cannot show a blink; the receipt's op is
        the bridge's acknowledgement."""
        return self._run(bridge_id, f"direct:identify:{light}",
                         [Op(OpKind.modify, Address(Class.lights, _str("light", light), ("state",)),
                             {"alert": "select"}, expect_tag=None)])

    def set_group(self, bridge_id: str, group: str, *, on: bool | None = None, bri: int | None = None,
                  ct: int | None = None, xy: Sequence[float] | None = None,
                  transitiontime: int | None = None) -> Receipt:
        body = _state(on, bri, ct, xy, transitiontime)
        return self._run(bridge_id, f"direct:group:{group}",
                         [Op(OpKind.modify, Address(Class.groups, group, ("action",)), body, expect_tag=None)])

    def recall_scene(self, bridge_id: str, group: str, scene: str, *, transitiontime: int | None = None) -> Receipt:
        body: dict[str, Any] = {"scene": _str("scene", scene)}
        if transitiontime is not None:
            body["transitiontime"] = _int("transitiontime", transitiontime, 0, 65535)
        return self._run(bridge_id, f"recall:{scene}",
                         [Op(OpKind.modify, Address(Class.groups, group, ("action",)), body, expect_tag=None)])

    def create_scene(self, bridge_id: str, name: str, lights: Sequence[str],
                     lightstates: Mapping[str, Mapping[str, Any]] | None = None) -> Receipt:
        name, ids = _str("name", name), _ids(lights)
        if not ids:
            raise WriteRefused(Code.SHAPE, "scene_without_lights")
        body: dict[str, Any] = {"name": name[:32], "lights": ids, "type": "LightScene", "recycle": False}
        if lightstates is not None:
            body["lightstates"] = _lightstates(lightstates)
        return self._run(bridge_id, f"scene:create:{name[:32]}",
                         [Op(OpKind.create, Address(Class.scenes, "$ref:scene"), body)])

    def edit_scene(self, bridge_id: str, scene: str, *, name: str | None = None,
                   lights: Sequence[str] | None = None,
                   lightstates: Mapping[str, Mapping[str, Any]] | None = None) -> Receipt:
        body: dict[str, Any] = {}
        if name is not None:
            body["name"] = _str("name", name)[:32]
        if lights is not None:
            body["lights"] = _ids(lights)
        if lightstates is not None:
            body["lightstates"] = _lightstates(lightstates)
        return self._run(bridge_id, f"scene:edit:{scene}",
                         [Op(OpKind.modify, Address(Class.scenes, scene), body, expect_tag=self._tag(bridge_id, scene))])

    def duplicate_scene(self, bridge_id: str, scene: str, *, name: str | None = None) -> Receipt:
        """A new scene (ours) with the lights and light-states of scene `scene`, ours or not ("Duplicate
        as mine"): the source is only READ from the bridge, never written, so a foreign
        source stays untouched. The only write is the create, which the writer tags as ours.

        The copy must be the source: every light needs a stored light-state the create can carry. A light
        with none (a create without lightstates would capture the lights as they are NOW) or with a
        setting outside on/bri/ct/xy/transitiontime (an `effect`, colour held only as hue/sat) is refused
        by name, never silently dropped. Redundant keys are dropped: hue/sat beside xy, `effect: none`."""
        w = self._w(bridge_id)
        src = w.reader.get_class(f"scenes/{_str('scene', scene)}")
        if not isinstance(src, Mapping) or "lights" not in src:
            raise WriteRefused(Code.MISSING, "scene_missing", scene)
        lights = [str(x) for x in src.get("lights") or []]
        raw = src.get("lightstates")
        ls: Mapping[str, Any] = raw if isinstance(raw, Mapping) else {}
        keep: dict[str, dict[str, Any]] = {}
        gaps: list[str] = []
        for lid in lights:
            st = ls.get(lid)
            if not isinstance(st, Mapping) or not st:
                gaps.append(f"light {lid}: no stored light-state")
                continue
            extra = {k: v for k, v in st.items() if k not in _COPY_KEYS}
            if "xy" in st:
                extra.pop("hue", None)
                extra.pop("sat", None)
            if extra.get("effect") == "none":
                extra.pop("effect")
            if extra:
                gaps.append(f"light {lid}: {sorted(extra)}")
                continue
            keep[lid] = {k: v for k, v in st.items() if k in _COPY_KEYS}
        if gaps:
            raise WriteRefused(Code.SHAPE, "duplicate_incomplete", "; ".join(gaps))
        new = name if name is not None else (str(src.get("name") or "scene")[:27] + " copy")
        return self.create_scene(bridge_id, new, lights, keep)

    def try_lights(self, bridge_id: str, lightstates: Mapping[str, Mapping[str, Any]]) -> Receipt:
        """"Try it": the draft on the real lights as ONE plan of N `modify` ops on
        `lights/N/state`, so ONE receipt; "Discard" is that receipt's revert. A batch the bridge
        rejects part-way raises `TryFailed`: the receipt keeps the accepted ops (revertible) and
        `failed` names the lights that were not applied."""
        ls = _lightstates(lightstates)
        if not ls:
            raise WriteRefused(Code.SHAPE, "empty_state", "no lights")
        ops = [Op(OpKind.modify, Address(Class.lights, lid, ("state",)), st, expect_tag=None) for lid, st in ls.items()]
        want = {op.addr.id: written_mask(op.addr, op.body) for op in ops}
        try:
            rec = self._run(bridge_id, "direct:try", ops)
        except WriteFailed as e:
            closed = self._w(bridge_id).store.get(e.receipt_id)
            outcome = {o.addr.id: o.outcome for o in closed.ops} if closed is not None else {}
            failed, unsure, revertible = try_verdict(list(ls), outcome)
            refused = _refused_of(want, closed.ops) if closed is not None else {}
            raise TryFailed(e.reason, e.receipt_id, failed=failed, unsure=unsure, revertible=revertible,
                            refused=refused) from None
        # `_run` allows lost_race / unknown (reported, not raised): a completed batch holding one is NOT "on the
        # lights", so it is reported like a partial one
        failed, unsure, revertible = try_verdict(list(ls), {o.addr.id: o.outcome for o in rec.ops})
        refused = _refused_of(want, rec.ops)
        if failed or unsure or refused:
            raise TryFailed("try_unverified", rec.receipt_id, failed=failed, unsure=unsure, revertible=revertible,
                            refused=refused)
        return rec

    def delete_scene(self, bridge_id: str, scene: str, *, confirm: str | None, name: str | None = None) -> Receipt:
        """`name` (the UI's typed confirmation): checked against the SAME read whose tag the delete
        pins, so an id reused by another scene between the check and the write is refused, never deleted."""
        if name is None:
            return self._run(bridge_id, f"scene:delete:{scene}",
                             [Op(OpKind.delete, Address(Class.scenes, scene), expect_tag=self._tag(bridge_id, scene))],
                             confirm=confirm)
        body = self.read_scene(bridge_id, scene)
        if body is None:  # not read: the writer refuses it (missing scene, bridge not writable) with its own code
            return self._run(bridge_id, f"scene:delete:{scene}",
                             [Op(OpKind.delete, Address(Class.scenes, scene), expect_tag=None)], confirm=None)
        if name != str(body.get("name") or ""):
            raise WriteRefused(Code.CONFIRM, "delete_needs_typed_name", "type the scene's name to delete it")
        return self._run(bridge_id, f"scene:delete:{scene}",
                         [Op(OpKind.delete, Address(Class.scenes, scene),
                             expect_tag=tag_of(Resource(Class.scenes, scene, body)))], confirm=confirm)

    def revert(self, bridge_id: str, receipt_id: str) -> Receipt:
        """A revert the bridge rejects part-way, or that closes with an op it cannot verify, raises
        `RevertFailed` naming what was not put back: "Discard" never reports the lights
        back on a receipt that does not vouch for every one of them."""
        w = self._w(bridge_id)
        with self._locks[bridge_id.upper()]:
            receipt = w.store.get(receipt_id)
            if receipt is not None and is_sequence_receipt(receipt):
                raise WriteRefused(Code.OWNERSHIP, "sequence_requires_effects",
                                   "stop and uninstall sequences through Effects")
            try:
                try:
                    return w.revert(receipt_id, principal=self.principal)
                except WriteRefused as e:
                    if e.code is not Code.DIVERGED or e.reason != "preflight_diverged":
                        raise
                    return self._discard_rest(w, receipt_id, e)
            except RevertFailed:
                raise  # already attributed against the ops it actually sent
            except WriteFailed as e:
                orig = w.store.get(receipt_id)
                if orig is None:
                    raise
                raise RevertFailed(e.reason, e.receipt_id,
                                   not_back=_not_back(w.inverse(orig).ops, w.store.get(e.receipt_id))) from None

    def _discard_rest(self, w: BridgeWriter, receipt_id: str, refused: WriteRefused) -> Receipt:
        """A "Try it" Discard whose preflight found lights off the trial. Per light, each field
        the preflight names is either back at its pre-try value (an earlier, partial Discard of ours)
        or something else (another app changed it). A light with any field of the second kind is left
        as that app set it; every other light still off its pre-try state is reverted, verified like any revert.
        Lights already back are not written again. Some light changed: `DiscardPartial` naming
        both sets; none: the revert receipt. Any other receipt keeps the writer's whole refusal."""
        orig = w.store.get(receipt_id)
        if orig is None or orig.automation_id != "direct:try":
            raise refused
        with w.lock:
            diverged = dict(w.preflight(orig))
            changed: set[str] = set()
            needs: set[str] = set()
            for op in orig.ops:
                key = canonical(op.addr.resource)
                if op.outcome is not OpOutcome.ok or op.addr.cls is not Class.lights or key in changed | needs:
                    continue
                live = w._read(op.addr.resource)
                pre = drift_signature((op.pre_image or {}).get("state") or {})
                now = drift_signature((live or {}).get("state") or {})
                gamut = _gamut_of(live or {}).get("gamut")
                # every key the preflight named, too: one the trial's colour mode carried but neither the pre-try nor
                # the live mode does (`xy` after ct -> xy -> ct) is absent from both, i.e. back
                named = {f.removeprefix("state.") for f in diverged.get(key, [])}
                same = {k for k in set(pre) | set(now) | named if _same_light_attr(k, pre.get(k), now.get(k), gamut)}
                fields = {"state.on"} | (op.written or frozenset(f"state.{k}" for k in pre))
                if live is None or any(f.removeprefix("state.") not in same for f in diverged.get(key, [])):
                    changed.add(key)
                elif any(k not in same for k in pre if ignored(f"state.{k}", fields)):
                    needs.add(key)
            keep = tuple(op for op in w.inverse(orig).ops if canonical(op.addr.resource) in needs)
            done: Receipt | None = None
            if keep:
                try:
                    done = w.execute(Plan(orig.bridge_id, f"revert:{receipt_id}", keep, {"reverts": receipt_id}),
                                     principal=self.principal)
                    failed: WriteFailed | None = None
                except WriteFailed as e:
                    done, failed = w.store.get(e.receipt_id), e
                not_back = _not_back(keep, done)
                if failed is not None or not_back:
                    raise RevertFailed(failed.reason if failed else "discard_unverified",
                                       failed.receipt_id if failed else (done.receipt_id if done else receipt_id),
                                       not_back=not_back) from None
            if not changed:
                if done is None:
                    raise WriteRefused(Code.SHAPE, "nothing_to_revert", receipt_id)
                return done
        raise DiscardPartial(receipt_id, changed=sorted({_who(o.addr) for o in orig.ops
                                                         if canonical(o.addr.resource) in changed}),
                             restored=list(dict.fromkeys(_who(op.addr) for op in keep)))

    # ------------------------------------------------------------------ device settings
    # Each is ONE `modify` op; the writer classifies it `device_config`, refuses it unless the target is a
    # shared_unowned physical device and the keys are, receipts it with the pre-image, and reverts it.

    def _device(self, bridge_id: str, cls: Class, rid: str, want_type: str | None = None) -> dict[str, Any]:
        """The live device (`lights/N` or `sensors/N`), for range checks and the identity pin. A sensor of the
        wrong type for the call is refused here with a reason; the writer's key check stays the gate."""
        w = self._w(bridge_id)
        try:
            path = f"{cls.value}/{_str('id', rid)}"
            body = bridge_read(lambda: w.reader.get_class(path))
        except BridgeError as e:
            if "HTTP 404" not in str(e):
                raise
            raise WriteRefused(Code.MISSING, "target_missing", f"/{cls.value}/{rid}") from None
        if not isinstance(body, Mapping) or "type" not in body:
            raise WriteRefused(Code.MISSING, "target_missing", f"/{cls.value}/{rid}")
        if want_type is not None and body.get("type") != want_type:
            raise WriteRefused(Code.SHAPE, "device_type", f"/{cls.value}/{rid} is {body.get('type')}, not {want_type}")
        return dict(body)

    def _config(self, bridge_id: str, auto: str, addr: Address, body: Mapping[str, Any],
                live: Mapping[str, Any]) -> Receipt:
        # pinned to the device this call read: a device re-paired at the id before the write is refused
        uid = live.get("uniqueid")
        return self._run(bridge_id, auto, [Op(OpKind.modify, addr, dict(body),
                                              expect_tag=tag_of(Resource(addr.cls, addr.id, dict(live))),
                                              expect_uniqueid=uid if isinstance(uid, str) else None)])

    def rename_light(self, bridge_id: str, light: str, name: str) -> Receipt:
        name = _name(name)
        live = self._device(bridge_id, Class.lights, light)
        return self._config(bridge_id, f"config:light:{light}:name", Address(Class.lights, light), {"name": name}, live)

    def set_startup(self, bridge_id: str, light: str, *, mode: str, configured: bool | None = None,
                    customsettings: Mapping[str, Any] | None = None) -> Receipt:
        """Power-on behaviour. `customsettings` (bri, ct, xy only) only with `mode="custom"`."""
        if not isinstance(mode, str) or mode not in _STARTUP_MODES:
            raise WriteRefused(Code.SHAPE, "startup_mode", f"{mode!r}: one of {sorted(_STARTUP_MODES)}")
        st: dict[str, Any] = {"mode": mode}
        if configured is not None:
            if not isinstance(configured, bool):
                raise WriteRefused(Code.SHAPE, "configured_type", "configured must be a JSON boolean")
            st["configured"] = configured
        if customsettings is not None:
            if mode != "custom":
                raise WriteRefused(Code.SHAPE, "customsettings_mode", "customsettings needs mode 'custom'")
            if not isinstance(customsettings, Mapping) or set(customsettings) - {"bri", "ct", "xy"}:
                raise WriteRefused(Code.SHAPE, "customsettings_keys", "customsettings: bri, ct, xy only")
            cs = _state(None, customsettings.get("bri"), customsettings.get("ct"), customsettings.get("xy"), None)
            st["customsettings"] = cs
        live = self._device(bridge_id, Class.lights, light)
        return self._config(bridge_id, f"config:light:{light}:startup", Address(Class.lights, light, ("config",)),
                            {"startup": st}, live)

    def set_motion_config(self, bridge_id: str, sensor: str, *, sensitivity: int | None = None,
                          ledindication: bool | None = None, on: bool | None = None) -> Receipt:
        live = self._device(bridge_id, Class.sensors, sensor, "ZLLPresence")
        body: dict[str, Any] = {}
        if sensitivity is not None:
            top = (live.get("config") or {}).get("sensitivitymax")
            body["sensitivity"] = _int("sensitivity", sensitivity, 0, top if isinstance(top, int) else 2)
        for k, v in (("ledindication", ledindication), ("on", on)):
            if v is not None:
                if not isinstance(v, bool):
                    raise WriteRefused(Code.SHAPE, f"{k}_type", f"{k} must be a JSON boolean")
                body[k] = v
        if not body:
            raise WriteRefused(Code.SHAPE, "empty_config")
        return self._config(bridge_id, f"config:motion:{sensor}", Address(Class.sensors, sensor, ("config",)),
                            body, live)

    def set_lightlevel_config(self, bridge_id: str, sensor: str, *, tholddark: int | None = None,
                              tholdoffset: int | None = None) -> Receipt:
        live = self._device(bridge_id, Class.sensors, sensor, "ZLLLightLevel")
        body: dict[str, Any] = {}
        if tholddark is not None:
            body["tholddark"] = _int("tholddark", tholddark, 0, 65535)
        if tholdoffset is not None:
            body["tholdoffset"] = _int("tholdoffset", tholdoffset, 1, 65534)
        if not body:
            raise WriteRefused(Code.SHAPE, "empty_config")
        return self._config(bridge_id, f"config:lightlevel:{sensor}", Address(Class.sensors, sensor, ("config",)),
                            body, live)

    def set_wall_mode(self, bridge_id: str, sensor: str, devicemode: str) -> Receipt:
        live = self._device(bridge_id, Class.sensors, sensor, "ZLLSwitch")
        values = (live.get("config") or {}).get("devicemodevalues")
        if not isinstance(values, list) or "devicemode" not in (live.get("config") or {}):
            raise WriteRefused(Code.SHAPE, "not_a_wall_module", f"/sensors/{sensor} has no devicemode")
        if not isinstance(devicemode, str) or devicemode not in values:
            raise WriteRefused(Code.SHAPE, "devicemode", f"{devicemode!r}: one of {values}")
        return self._config(bridge_id, f"config:wall:{sensor}", Address(Class.sensors, sensor, ("config",)),
                            {"devicemode": devicemode}, live)

    def rename_sensor(self, bridge_id: str, sensor: str, name: str) -> Receipt:
        name = _name(name)
        live = self._device(bridge_id, Class.sensors, sensor)
        return self._config(bridge_id, f"config:sensor:{sensor}:name", Address(Class.sensors, sensor),
                            {"name": name}, live)
