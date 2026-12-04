"""Ownership tag codec.

A tag is `"ha:" + 6 base32 chars` (30 random bits, 9 chars). v1 classes carry
it as the suffix of `name` (32-char limit incl. the tag; the human part is
truncated, never the tag); scenes carry it in `appdata.data` with
`appdata.version = 1`. A tag alone never grants more than `recovered_claim`.
a v2 `entertainment_configuration` carries it as the suffix of
`metadata.name` (same 32-char rule).
"""

from __future__ import annotations

import hashlib
import re
import secrets
from collections.abc import Mapping
from typing import Any

from hue_bridge_ui.core.address import Class, Resource
from hue_bridge_ui.core.receipts import Receipt, ReceiptOp, landed_create

__all__ = [
    "NAME_MAX",
    "TAG_LEN",
    "TagPlacementError",
    "creating_op",
    "make_tag",
    "recorded_tag",
    "tag_for",
    "is_tag",
    "place_tag",
    "tag_check",
    "tag_of",
]

_B32 = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567"
_TAG = re.compile(r"^ha:[A-Z2-7]{6}$")
_NAME_SUFFIX = re.compile(r"(?:^|(?<= ))(ha:[A-Z2-7]{6})$")
NAME_MAX = 32
TAG_LEN = 9
SCENE_APPDATA_VERSION = 1

# Classes whose tag lives in the v1 `name` suffix / in scene `appdata`.
NAME_TAGGED: frozenset[Class] = frozenset(
    {Class.rules, Class.sensors, Class.schedules, Class.resourcelinks}
)
APPDATA_TAGGED: frozenset[Class] = frozenset({Class.scenes})
# v2 classes whose tag is the suffix of `metadata.name`
METADATA_NAME_TAGGED: frozenset[Class] = frozenset({Class.entertainment_configuration})
TAGGED: frozenset[Class] = NAME_TAGGED | APPDATA_TAGGED | METADATA_NAME_TAGGED


class TagPlacementError(ValueError):
    """The class cannot carry a tag, or the input is malformed."""


def _encode(n: int) -> str:
    chars = [_B32[(n >> (5 * i)) & 31] for i in reversed(range(6))]
    return "ha:" + "".join(chars)


def make_tag() -> str:
    return _encode(secrets.randbits(30))


def tag_for(receipt_id: str, op_index: int) -> str:
    """The tag of op `op_index` of receipt `receipt_id`: unique PER CREATE.

    Derived (sha256 -> 30 bits), so the receipt's id and op index name it, and it is recorded on
    the create's `ReceiptOp.tag`. Two creates never share one, whatever ids the bridge reuses."""
    h = hashlib.sha256(f"{receipt_id}/{op_index}".encode()).digest()
    return _encode(int.from_bytes(h[:4], "big") >> 2)


def recorded_tag(op: ReceiptOp) -> str | None:
    """The tag a create op put on its resource: `op.tag`, else (a receipt from before the tag was
    recorded on every create) the tag in its post-image."""
    if op.tag is not None:
        return op.tag
    if op.post_image is None:
        return None
    return tag_of(Resource(op.addr.cls, op.addr.id, op.post_image))


def creating_op(resource: Resource, receipt: Receipt) -> ReceiptOp | None:
    """THE identity predicate: the landed create (`ok`, or `lost_race` on its readback) of `receipt` whose recorded tag
    equals `resource`'s LIVE tag, in the same class. Bridge ids are reused, so the id is never
    the question: a resource is receipt R's iff it carries the tag R recorded for that create."""
    live = tag_of(resource)
    if live is None:
        return None
    hits = [op for op in receipt.ops if landed_create(op)
            and op.addr.cls is resource.cls and op.addr.id == resource.id and recorded_tag(op) == live]
    # the tag AND the address the create was recorded at: a tag copied onto
    # another resource, or a 30-bit collision elsewhere, is never this create
    return hits[0] if hits else None


def is_tag(text: object) -> bool:
    return isinstance(text, str) and _TAG.match(text) is not None


def place_tag(cls: Class, name_or_appdata: str | Mapping[str, Any], tag: str) -> str | dict[str, Any]:
    """Return the new `name` (v1 classes) or `appdata` dict (scenes) carrying `tag`."""
    if not is_tag(tag):
        raise TagPlacementError(f"not a tag: {tag!r}")
    if cls in NAME_TAGGED | METADATA_NAME_TAGGED:
        if not isinstance(name_or_appdata, str):
            raise TagPlacementError(f"{cls} tags go in the name; got {type(name_or_appdata).__name__}")
        human = name_or_appdata
        m = _NAME_SUFFIX.search(human)
        if m:  # re-tagging: drop the old tag, never stack two
            human = human[: m.start()]
        human = human.strip()
        room = NAME_MAX - TAG_LEN - 1  # one separating space
        human = human[:room].rstrip()
        return f"{human} {tag}" if human else tag
    if cls in APPDATA_TAGGED:
        if isinstance(name_or_appdata, str):
            raise TagPlacementError("scene tags go in appdata, not the name")
        out = dict(name_or_appdata)
        out["version"] = SCENE_APPDATA_VERSION
        out["data"] = tag
        return out
    raise TagPlacementError(f"{cls} cannot carry a tag")


def tag_of(resource: Resource) -> str | None:
    body = resource.body
    if resource.cls in NAME_TAGGED | METADATA_NAME_TAGGED:
        meta = body.get("metadata") if resource.cls in METADATA_NAME_TAGGED else body
        name = meta.get("name") if isinstance(meta, Mapping) else None
        if not isinstance(name, str):
            return None
        m = _NAME_SUFFIX.search(name)
        return m.group(1) if m else None
    if resource.cls in APPDATA_TAGGED:
        appdata = body.get("appdata")
        if not isinstance(appdata, Mapping) or appdata.get("version") != SCENE_APPDATA_VERSION:
            return None
        data = appdata.get("data")
        return data if is_tag(data) else None
    return None


def tag_check(resource: Resource, receipt: Receipt | None) -> bool:
    """The resource carries a tag and it equals the tag in the receipt's post-image of it.

    With `receipt=None` this answers only "does the resource carry a well-formed tag"
    (step-3 `recovered_claim` leg).
    """
    live = tag_of(resource)
    if live is None:
        return False
    if receipt is None:
        return True
    return creating_op(resource, receipt) is not None
