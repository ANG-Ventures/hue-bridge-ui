"""`allowlist.Allowlist`: unset = every configured bridge, a list narrows, `none` is off."""

from __future__ import annotations

import pytest

from hue_bridge_ui.writer.allowlist import Allowlist, writable_ids
from tests._fixtures import DEV_BRIDGE
from hue_bridge_ui.writer.errors import WriteRefused

OTHER = "EC5EEDFFFE1475F8"
THIRD = "EC5EEDFFFE1D90AC"
CONFIGURED = (DEV_BRIDGE, OTHER, THIRD)
BRIDGES_ENV = f"{DEV_BRIDGE}@10.0.0.1,{OTHER}@10.0.0.2,{THIRD}@10.0.0.3"


def test_unset_means_every_configured_bridge_writable_and_effects_on_all() -> None:
    a = Allowlist.from_env({}, CONFIGURED)
    assert a.writable == a.effects == frozenset(CONFIGURED)
    for b in CONFIGURED:
        a.check_writable(b)
        a.check_effects(b)
    # without an explicit set, the configured bridges are HUE_BRIDGE_UI_BRIDGES
    a = Allowlist.from_env({"HUE_BRIDGE_UI_BRIDGES": BRIDGES_ENV})
    assert a.writable == a.effects == frozenset(CONFIGURED)


def test_effects_unset_follows_the_writable_list() -> None:
    a = Allowlist.from_env({"HUE_BRIDGE_UI_WRITABLE_BRIDGES": f"{DEV_BRIDGE},{OTHER}"}, CONFIGURED)
    a.check_effects(OTHER)
    with pytest.raises(WriteRefused, match="bridge_not_writable"):
        a.check_effects(THIRD)


def test_a_list_narrows() -> None:
    a = Allowlist.from_env({"HUE_BRIDGE_UI_WRITABLE_BRIDGES": OTHER, "HUE_BRIDGE_UI_EFFECTS_BRIDGES": OTHER}, CONFIGURED)
    a.check_writable(OTHER)
    a.check_effects(OTHER)
    with pytest.raises(WriteRefused, match="bridge_not_writable"):
        a.check_writable(DEV_BRIDGE)
    a = Allowlist.from_env({"HUE_BRIDGE_UI_EFFECTS_BRIDGES": DEV_BRIDGE}, CONFIGURED)
    a.check_writable(OTHER)
    with pytest.raises(WriteRefused, match="bridge_not_effects"):
        a.check_effects(OTHER)


@pytest.mark.parametrize("off", ["none", "NONE", " none ", ""])
def test_none_is_the_off_switch(off: str) -> None:
    a = Allowlist.from_env({"HUE_BRIDGE_UI_WRITABLE_BRIDGES": off}, CONFIGURED)
    assert a.writable == a.effects == frozenset()
    with pytest.raises(WriteRefused, match="allowlist_empty"):
        a.check_writable(DEV_BRIDGE)
    a = Allowlist.from_env({"HUE_BRIDGE_UI_EFFECTS_BRIDGES": off}, CONFIGURED)
    assert a.writable == frozenset(CONFIGURED)
    with pytest.raises(WriteRefused, match="effects_bridges is empty"):
        a.check_effects(DEV_BRIDGE)


def test_no_configured_bridge_means_nothing_writable() -> None:
    assert Allowlist.from_env({}).writable == frozenset()
    assert writable_ids({}) == frozenset()


@pytest.mark.parametrize("name", ["HUE_BRIDGE_UI_WRITABLE_BRIDGES", "HUE_BRIDGE_UI_EFFECTS_BRIDGES"])
def test_unknown_or_malformed_id_refuses(name: str) -> None:
    with pytest.raises(ValueError, match="not in HUE_BRIDGE_UI_BRIDGES"):
        Allowlist.check_known({name: f"{DEV_BRIDGE},0017880AAAAAAAAA"}, CONFIGURED)
    with pytest.raises(ValueError, match="16-hex"):
        Allowlist.check_known({name: "192.0.2.201"}, CONFIGURED)
    with pytest.raises(ValueError, match="16-hex"):
        Allowlist.from_env({name: "192.0.2.201"}, CONFIGURED)
    Allowlist.check_known({name: OTHER.lower()}, CONFIGURED)  # case does not matter
    Allowlist.check_known({name: "none"}, CONFIGURED)
    Allowlist.check_known({}, CONFIGURED)


def test_effects_needs_writable_too() -> None:
    a = Allowlist.from_env({"HUE_BRIDGE_UI_WRITABLE_BRIDGES": "none", "HUE_BRIDGE_UI_EFFECTS_BRIDGES": DEV_BRIDGE}, CONFIGURED)
    with pytest.raises(WriteRefused, match="allowlist_empty"):
        a.check_effects(DEV_BRIDGE)


def test_no_house_bridge_is_a_built_in_default() -> None:
    """An Allowlist built without an effects set follows its writable set, never a house bridge."""
    assert Allowlist(frozenset({OTHER})).effects == frozenset({OTHER})
    assert Allowlist().effects == frozenset()
