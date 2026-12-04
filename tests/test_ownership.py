from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

import pytest

from hue_bridge_ui.core.address import Address, Class, Resource
from hue_bridge_ui.core.ownership import (
    Ownership,
    OwnershipContext,
    WriteKind,
    classify,
    ownership,
    permitted,
    write_kind,
)
from hue_bridge_ui.core import cleanup as cleanup_mod
from hue_bridge_ui.core import ownership as ownership_mod
from hue_bridge_ui.core.cleanup import CleanupProof, Predicate
from hue_bridge_ui.core.receipts import OpKind, OpOutcome, Receipt, ReceiptOp
from hue_bridge_ui.core.tag import make_tag, place_tag

OUR = "key:0a0a0a0a"
FOREIGN = "key:193f0277"


@dataclass
class FakeIndex:
    by: dict[tuple[str, Class, str], Receipt] = field(default_factory=dict)

    def lookup(self, bridge_id: str, cls: Class, id: str) -> Receipt | None:
        return self.by.get((bridge_id, cls, id))


def _receipt(res: Resource) -> Receipt:
    op = ReceiptOp(res.address, OpKind.create, None, dict(res.body), OpOutcome.ok)
    return Receipt("rc1", "B", "auto1", "2026-10-25T00:00:00", "ace", (op,))


def ctx(*with_receipt: Resource) -> OwnershipContext:
    idx = FakeIndex({("B", r.cls, r.id): _receipt(r) for r in with_receipt})
    return OwnershipContext(frozenset({OUR}), idx, "B")


# ---- the 8 resource classes, with a body builder ----------------------------------

def _named(cls: Class, tag: str | None, owner: str | None = None, **extra: Any) -> dict[str, Any]:
    body: dict[str, Any] = dict(extra)
    body["name"] = place_tag(cls, "auto", tag) if tag else "auto"
    if owner is not None:
        body["owner"] = owner
    return body


def rule(tag: str | None, owner: str | None) -> Resource:
    return Resource(Class.rules, "7", _named(Class.rules, tag, owner, conditions=[], actions=[]))


def scene(tag: str | None, owner: str | None) -> Resource:
    appdata: Mapping[str, Any] = {"version": 0, "data": ""}
    if tag:
        placed = place_tag(Class.scenes, appdata, tag)
        assert isinstance(placed, dict)
        appdata = placed
    return Resource(Class.scenes, "AbCdEfGh12345678", {"name": "Relax", "owner": owner or "", "appdata": appdata,
                                                        "lights": ["1"]})


def schedule(tag: str | None, owner: str | None) -> Resource:
    # a schedule has no owner field; its key leg is the command's generation token
    who = "key:sched@0a0a0a0a" if owner == OUR else "key:193f0277"
    return Resource(Class.schedules, "3", _named(Class.schedules, tag, None, command={
        "address": f"/api/{who}/sensors/9/state", "method": "PUT", "body": {"status": 1}}))


def clip_sensor(tag: str | None, owner: str | None) -> Resource:
    return Resource(Class.sensors, "9", _named(Class.sensors, tag, None, type="CLIPGenericStatus",
                                               uniqueid="XFD-mem-9"))


def zll_sensor(tag: str | None, owner: str | None) -> Resource:
    return Resource(Class.sensors, "65", _named(Class.sensors, tag, None, type="ZLLSwitch",
                                                uniqueid="00:17:88:01:0b:aa:bb:cc-02-fc00"))


def light(tag: str | None, owner: str | None) -> Resource:
    return Resource(Class.lights, "4", {"name": "Lamp", "state": {"on": True}})


def group(tag: str | None, owner: str | None) -> Resource:
    return Resource(Class.groups, "90", {"name": "Kitchen", "lights": ["4"], "action": {"on": True}})


def resourcelink(tag: str | None, owner: str | None) -> Resource:
    return Resource(Class.resourcelinks, "29236", _named(Class.resourcelinks, tag, owner, links=["/rules/7"]))


BUILDERS = {
    "rule": rule, "scene": scene, "schedule": schedule, "clip_sensor": clip_sensor,
    "zll_sensor": zll_sensor, "light": light, "group": group, "resourcelink": resourcelink,
}
SHARED_KINDS = {"zll_sensor", "light", "group"}


# ---- classification: every reachable (class, ownership) cell ---------------------------------

@pytest.mark.parametrize("kind", sorted(BUILDERS))
def test_classification_cells(kind: str) -> None:
    build = BUILDERS[kind]
    t = make_tag()
    if kind in SHARED_KINDS:
        assert ownership(build(None, None), ctx()) is Ownership.shared_unowned
        assert ownership(build(t, OUR), ctx()) is Ownership.shared_unowned  # a tag grants nothing here
        return
    ours = build(t, OUR)
    assert ownership(ours, ctx(ours)) is Ownership.ours
    assert ownership(build(t, FOREIGN), ctx()) is Ownership.recovered_claim  # tag without receipt
    assert ownership(build(None, FOREIGN), ctx()) is Ownership.foreign
    assert ownership(build(None, OUR), ctx()) is Ownership.foreign  # our owner token, no receipt, no tag


@pytest.mark.parametrize("kind", ["rule", "scene", "resourcelink"])
def test_receipt_but_foreign_owner_is_foreign_with_conflict(kind: str) -> None:
    t = make_tag()
    created = BUILDERS[kind](t, OUR)
    c = ctx(created)
    now = BUILDERS[kind](t, FOREIGN)  # same id, owner token now foreign
    v = classify(now, c)
    assert v.ownership is Ownership.foreign and v.conflict


@pytest.mark.parametrize("kind", ["rule", "scene", "schedule", "clip_sensor", "resourcelink"])
def test_receipt_but_tag_changed_is_foreign_with_conflict(kind: str) -> None:
    created = BUILDERS[kind](make_tag(), OUR)
    v = classify(BUILDERS[kind](make_tag(), OUR), ctx(created))
    assert v.ownership is Ownership.foreign and v.conflict


def test_foreign_key_renamed_schedule_to_our_tag_is_recovered_claim() -> None:
    t = make_tag()
    renamed = schedule(t, None)  # a foreign client renamed its schedule to carry our tag; no receipt
    assert ownership(renamed, ctx()) is Ownership.recovered_claim
    for k in WriteKind:
        assert not permitted(Ownership.recovered_claim, k, (), cls=Class.schedules)


def test_receipt_for_shared_resource_is_conflict() -> None:
    g = group(None, None)
    v = classify(g, ctx(g))
    assert v.ownership is Ownership.foreign and v.conflict


def test_daylight_and_untagged_clip_are_foreign() -> None:
    daylight = Resource(Class.sensors, "1", {"name": "Daylight", "type": "Daylight"})
    assert ownership(daylight, ctx()) is Ownership.foreign
    # a CLIP sensor whose uniqueid is set is still not physical
    assert ownership(clip_sensor(None, None), ctx()) is Ownership.foreign


def test_ref_placeholder_is_ours_pending() -> None:
    pending = Resource(Class.sensors, "$ref:mem1", {"name": "mem"})
    assert ownership(pending, ctx()) is Ownership.ours_pending


# ---- the 240-cell permission truth table: 6 ownerships × 5 write kinds × 8 classes ---------------
# (192 = 6 × 4 × 8, plus `device_config`)

# For each class, the (cls, subpath) a write of each kind addresses. `device_config` addresses the
# `device_config` rows: `lights/N` (name), `sensors/N/config` (a ZLL sensor's settings); elsewhere the resource.
_SUBS = {WriteKind.state: ("state",), WriteKind.structural: (), WriteKind.delete: (), WriteKind.foreign_delete: (),
         WriteKind.device_config: ()}
WRITE_TARGET: dict[str, tuple[Class, dict[WriteKind, tuple[str, ...]]]] = {
    "rule": (Class.rules, _SUBS),
    "scene": (Class.scenes, _SUBS),
    "schedule": (Class.schedules, _SUBS),
    "clip_sensor": (Class.sensors, {**_SUBS, WriteKind.structural: ("config",), WriteKind.device_config: ("config",)}),
    "zll_sensor": (Class.sensors, {**_SUBS, WriteKind.structural: ("config",), WriteKind.device_config: ("config",)}),
    "light": (Class.lights, _SUBS),
    "group": (Class.groups, {**_SUBS, WriteKind.state: ("action",)}),
    "resourcelink": (Class.resourcelinks, _SUBS),
}

T, F = True, False
_NONE = {c: F for c in WRITE_TARGET}
# Expected cell = the ownership table, base variant (no `field`, no `proof`). shared_unowned × state is ✓ only
# for lights/N/state and groups/N/action ("sensors/N/state (ours only)"). adopted × structural needs
# `field == "status"` and foreign_delete needs a proof: both are ✗ here and asserted in the variants below.
# device_config is ✓ ONLY on shared_unowned physical devices: lights and sensors (a sensor classifies
# shared_unowned only when it is ZLL/ZGP, so the clip_sensor × shared_unowned cell is unreachable through
# `classify`). Never on a group, never on ours / ours_pending / adopted / claim / foreign.
EXPECTED: dict[Ownership, dict[WriteKind, dict[str, bool]]] = {
    Ownership.ours: {**{k: {c: T for c in WRITE_TARGET} for k in WriteKind}, WriteKind.foreign_delete: _NONE,
                     WriteKind.device_config: _NONE},
    Ownership.ours_pending: {WriteKind.state: {c: T for c in WRITE_TARGET},
                             WriteKind.structural: {c: T for c in WRITE_TARGET},
                             WriteKind.delete: _NONE, WriteKind.foreign_delete: _NONE,
                             WriteKind.device_config: _NONE},
    Ownership.shared_unowned: {
        WriteKind.state: {c: c in ("light", "group") for c in WRITE_TARGET},
        WriteKind.structural: _NONE, WriteKind.delete: _NONE, WriteKind.foreign_delete: _NONE,
        WriteKind.device_config: {c: c in ("light", "zll_sensor", "clip_sensor") for c in WRITE_TARGET},
    },
    Ownership.adopted: {k: _NONE for k in WriteKind},
    Ownership.recovered_claim: {k: _NONE for k in WriteKind},
    Ownership.foreign: {k: _NONE for k in WriteKind},
}
CASES = [(o, k, c) for o in EXPECTED for k in WriteKind for c in WRITE_TARGET]


def test_case_count() -> None:
    assert set(EXPECTED) == set(Ownership) and len(Ownership) == 6 and len(WriteKind) == 5
    assert len(CASES) == 240


def test_device_config_cells() -> None:
    """The exact device_config column: shared_unowned lights/N, lights/N/config, sensors/N,
    sensors/N/config and nothing else, under any ownership."""
    sub = [(), ("config",), ("state",), ("action",)]
    for own in Ownership:
        for cls in Class:
            for s in sub:
                want = own is Ownership.shared_unowned and cls in (Class.lights, Class.sensors) \
                    and s in ((), ("config",))
                assert permitted(own, WriteKind.device_config, s, cls=cls) is want, (own, cls, s)


@pytest.mark.parametrize("own,kind,cname", CASES)
def test_truth_table(own: Ownership, kind: WriteKind, cname: str) -> None:
    cls, subs = WRITE_TARGET[cname]
    assert permitted(own, kind, subs[kind], cls=cls) is EXPECTED[own][kind][cname]


# ---- variants: `field` for adopted, `proof` for foreign_delete ----------------------------------

# minted through core's own constructor; un-annotated so the lint ("no function returning a
# CleanupProof outside core") stays exact for every other module
_proof = lambda addr, predicate, bridge="B": cleanup_mod._issue(  # noqa: E731
    bridge, addr, "f" * 64, "batch1", predicate)


@pytest.mark.parametrize("cname", list(WRITE_TARGET))
@pytest.mark.parametrize("fld", ["status", "name", "conditions", None])
def test_adopted_structural_status_only_on_rules_and_schedules(cname: str, fld: str | None) -> None:
    cls, subs = WRITE_TARGET[cname]
    want = fld == "status" and cname in ("rule", "schedule")
    assert permitted(Ownership.adopted, WriteKind.structural, subs[WriteKind.structural], cls=cls, field=fld) is want
    for k in (WriteKind.state, WriteKind.delete):  # `field` never opens another kind
        assert not permitted(Ownership.adopted, k, subs[k], cls=cls, field="status")


@pytest.mark.parametrize("own", list(Ownership))
@pytest.mark.parametrize("pred", list(Predicate))
def test_foreign_delete_needs_the_ownerships_predicate(own: Ownership, pred: Predicate) -> None:
    addr = Address(Class.rules, "7")
    want = (own is Ownership.foreign and pred in (Predicate.zombie_rule, Predicate.orphan_virtual)) or \
        (own is Ownership.adopted and pred is Predicate.retired_adopted)
    assert permitted(own, WriteKind.foreign_delete, (), cls=Class.rules, proof=_proof(addr, pred),
                     target=addr, bridge_id="B") is want


def test_foreign_delete_proof_is_for_this_address_and_bridge() -> None:
    addr = Address(Class.sensors, "12")
    good = _proof(addr, Predicate.orphan_virtual)
    kw = {"cls": Class.sensors, "proof": good}
    assert permitted(Ownership.foreign, WriteKind.foreign_delete, (), target=addr, bridge_id="b", **kw)
    assert not permitted(Ownership.foreign, WriteKind.foreign_delete, (), target=Address(Class.sensors, "13"),
                         bridge_id="B", **kw)
    assert not permitted(Ownership.foreign, WriteKind.foreign_delete, (), target=addr, bridge_id="OTHER", **kw)
    assert not permitted(Ownership.foreign, WriteKind.foreign_delete, (), target=None, bridge_id="B", **kw)
    assert not permitted(Ownership.foreign, WriteKind.foreign_delete, (), cls=Class.sensors, target=addr,
                         bridge_id="B")
    # a proof never widens an ordinary delete
    assert not permitted(Ownership.foreign, WriteKind.delete, (), target=addr, bridge_id="B", **kw)


def test_cleanup_proof_is_constructible_only_in_core() -> None:
    with pytest.raises(TypeError, match="only by hue_bridge_ui.core.cleanup"):
        CleanupProof("B", Address(Class.rules, "1"), "f" * 64, "batch1", Predicate.zombie_rule)
    with pytest.raises(TypeError):
        CleanupProof("B", Address(Class.rules, "1"), "f" * 64, "batch1", Predicate.zombie_rule, object())


def test_replaced_proof_is_rejected() -> None:
    """`dataclasses.replace()` must not mint a proof for another address/bridge/predicate."""
    import dataclasses
    addr = Address(Class.rules, "7")
    good = _proof(addr, Predicate.zombie_rule)
    other = Address(Class.rules, "8")
    for change in ({"address": other}, {"bridge_id": "OTHER"}, {"predicate": Predicate.orphan_virtual}):
        with pytest.raises(TypeError):
            dataclasses.replace(good, **change)  # type: ignore[arg-type]
    # a field swapped behind the frozen guard fails the one predicate
    forged = _proof(addr, Predicate.zombie_rule)
    object.__setattr__(forged, "address", other)
    assert not cleanup_mod.genuine(forged)
    assert not permitted(Ownership.foreign, WriteKind.foreign_delete, (), cls=Class.rules, proof=forged,
                         target=other, bridge_id="B")
    assert permitted(Ownership.foreign, WriteKind.foreign_delete, (), cls=Class.rules, proof=good,
                     target=addr, bridge_id="B")


def test_look_alike_proof_is_rejected() -> None:
    """An object with matching attributes is not a proof."""
    from types import SimpleNamespace
    addr = Address(Class.rules, "7")
    good = _proof(addr, Predicate.zombie_rule)
    fake = SimpleNamespace(bridge_id="B", address=addr, fingerprint="f" * 64, batch_id="batch1",
                           predicate=Predicate.zombie_rule, _seal=good._seal)
    assert not permitted(Ownership.foreign, WriteKind.foreign_delete, (), cls=Class.rules,
                         proof=fake, target=addr, bridge_id="B")  # type: ignore[arg-type]
    assert not cleanup_mod.genuine(fake)


def test_permits_is_the_one_table() -> None:
    assert ownership_mod.permits is permitted


def test_write_kind_never_yields_foreign_delete() -> None:
    for m in ("PUT", "POST", "DELETE"):
        for a in (Address(Class.rules, "1"), Address(Class.sensors, "1", ("state",))):
            assert write_kind(m, a) is not WriteKind.foreign_delete


def test_shared_state_only_through_state_subpaths() -> None:
    assert not permitted(Ownership.shared_unowned, WriteKind.state, ("config",), cls=Class.lights)
    assert not permitted(Ownership.shared_unowned, WriteKind.state, ("state",), cls=Class.groups)


def test_ours_pending_cannot_be_deleted() -> None:
    assert permitted(Ownership.ours_pending, WriteKind.structural, (), cls=Class.sensors)
    assert not permitted(Ownership.ours_pending, WriteKind.delete, (), cls=Class.sensors)


def test_ours_pending_never_device_config() -> None:
    """The old `ours_pending` arm (`kind is not delete`) would default-permit it."""
    for cls in Class:
        assert not permitted(Ownership.ours_pending, WriteKind.device_config, ("config",), cls=cls)
        assert not permitted(Ownership.ours_pending, WriteKind.device_config, (), cls=cls)


@pytest.mark.parametrize(
    "method,addr,kind",
    [
        ("PUT", Address(Class.lights, "1", ("state",)), WriteKind.state),
        ("PUT", Address(Class.groups, "1", ("action",)), WriteKind.state),
        ("PUT", Address(Class.sensors, "1", ("state",)), WriteKind.state),
        ("PUT", Address(Class.sensors, "1", ("config",)), WriteKind.structural),
        ("PUT", Address(Class.rules, "1"), WriteKind.structural),
        ("POST", Address(Class.rules, "1"), WriteKind.structural),
        ("DELETE", Address(Class.rules, "1"), WriteKind.delete),
    ],
)
def test_write_kind(method: str, addr: Address, kind: WriteKind) -> None:
    assert write_kind(method, addr) is kind


# ---- entertainment configurations and their v1 mirrors ---

_CFG = "0d521b23-f55a-47cd-bf66-0de09f8318fb"


def ent_cfg(tag: str | None) -> Resource:
    name = "Living Room TV" if tag is None else place_tag(Class.entertainment_configuration, "fx", tag)
    return Resource(Class.entertainment_configuration, _CFG, {"metadata": {"name": name}, "light_services": [],
                                                              "id_v1": "/groups/200"})


def ent_group(lights: list[str] | None = None) -> Resource:
    # the fixture bridge's shape: v1 group 200, type Entertainment, class TV
    return Resource(Class.groups, "200", {"name": "Living Room TV", "type": "Entertainment", "class": "TV",
                                          "lights": lights or [], "action": {"on": False}})


def mirror_ctx(cfg: Resource, *with_receipt: Resource) -> OwnershipContext:
    c = ctx(*with_receipt)
    return OwnershipContext(c.our_key_tokens, c.receipts, c.bridge_id, c.view, {"200": cfg})


def test_entertainment_configuration_cells() -> None:
    t = make_tag()
    ours = ent_cfg(t)
    assert ownership(ours, ctx(ours)) is Ownership.ours
    assert ownership(ent_cfg(t), ctx()) is Ownership.recovered_claim
    assert ownership(ent_cfg(None), ctx()) is Ownership.foreign
    other = classify(ent_cfg(make_tag()), ctx(ours))  # receipt, live tag differs
    assert other.ownership is Ownership.foreign and other.conflict


def test_foreign_entertainment_group_is_foreign_not_shared() -> None:
    # grounded: step 2 once classed groups/200 shared_unowned and permitted groups/200/action
    g = ent_group(["3", "5"])
    assert ownership(g, mirror_ctx(ent_cfg(None))) is Ownership.foreign
    assert ownership(g, ctx()) is Ownership.foreign  # no v2 resource known: foreign, fail closed
    for k in WriteKind:
        for sub in ((), ("action",), ("state",)):
            assert not permitted(ownership(g, mirror_ctx(ent_cfg(None))), k, sub, cls=Class.groups)


def test_our_entertainment_group_mirrors_its_v2_ownership() -> None:
    t = make_tag()
    ours = ent_cfg(t)
    assert ownership(ent_group(), mirror_ctx(ours, ours)) is Ownership.ours
    assert ownership(ent_group(), mirror_ctx(ent_cfg(t))) is Ownership.recovered_claim


def test_ordinary_group_still_shared() -> None:
    assert ownership(group(None, None), mirror_ctx(ent_cfg(None))) is Ownership.shared_unowned


ENT_WRITES = [
    ("POST", None, WriteKind.structural),
    ("PUT", {"action": "start"}, WriteKind.state),
    ("PUT", {"action": "stop"}, WriteKind.state),
    ("PUT", {"metadata": {"name": "x"}}, WriteKind.structural),
    ("PUT", {"action": "start", "metadata": {}}, WriteKind.structural),
    ("PUT", None, WriteKind.structural),
    ("DELETE", None, WriteKind.delete),
]


@pytest.mark.parametrize("method,body,kind", ENT_WRITES)
def test_entertainment_write_kind(method: str, body: dict[str, object] | None, kind: WriteKind) -> None:
    assert write_kind(method, Address(Class.entertainment_configuration, _CFG), body) is kind


@pytest.mark.parametrize("own", list(Ownership))
@pytest.mark.parametrize("method,body,kind", ENT_WRITES)
def test_entertainment_truth_table(own: Ownership, method: str, body: dict[str, object] | None,
                                   kind: WriteKind) -> None:
    # every write on a foreign/claim/shared configuration refuses; ours permits all four (the v2 allowlist
    # in refs.check_v2_write narrows the bodies); ours_pending: structural/state, never delete
    got = permitted(own, kind, (), cls=Class.entertainment_configuration)
    want = {Ownership.ours: True, Ownership.ours_pending: kind is not WriteKind.delete}.get(own, False)
    assert got is want
