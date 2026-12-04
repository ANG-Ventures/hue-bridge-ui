"""Foreign-delete proofs. The only definition of `CleanupProof`.

A `CleanupProof` is the argument `permits()` needs for `WriteKind.foreign_delete`. It can be
constructed only through this module (`_issue`, called by `recheck()`): a direct
`CleanupProof(...)` call raises. The seal is an HMAC over every field under a per-process key, so
`dataclasses.replace()` (which re-runs `__init__` with the old seal) raises, and a field swapped
behind the frozen guard fails `genuine()`, the one test of what a valid proof is.

The three predicates (`zombie_rule`, `orphan_virtual`,
`retired_adopted`), `fingerprint()`, `cascade_set()`, the dry-run list (`dry_run`, `digest`), and
`recheck()`, the ONLY caller of `_issue`. They are pure functions of a bridge snapshot
(`{(cls, id): Resource}`, tokenised) and an ownership function; the door (`hue_bridge_ui/cleanup/`) supplies both.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Any, TypeGuard

from hue_bridge_ui.core.address import Address, Class, Resource, canonical, parse

__all__ = ["CLIP_GENERIC", "IMPLICIT", "CleanupProof", "OrderCycle", "Predicate", "RecheckFailed", "RefIndex", "Row",
           "View", "cascade_set", "confirmation", "digest", "dry_run", "fingerprint", "genuine", "order",
           "orphan_virtual", "recheck", "ref_index", "retired_adopted", "zombie_rule"]


class Predicate(StrEnum):
    zombie_rule = "zombie_rule"
    orphan_virtual = "orphan_virtual"
    retired_adopted = "retired_adopted"


_KEY = secrets.token_bytes(32)  # per process: a proof never outlives the run that re-checked it


def _mac(bridge_id: str, address: Address, fingerprint: str, batch_id: str, predicate: str) -> bytes:
    msg = "\x1f".join((bridge_id, address.cls.value, address.id, "/".join(address.subpath),
                        fingerprint, batch_id, predicate)).encode()
    return hmac.new(_KEY, msg, hashlib.sha256).digest()


@dataclass(frozen=True, slots=True)
class CleanupProof:
    bridge_id: str
    address: Address
    fingerprint: str
    batch_id: str
    predicate: Predicate
    _seal: bytes = field(default=b"", repr=False, compare=False)

    def __post_init__(self) -> None:
        if not genuine(self):
            raise TypeError("CleanupProof is constructible only by hue_bridge_ui.core.cleanup.recheck()")


def genuine(proof: object) -> TypeGuard[CleanupProof]:
    """THE definition of a valid proof: a real `CleanupProof` whose seal covers its current fields."""
    if type(proof) is not CleanupProof:
        return False
    try:
        want = _mac(proof.bridge_id, proof.address, proof.fingerprint, proof.batch_id, str(proof.predicate))
    except (AttributeError, TypeError):
        return False
    return isinstance(proof._seal, bytes) and hmac.compare_digest(proof._seal, want)


def _issue(bridge_id: str, address: Address, fingerprint: str, batch_id: str,
           predicate: Predicate) -> CleanupProof:
    """The one constructor. Called by `recheck()` after its re-check passed."""
    b, a = bridge_id.upper(), address.resource
    return CleanupProof(b, a, fingerprint, batch_id, predicate, _mac(b, a, fingerprint, batch_id, str(predicate)))


# ================================================================== cleanup

if TYPE_CHECKING:
    from hue_bridge_ui.core.ownership import Ownership

CLIP_GENERIC: tuple[str, ...] = ("CLIPGenericStatus", "CLIPGenericFlag")
View = Mapping[tuple[Class, str], Resource]
# target resource -> every (referrer, where) naming it: rule conditions + actions, schedule commands,
# resourcelink links, scene/group membership. Built from ALL resources, foreign links included.
RefIndex = Mapping[Address, tuple[tuple[Address, str], ...]]
OwnerOf = Callable[[Resource], "Ownership"]
# class order of a batch, the TIE-BREAK of `order()` (which sorts by reference dependency first): a bundle before
# its rules, rules before their sensors
BATCH_ORDER: tuple[Class, ...] = (Class.resourcelinks, Class.rules, Class.schedules, Class.sensors, Class.scenes)
# resources that exist on every bridge but are absent from the full dump (group 0 = all lights; engine/api.py)
IMPLICIT: frozenset[tuple[Class, str]] = frozenset({(Class.groups, "0")})


def ref_index(view: View) -> dict[Address, tuple[tuple[Address, str], ...]]:
    """Every reference on the bridge, keyed by target. An unparseable resource raises `RefsError`: a
    reference the index cannot see would make an orphan look unreferenced (fail closed)."""
    from hue_bridge_ui.core.refs import refs
    out: dict[Address, list[tuple[Address, str]]] = {}
    for res in view.values():
        for ref in refs(res):
            out.setdefault(ref.addr.resource, []).append((res.address, ref.where))
    return {k: tuple(sorted(v, key=lambda x: (canonical(x[0]), x[1]))) for k, v in out.items()}


def zombie_rule(res: Resource, own: Ownership, idx: RefIndex, view: View) -> bool:
    """A foreign rule, status `resourcedeleted`, `recycle:false`, naming >= 1 address absent live, and
    named by nothing (a zombie a resourcelink still links is a trap, never a row)."""
    from hue_bridge_ui.core.ownership import Ownership
    from hue_bridge_ui.core.refs import refs
    if res.cls is not Class.rules or own is not Ownership.foreign:
        return False
    if res.body.get("status") != "resourcedeleted" or res.body.get("recycle") is not False:
        return False
    if idx.get(res.address):
        return False
    return any((r.addr.cls, r.addr.id) not in view for r in refs(res)
               if r.addr.cls is not Class.config and (r.addr.cls, r.addr.id) not in IMPLICIT)


def orphan_virtual(res: Resource, own: Ownership, idx: RefIndex) -> bool:
    """A foreign `CLIPGenericStatus`/`CLIPGenericFlag` sensor no rule condition or action, schedule command,
    resourcelink or group names."""
    from hue_bridge_ui.core.ownership import Ownership
    if res.cls is not Class.sensors or res.body.get("type") not in CLIP_GENERIC or own is not Ownership.foreign:
        return False
    return not idx.get(res.address)


def retired_adopted(res: Resource, own: Ownership, kept: Collection[Address]) -> bool:
    """An adopted resource of an import record in state `kept`; never a scene. Its
    referrers are judged by `recheck()` against the batch (the bundle and the rules retire together)."""
    from hue_bridge_ui.core.ownership import Ownership
    return own is Ownership.adopted and res.cls is not Class.scenes and res.address in kept


def _holds(pred: Predicate, res: Resource, own: Ownership, idx: RefIndex, view: View,
           kept: Collection[Address]) -> bool:
    match pred:
        case Predicate.zombie_rule:
            return zombie_rule(res, own, idx, view)
        case Predicate.orphan_virtual:
            return orphan_virtual(res, own, idx)
        case Predicate.retired_adopted:
            return retired_adopted(res, own, kept)


def _strip(body: Any, fields: frozenset[str], prefix: str = "") -> Any:
    from hue_bridge_ui.core.volatility import ignored
    if not isinstance(body, Mapping):
        return body
    out = {}
    for k, v in body.items():
        p = f"{prefix}.{k}" if prefix else str(k)
        if not ignored(p, fields):
            out[str(k)] = _strip(v, fields, p)
    return out


def fingerprint(res: Resource) -> str:
    """SHA-256 of the canonical tokenised body minus the volatile fields (`VOLATILE_V1` foreign_diff: a
    rule's counters, a sensor's `lastupdated`, physical readings). `VOLATILE_V2` only adds an ours
    one-shot schedule's `status`, which no foreign-delete row can be. Any other change moves it."""
    from hue_bridge_ui.core.volatility import Role, volatile_fields
    body = _strip(dict(res.body), volatile_fields(res, Role.foreign_diff))
    blob = json.dumps([res.cls.value, res.id, body], sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(blob.encode()).hexdigest()


def cascade_set(addr: Address, view: View) -> frozenset[Address]:
    """What deleting `addr` garbage-collects: for a resourcelink, every linked `recycle:true` resource no
    OTHER resourcelink (any owner) links (measured 4.0 `rlink_cascade`). Empty for any other class."""
    link = view.get((addr.cls, addr.id))
    if addr.cls is not Class.resourcelinks or link is None:
        return frozenset()
    held: set[Address] = set()
    for (c, i), other in view.items():
        if c is Class.resourcelinks and i != addr.id:
            held |= {_link(x) for x in other.body.get("links") or [] if isinstance(x, str)}
    out = set()
    for x in link.body.get("links") or []:
        a = _link(x) if isinstance(x, str) else None
        res = view.get((a.cls, a.id)) if a is not None else None
        if a is not None and res is not None and res.body.get("recycle") is True and a not in held:
            out.add(a)
    return frozenset(out)


def _link(text: str) -> Address:
    return parse(text).resource


@dataclass(frozen=True, slots=True)
class Row:
    """One dry-run row: `(bridge_id, class, id, predicate, fingerprint, default)`, plus the
    resource name for display and the cascade set (canonical addresses) of a resourcelink row."""

    bridge_id: str
    cls: Class
    id: str
    predicate: Predicate
    fingerprint: str
    default: bool
    name: str = ""
    cascade: tuple[str, ...] = ()

    @property
    def address(self) -> Address:
        return Address(self.cls, self.id)

    def as_json(self) -> dict[str, Any]:
        return {"bridge_id": self.bridge_id, "cls": self.cls.value, "id": self.id, "predicate": self.predicate.value,
                "fingerprint": self.fingerprint, "default": self.default, "name": self.name,
                "cascade": list(self.cascade)}

    @classmethod
    def from_json(cls, d: Mapping[str, Any]) -> Row:
        return cls(str(d["bridge_id"]), Class(d["cls"]), str(d["id"]), Predicate(d["predicate"]),
                   str(d["fingerprint"]), bool(d["default"]), str(d.get("name", "")),
                   tuple(str(x) for x in d.get("cascade", ())))


def _order(row: Row) -> tuple[int, int, str]:
    return (BATCH_ORDER.index(row.cls) if row.cls in BATCH_ORDER else len(BATCH_ORDER), len(row.id), row.id)


class OrderCycle(ValueError):
    """Batch rows that reference each other in a cycle: no DELETE order leaves every referrer gone first."""

    def __init__(self, rows: Sequence[Row]) -> None:
        super().__init__("reference cycle: " + ", ".join(canonical(r.address) for r in rows))
        self.rows = tuple(rows)


def order(rows: Sequence[Row], view: View) -> list[Row]:
    """`rows` in reference-dependency order on `view`: every batch row that names another goes before it (a
    schedule commanding a rule deletes before the rule; a bundle before what it links). Ties keep the class
    order. A cycle among the rows raises `OrderCycle`."""
    idx = ref_index(view)
    by = {r.address: r for r in rows}
    before: dict[Address, set[Address]] = {a: set() for a in by}  # row -> batch rows that must go first
    for a in by:
        before[a] |= {ref for ref, _ in idx.get(a, ()) if ref in by and ref != a}
        # a link's DELETE garbage-collects its cascade victims, so every batch row naming a victim goes before the
        # LINK, not merely before the victim; the link's other victims go with it, so a victim
        # naming a victim is no edge
        victims = cascade_set(a, view)
        for v in victims:
            before[a] |= {ref for ref, _ in idx.get(v, ()) if ref in by and ref != a and ref not in victims}
    out: list[Row] = []
    left = dict(before)
    while left:
        ready = sorted((by[a] for a, deps in left.items() if not deps), key=_order)
        if not ready:
            raise OrderCycle(sorted((by[a] for a in left), key=_order))
        nxt = ready[0]
        out.append(nxt)
        del left[nxt.address]
        for deps in left.values():
            deps.discard(nxt.address)
    return out


def dry_run(bridge_id: str, view: View, owner_of: OwnerOf, kept: Collection[Address] = ()) -> list[Row]:
    """Every resource one of the three predicates holds for, in batch order. Zombie and retired rows are
    ticked by default, orphans are not (off-bridge readers are invisible)."""
    idx = ref_index(view)
    rows = []
    for res in view.values():
        own = owner_of(res)
        for pred in Predicate:
            if _holds(pred, res, own, idx, view, kept):
                name = res.body.get("name")
                rows.append(Row(bridge_id.upper(), res.cls, res.id, pred, fingerprint(res),
                                pred is not Predicate.orphan_virtual, name if isinstance(name, str) else "",
                                tuple(sorted(canonical(a) for a in cascade_set(res.address, view)))))
                break
    try:
        return order(rows, view)
    except OrderCycle:  # listed in class order; execute refuses the cycle (the writer orders the batch again)
        return sorted(rows, key=_order)


def tickable(row: Row, ticked: Iterable[Row]) -> bool:
    """A row may be ticked only when its cascade set is inside the ticked rows."""
    have = {canonical(r.address) for r in ticked}
    return set(row.cascade) <= have


def digest(rows: Iterable[Row]) -> str:
    """SHA-256 over the (ticked) rows, order-free, with the volatility version their fingerprints used."""
    from hue_bridge_ui.core.volatility import VOLATILE_VERSION
    body = sorted(json.dumps(r.as_json(), sort_keys=True) for r in rows)
    return hashlib.sha256(json.dumps([VOLATILE_VERSION, body]).encode()).hexdigest()


def confirmation(bridge_name: str, digest_hex: str) -> str:
    """The typed confirmation: bridge name + the first 8 hex of the digest."""
    return f"{bridge_name} {digest_hex[:8]}"


class RecheckFailed(Exception):
    """A row whose re-check failed at write time; `reason` is gone | fingerprint | predicate | referenced
    | cascade | bridge. Nothing is deleted on it."""

    def __init__(self, row: Row, reason: str, detail: str = "") -> None:
        super().__init__(f"{row.cls.value}/{row.id}: {reason}" + (f" ({detail})" if detail else ""))
        self.row = row
        self.reason = reason
        self.detail = detail


def recheck(row: Row, batch_id: str, batch: Sequence[Row], view: View, owner_of: OwnerOf,
            kept: Collection[Address] = (), *, item: bool = False) -> CleanupProof:
    """THE write-time re-check and the only caller of `_issue`: on the bridge as it is now, the row's
    resource exists, has its dry-run fingerprint, its predicate holds, every resource naming it is in
    `batch` (empty for zombies and orphans: their predicate demands it), and its cascade set is inside
    `batch`. Batch level runs it for every row before the first DELETE; item level again, on a fresh read,
    with `batch` = the rows not yet deleted, immediately before that row's DELETE.

    A resourcelink's DELETE also garbage-collects its cascade set, so every cascade victim gets the same
    exists / fingerprint / predicate / outside-reference check on this view before the link's proof issues. At
    item level (`item=True`, immediately before the link's DELETE) a victim may be named by nothing live but the
    link itself: a batch row still reading it would be left pointing at a garbage-collected resource, and
    `order()` puts every such row before the link, so one still standing here is refused."""
    idx = ref_index(view)
    by = {r.address: r for r in batch}
    victims = cascade_set(row.address, view)
    # who may still name the row or a victim: at batch level any batch row (each is re-checked in its own turn); at
    # item level only what this same DELETE removes, the row and its victims: a batch row still naming the row now
    # would be left pointing at a deleted resource
    allowed = by if not item else {a: by[a] for a in (row.address, *victims) if a in by}
    _check(row, view, idx, owner_of, kept, allowed)
    grown = sorted(canonical(a) for a in victims if a not in by)
    if grown:
        raise RecheckFailed(row, "cascade", ", ".join(grown))
    for a in sorted(victims, key=canonical):
        try:
            _check(by[a], view, idx, owner_of, kept, allowed)
        except RecheckFailed as e:
            why = f"{canonical(a)}: {e.reason}" + (f" ({e.detail})" if e.detail else "")
            raise RecheckFailed(row, "cascade", why) from None
        # a batch row allowed to name the victim counts only as the row that was approved: re-check it too, so a
        # referrer edited since the dry run stops the link. Empty at item level.
        for ref in sorted({r for r, _ in idx.get(a, ()) if r in allowed and r != row.address and r not in victims},
                          key=canonical):
            try:
                _check(by[ref], view, idx, owner_of, kept, by)
            except RecheckFailed as e:
                why = f"{canonical(a)}: referrer {canonical(ref)}: {e.reason}" + (f" ({e.detail})" if e.detail else "")
                raise RecheckFailed(row, "cascade", why) from None
    return _issue(row.bridge_id, row.address, row.fingerprint, batch_id, row.predicate)


def _check(row: Row, view: View, idx: RefIndex, owner_of: OwnerOf, kept: Collection[Address],
           by: Mapping[Address, Row]) -> None:
    res = view.get((row.cls, row.id))
    if res is None:
        raise RecheckFailed(row, "gone")
    if fingerprint(res) != row.fingerprint:
        raise RecheckFailed(row, "fingerprint")
    if not _holds(row.predicate, res, owner_of(res), idx, view, kept):
        raise RecheckFailed(row, "predicate")
    outside = [canonical(a) for a, _ in idx.get(row.address, ()) if a not in by]
    if outside:
        raise RecheckFailed(row, "referenced", ", ".join(outside))
