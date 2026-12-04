"""What "ours" means. The only definition in the repo.

`classify()` runs decision procedure and also reports the
`ownership_conflict` flag; `ownership()` is the plain projection. Write
permission is the pure table `permitted(ownership, write_kind, subpath)`.

a v2 `entertainment_configuration` is
`ours` iff receipt match and the tag is the suffix of `metadata.name` (no
`owner` leg on v2). A v1 `groups/<n>` whose `type == Entertainment` is the v1
mirror of one: it is resolved to that v2 resource (`OwnershipContext.v2_mirrors`,
keyed by the v1 group id) BEFORE the shared-structural step, so a foreign
entertainment group is `foreign`, never `shared_unowned`; no mirror = `foreign`.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import Enum, StrEnum
from typing import Protocol, assert_never

from hue_bridge_ui.core.address import Address, Class, Resource, key_token
from hue_bridge_ui.core.adopt import AdoptionIndex, NoAdoptions, adoption_legs
from hue_bridge_ui.core.cleanup import CleanupProof, Predicate, genuine
from hue_bridge_ui.core.receipts import ReceiptIndex
from hue_bridge_ui.core.tag import tag_check

__all__ = [
    "OUR_SCHEDULE_LABELS",
    "OWNER_BEARING",
    "Ownership",
    "OwnershipContext",
    "OwnershipVerdict",
    "ResourceView",
    "WriteKind",
    "classify",
    "is_physical_sensor",
    "ownership",
    "permits",
    "permitted",
    "write_kind",
]


class Ownership(StrEnum):
    ours = "ours"
    ours_pending = "ours_pending"
    shared_unowned = "shared_unowned"
    # a foreign resource Hue Bridge UI took responsibility for without owning it. Only an
    # `adopt` op creates one; `classify()` checks its arm first (`core.adopt`).
    adopted = "adopted"
    recovered_claim = "recovered_claim"
    foreign = "foreign"


class WriteKind(StrEnum):
    state = "state"
    structural = "structural"
    delete = "delete"
    # a device setting on a shared_unowned physical device. Assigned by the
    # WRITER, never by `write_kind()`, and only for address + key list.
    device_config = "device_config"
    # a DELETE on a non-ours resource, legal only with a `CleanupProof`. Never
    # returned by `write_kind()` (a DELETE is `delete`); only the foreign-delete door asks for it.
    foreign_delete = "foreign_delete"


# a schedule's owner leg is the label of the generation token in its `command.address`
# (dedicated `hue_bridge_ui#sched` key,; `{web}` only under the fallback).
OUR_SCHEDULE_LABELS: frozenset[str] = frozenset({"sched"})
# Classes whose v1 body carries an `owner` field (measured).
OWNER_BEARING: frozenset[Class] = frozenset({Class.scenes, Class.rules, Class.resourcelinks})
_SHARED_STRUCTURAL: frozenset[Class] = frozenset({Class.lights, Class.groups})
_PHYSICAL_SENSOR_PREFIXES = ("ZLL", "ZGP")


class ResourceView(Protocol):
    """Read access to the live (tokenised) bridge, for the target-ownership rule."""

    def get(self, addr: Address) -> Resource | None: ...


@dataclass(frozen=True, slots=True)
class _EmptyView:
    def get(self, addr: Address) -> Resource | None:
        return None


@dataclass(frozen=True, slots=True)
class MappingView:
    """A `ResourceView` over an in-memory `{(cls, id): Resource}` mapping."""

    resources: Mapping[tuple[Class, str], Resource]

    def get(self, addr: Address) -> Resource | None:
        return self.resources.get((addr.cls, addr.id))


@dataclass(frozen=True, slots=True)
class OwnershipContext:
    """`our_key_tokens` are tokenised owner values (`key:<label-or-hmac8>`), never raw keys."""

    our_key_tokens: frozenset[str]
    receipts: ReceiptIndex
    bridge_id: str
    view: ResourceView = field(default_factory=_EmptyView)
    # v1 entertainment group id -> its v2 entertainment_configuration (matched by `id_v1`)
    v2_mirrors: Mapping[str, Resource] = field(default_factory=dict)
    # the live `adopt` ops; empty for every caller that predates adoption
    adoptions: AdoptionIndex = field(default_factory=NoAdoptions)


@dataclass(frozen=True, slots=True)
class OwnershipVerdict:
    ownership: Ownership
    conflict: bool = False
    reason: str = ""


def is_physical_sensor(resource: Resource) -> bool:
    if resource.cls is not Class.sensors:
        return False
    stype = resource.body.get("type")
    uniqueid = resource.body.get("uniqueid")
    return (
        isinstance(stype, str)
        and stype.startswith(_PHYSICAL_SENSOR_PREFIXES)
        and isinstance(uniqueid, str)
        and uniqueid != ""
    )


class _Shape(Enum):
    """The resource's structural position in procedure."""

    pending = "pending"  # `$ref` placeholder inside an uninstalled plan
    shared = "shared"  # lights, groups, ZLL/ZGP sensors
    owner_tagged = "owner_tagged"  # scenes, rules, resourcelinks: owner + tag legs
    tag_only = "tag_only"  # CLIP sensors, schedules, v2 entertainment configurations: tag leg only
    entertainment_mirror = "entertainment_mirror"  # v1 group of type Entertainment: judged as its v2 resource
    untaggable = "untaggable"  # config, Daylight and any other non-taggable thing


def _shape(resource: Resource) -> _Shape:
    if resource.id.startswith("$ref:"):
        return _Shape.pending
    if resource.cls is Class.groups and resource.body.get("type") == "Entertainment":
        return _Shape.entertainment_mirror  # ahead of the shared step
    if resource.cls in _SHARED_STRUCTURAL or is_physical_sensor(resource):
        return _Shape.shared
    if resource.cls in OWNER_BEARING:
        return _Shape.owner_tagged
    if resource.cls in (Class.sensors, Class.schedules, Class.entertainment_configuration):
        return _Shape.tag_only
    return _Shape.untaggable


def _schedule_key_leg(resource: Resource) -> bool:
    cmd = resource.body.get("command")
    tok = key_token(cmd.get("address")) if isinstance(cmd, Mapping) else None
    return tok is not None and tok[0] in OUR_SCHEDULE_LABELS


def classify(resource: Resource, ctx: OwnershipContext) -> OwnershipVerdict:
    """first match wins: adopted (before the receipt-conflict arm) → receipt match →
    shared structural → tag-only → foreign."""
    adopt = ctx.adoptions.adoption(ctx.bridge_id, resource.cls, resource.id)
    if adopt is not None:
        failed = adoption_legs(resource, adopt)
        if not failed:
            return OwnershipVerdict(Ownership.adopted, reason="adopt op: owner+pre_image+status")
        return OwnershipVerdict(Ownership.foreign, True, "adopted_drift: " + ",".join(failed))
    receipt = ctx.receipts.lookup(ctx.bridge_id, resource.cls, resource.id)
    has_receipt = receipt is not None
    owner = resource.body.get("owner")
    owner_leg = isinstance(owner, str) and owner in ctx.our_key_tokens
    tag_leg = tag_check(resource, receipt)  # with receipt: equals the receipt's tag
    bare_tag = tag_check(resource, None)
    shape = _shape(resource)

    match shape:
        case _Shape.pending:
            return OwnershipVerdict(Ownership.ours_pending, reason="$ref placeholder")
        case _Shape.entertainment_mirror:
            mirror = ctx.v2_mirrors.get(resource.id)
            if mirror is None or mirror.cls is not Class.entertainment_configuration:
                return OwnershipVerdict(Ownership.foreign, reason="entertainment group without its v2 resource")
            v = classify(mirror, ctx)
            return OwnershipVerdict(v.ownership, v.conflict, "v1 mirror of v2: " + v.reason)
        case _Shape.owner_tagged:
            if has_receipt:
                if owner_leg and tag_leg:
                    return OwnershipVerdict(Ownership.ours, reason="receipt+owner+tag")
                failed = [n for n, ok in (("owner", owner_leg), ("tag", tag_leg)) if not ok]
                return OwnershipVerdict(Ownership.foreign, True, "receipt but leg failed: " + ",".join(failed))
            if bare_tag:
                return OwnershipVerdict(Ownership.recovered_claim, reason="tag without receipt")
            return OwnershipVerdict(Ownership.foreign, reason="no receipt, no tag")
        case _Shape.tag_only:
            if has_receipt:
                # a schedule also needs the key leg (its command runs as one of our keys)
                key_leg = resource.cls is not Class.schedules or _schedule_key_leg(resource)
                if tag_leg and key_leg:
                    return OwnershipVerdict(Ownership.ours, reason="receipt+tag" + ("+key" if
                                                                                  resource.cls is Class.schedules else ""))
                failed = [n for n, ok in (("tag", tag_leg), ("key", key_leg)) if not ok]
                return OwnershipVerdict(Ownership.foreign, True, "receipt but leg failed: " + ",".join(failed))
            if bare_tag:
                return OwnershipVerdict(Ownership.recovered_claim, reason="tag without receipt")
            return OwnershipVerdict(Ownership.foreign, reason="no receipt, no tag")
        case _Shape.shared:
            if has_receipt:
                # A creation receipt for a light/group/physical sensor cannot be ours (we never
                # create them); step 1 says any failed leg is foreign + conflict, never silently ours.
                return OwnershipVerdict(Ownership.foreign, True, "receipt for a shared structural resource")
            return OwnershipVerdict(Ownership.shared_unowned, reason="shared structural class")
        case _Shape.untaggable:
            if has_receipt:
                return OwnershipVerdict(Ownership.foreign, True, "receipt for an untaggable resource")
            return OwnershipVerdict(Ownership.foreign, reason="untaggable, not shared")
        case _:
            assert_never(shape)


def ownership(resource: Resource, ctx: OwnershipContext) -> Ownership:
    return classify(resource, ctx).ownership


_STATE_SUBPATHS: frozenset[tuple[Class, tuple[str, ...]]] = frozenset(
    {
        (Class.lights, ("state",)),
        (Class.groups, ("action",)),
        (Class.sensors, ("state",)),
    }
)


def write_kind(method: str, addr: Address, body: Mapping[str, object] | None = None) -> WriteKind:
    """`state` = PUT to lights/N/state, groups/N/action, sensors/N/state, and a v2 PUT whose body is
    exactly `{action}` on an entertainment configuration; DELETE = delete; else structural."""
    m = method.upper()
    if m == "DELETE":
        return WriteKind.delete
    if addr.cls is Class.entertainment_configuration:
        is_action = m == "PUT" and body is not None and set(body) == {"action"}
        return WriteKind.state if is_action else WriteKind.structural
    if m == "PUT" and (addr.cls, addr.subpath) in _STATE_SUBPATHS:
        return WriteKind.state
    return WriteKind.structural


_SHARED_STATE_TARGETS: frozenset[tuple[Class, tuple[str, ...]]] = frozenset(
    {(Class.lights, ("state",)), (Class.groups, ("action",))}
)
# The resources a device_config write may address: a physical device itself or its `config`.
# Lights and sensors only (a sensor is shared_unowned only when it is ZLL/ZGP, i.e. physical);
# a group is shared_unowned but is not a device. The key list is the writer's.
_DEVICE_CONFIG_TARGETS: frozenset[tuple[Class, tuple[str, ...]]] = frozenset(
    {(Class.lights, ()), (Class.lights, ("config",)), (Class.sensors, ()), (Class.sensors, ("config",))}
)


_ADOPTED_STATUS_CLASSES: frozenset[Class] = frozenset({Class.rules, Class.schedules})
_FOREIGN_DELETE_PREDICATES: dict[Ownership, frozenset[Predicate]] = {
    Ownership.adopted: frozenset({Predicate.retired_adopted}),
    Ownership.foreign: frozenset({Predicate.zombie_rule, Predicate.orphan_virtual}),
}


def _proof_holds(own: Ownership, proof: CleanupProof | None, target: Address | None, bridge_id: str | None) -> bool:
    """The one foreign-delete authorization predicate: a genuine proof (`cleanup.genuine`: the exact
    type and an intact seal) for this target, this bridge and a predicate the ownership allows."""
    return (genuine(proof) and target is not None and bridge_id is not None
            and proof.address == target.resource and proof.bridge_id == bridge_id.upper()
            and proof.predicate in _FOREIGN_DELETE_PREDICATES.get(own, frozenset()))


def permitted(own: Ownership, kind: WriteKind, subpath: tuple[str, ...], *, cls: Class,
              field: str | None = None, proof: CleanupProof | None = None,
              target: Address | None = None, bridge_id: str | None = None) -> bool:
    """The / (Ownership × WriteKind) table.

    `ours` delete still needs typed confirmation upstream (non-revertible).
    `ours_pending` is write-permitted only inside the plan that created it; it
    does not exist on the bridge yet, so it cannot be deleted.
    `shared_unowned` state writes are limited to `lights/N/state` and
    `groups/N/action`: `sensors/N/state` is "ours only", which is why the
    class is a required keyword (a bare subpath cannot tell a ZLL sensor's
    `state` from a light's).
    `device_config` is permitted on `shared_unowned` physical devices only
    (lights, ZLL/ZGP sensors), never on anything we own, claim or don't own.
    `adopted`: structural write of `field == "status"` on rules and schedules only.
    `foreign_delete` (adopted, foreign): only with a `CleanupProof` for `target` on `bridge_id`
    whose predicate is the one the ownership allows; never for any other ownership.
    """
    if kind is WriteKind.foreign_delete:
        return own in _FOREIGN_DELETE_PREDICATES and _proof_holds(own, proof, target, bridge_id)
    match own:
        case Ownership.ours:
            return kind is not WriteKind.device_config
        case Ownership.ours_pending:
            return kind in (WriteKind.state, WriteKind.structural)
        case Ownership.shared_unowned:
            if kind is WriteKind.device_config:
                return (cls, subpath) in _DEVICE_CONFIG_TARGETS
            return kind is WriteKind.state and (cls, subpath) in _SHARED_STATE_TARGETS
        case Ownership.adopted:
            return kind is WriteKind.structural and field == "status" and cls in _ADOPTED_STATUS_CLASSES
        case Ownership.recovered_claim | Ownership.foreign:
            return False
        case _:
            assert_never(own)


# names the table `permits()`: the same function, one definition.
permits = permitted
