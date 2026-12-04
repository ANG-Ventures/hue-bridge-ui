from __future__ import annotations

import pytest
from hypothesis import given
from hypothesis import strategies as st

from hue_bridge_ui.core.address import Address, AddressError, Class, canonical, parse

_seg = st.from_regex(r"\A[a-z_]{1,12}\Z")
_dec = st.integers(min_value=0, max_value=10**9).map(str)
_scene = st.from_regex(r"\A[A-Za-z0-9_-]{1,32}\Z")


_sub = st.lists(_seg, max_size=3).map(tuple)
# Built with st.builds (not a `-> Address` helper: the single-definition lint forbids those outside core).
addresses = st.one_of(
    st.builds(Address, st.just(Class.config), st.just(""), _sub),
    st.builds(Address, st.just(Class.scenes), _scene, _sub),
    *[st.builds(Address, st.just(c), _dec, _sub) for c in Class
      if c not in (Class.config, Class.scenes, Class.entertainment_configuration)],
    st.builds(Address, st.just(Class.entertainment_configuration), st.uuids().map(str), st.just(())),
)
# A username that cannot be confused with a class, id or subpath segment: real tokens carry
# `key:`, raw v1 keys are 40 chars (ids max out at 32).
_user = st.one_of(st.from_regex(r"\Akey:[0-9a-f]{8}\Z"), st.from_regex(r"\A[A-Za-z0-9-]{40}\Z"))


@given(addresses)
def test_roundtrip(a: Address) -> None:
    assert parse(canonical(a)) == a


@given(addresses.filter(lambda a: a.cls is not Class.entertainment_configuration), _user)
def test_api_prefix_discarded(a: Address, user: str) -> None:
    # v1 only: a v2 path never carries `/api/<user>/` (refused: test_v2_rejected)
    text = "/api/" + user + canonical(a)
    got = parse(text)
    assert got == a
    # the username never appears anywhere in the canonical form
    assert user not in canonical(got)


def test_api_prefix_real_shape() -> None:
    a = parse("/api/key:193f0277/sensors/204/state")
    assert a == Address(Class.sensors, "204", ("state",))
    assert "key:193f0277" not in canonical(a)


def test_leading_zeros_canonicalised() -> None:
    assert parse("/lights/007/state") == Address(Class.lights, "7", ("state",))
    assert canonical(parse("/groups/0/action")) == "/groups/0/action"


@pytest.mark.parametrize(
    "text",
    ["", "lights/1", "/", "/api/", "/api/x", "/nope/1", "/lights", "/lights//state", "/lights/1/",
     "/lights/abc", "/scenes/" + "a" * 33, "/lights/" + "1" * 33, "/scenes/bad!id"],
)
def test_rejected(text: str) -> None:
    with pytest.raises(AddressError):
        parse(text)


def test_empty_and_long_ids_rejected_at_construction() -> None:
    with pytest.raises(AddressError):
        Address(Class.rules, "")
    with pytest.raises(AddressError):
        Address(Class.scenes, "a" * 33)
    Address(Class.scenes, "a" * 32)


_UUID = "0d521b23-f55a-47cd-bf66-0de09f8318fb"  # the fixture bridge's group 200 v2 id


def test_v2_entertainment_configuration_roundtrip() -> None:
    a = parse("/clip/v2/resource/entertainment_configuration/" + _UUID)
    assert a == Address(Class.entertainment_configuration, _UUID)
    assert canonical(a) == "/clip/v2/resource/entertainment_configuration/" + _UUID
    assert len(a.id) == 36  # the one class allowed past MAX_ID_LEN 


@pytest.mark.parametrize(
    "text",
    ["/clip/v2/resource/entertainment_configuration",                      # collection: a create, not an address
     "/clip/v2/resource/entertainment_configuration/" + _UUID.upper(),     # lower-case UUID text only
     "/clip/v2/resource/entertainment_configuration/" + _UUID + "/x",      # no subpath on v2
     "/clip/v2/resource/light/" + _UUID,                                   # only the one v2 class
     "/clip/v2/resource/entertainment_configuration/" + _UUID[:-1],
     "/entertainment_configuration/" + _UUID,                              # v2 class only via the v2 path
     "/lights/" + _UUID,                                                   # 36 chars stay refused elsewhere
     "/api/key:193f0277/clip/v2/resource/entertainment_configuration/" + _UUID],
)
def test_v2_rejected(text: str) -> None:
    with pytest.raises(AddressError):
        parse(text)


def test_v2_id_shape_enforced_at_construction() -> None:
    with pytest.raises(AddressError):
        Address(Class.entertainment_configuration, "200")
    with pytest.raises(AddressError):
        Address(Class.entertainment_configuration, _UUID, ("state",))
    a = Address(Class.entertainment_configuration, "$ref:cfg")
    assert a.is_ref and canonical(a) == "/clip/v2/resource/entertainment_configuration/$ref:cfg"
    assert parse(canonical(a)) == a


def test_ref_placeholder() -> None:
    a = parse("/sensors/$ref:mem1/state")
    assert a.is_ref and canonical(a) == "/sensors/$ref:mem1/state"
    with pytest.raises(AddressError):
        parse("/sensors/$ref:BAD/state")
