from __future__ import annotations

import pytest
from hypothesis import given
from hypothesis import strategies as st

from hue_bridge_ui.core.address import Address, Class, Resource
from hue_bridge_ui.core.receipts import OpKind, OpOutcome, Receipt, ReceiptOp
from hue_bridge_ui.core.tag import (
    NAME_MAX,
    TAG_LEN,
    TagPlacementError,
    is_tag,
    make_tag,
    place_tag,
    tag_check,
    tag_of,
)

NAME_CLASSES = [Class.rules, Class.sensors, Class.schedules, Class.resourcelinks]


def test_make_tag_shape() -> None:
    tags = {make_tag() for _ in range(200)}
    assert all(is_tag(t) and len(t) == TAG_LEN for t in tags)
    assert len(tags) > 190  # 30 random bits


@pytest.mark.parametrize("cls", NAME_CLASSES)
@given(human=st.text(max_size=80))
def test_name_placement_max_length(cls: Class, human: str) -> None:
    tag = make_tag()
    name = place_tag(cls, human, tag)
    assert isinstance(name, str)
    assert len(name) <= NAME_MAX
    assert name.endswith(tag)  # the tag is never truncated
    assert tag_of(Resource(cls, "1", {"name": name})) == tag


@pytest.mark.parametrize("cls", NAME_CLASSES)
def test_name_placement_truncates_human_part(cls: Class) -> None:
    tag = make_tag()
    name = place_tag(cls, "x" * 40, tag)
    assert name == "x" * (NAME_MAX - TAG_LEN - 1) + " " + tag
    assert len(name) == NAME_MAX


def test_retag_replaces_not_stacks() -> None:
    a, b = make_tag(), make_tag()
    once = place_tag(Class.rules, "Kitchen dimmer", a)
    assert isinstance(once, str)
    twice = place_tag(Class.rules, once, b)
    assert twice == "Kitchen dimmer " + b


def test_scene_placement_in_appdata() -> None:
    tag = make_tag()
    appdata = place_tag(Class.scenes, {"version": 0, "data": "6BC75E96_CF57000"}, tag)
    assert appdata == {"version": 1, "data": tag}
    assert tag_of(Resource(Class.scenes, "abcd", {"name": "Relax", "appdata": appdata})) == tag
    # version 0 appdata (iConnectHue) is not a tag even if data looks like one
    assert tag_of(Resource(Class.scenes, "abcd", {"appdata": {"version": 0, "data": tag}})) is None
    with pytest.raises(TagPlacementError):
        place_tag(Class.scenes, "Relax", tag)


@pytest.mark.parametrize("cls", [Class.lights, Class.groups, Class.config])
def test_untaggable_classes(cls: Class) -> None:
    with pytest.raises(TagPlacementError):
        place_tag(cls, "x", make_tag())
    assert tag_of(Resource(cls, "1" if cls is not Class.config else "", {"name": "x " + make_tag()})) is None


def test_tag_must_be_whole_suffix_token() -> None:
    t = make_tag()
    assert tag_of(Resource(Class.rules, "1", {"name": "abc" + t})) is None
    assert tag_of(Resource(Class.rules, "1", {"name": t + " abc"})) is None
    assert tag_of(Resource(Class.rules, "1", {"name": t})) == t


def test_tag_check_against_receipt() -> None:
    t = make_tag()
    res = Resource(Class.rules, "5", {"name": "r " + t})
    rcpt = Receipt("r1", "B", "a1", "2026-10-25T00:00:00", "ace",
                   (ReceiptOp(Address(Class.rules, "5"), OpKind.create, None, {"name": "r " + t}, OpOutcome.ok),))
    assert tag_check(res, rcpt)
    assert tag_check(res, None)
    other = Resource(Class.rules, "5", {"name": "r " + make_tag()})
    assert not tag_check(other, rcpt)
    assert not tag_check(Resource(Class.rules, "5", {"name": "untagged"}), None)


def test_entertainment_configuration_tag_in_metadata_name() -> None:
    # v2 entertainment configurations carry the tag as the suffix of metadata.name
    tag = make_tag()
    name = place_tag(Class.entertainment_configuration, "Hue Bridge UI candle 8,23,24", tag)
    assert isinstance(name, str) and len(name) <= NAME_MAX and name.endswith(" " + tag)
    uid = "0d521b23-f55a-47cd-bf66-0de09f8318fb"
    assert tag_of(Resource(Class.entertainment_configuration, uid, {"metadata": {"name": name}})) == tag
    # the v1 `name` leg does not count for a v2 class, and a missing metadata is no tag
    assert tag_of(Resource(Class.entertainment_configuration, uid, {"name": name})) is None
    assert tag_of(Resource(Class.entertainment_configuration, uid, {"metadata": None})) is None
