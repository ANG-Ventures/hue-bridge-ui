"""Hue Bridge UI's own defaults name no house. A stranger's install runs as owner
`owner` on localhost, accepts any 1.x bridge at or above the fixture apiversion, and keeps the engine clock in
the container's zone (else UTC). Sam's deployment sets its values through the environment (tests/_fixtures.py
HOUSE_ENV is that set for this suite)."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from hue_bridge_ui.bridge.poll import ApiVersionError, check_apiversion, pin_ok
from hue_bridge_ui.config import DEFAULT_OWNER, load, owner, principals
from hue_bridge_ui.core.bridges import ENGINE_API_VERSION, pin_for
from hue_bridge_ui.engine.clock import default_tz
from hue_bridge_ui.web.model import Bridge

REPO = Path(__file__).resolve().parent.parent
ONE = {"HUE_BRIDGE_UI_BRIDGES": "0017880AAAAAAAAA@10.0.0.2"}


def test_neutral_defaults() -> None:
    s = load(ONE)
    assert DEFAULT_OWNER == "owner" and owner({}) == "owner" and owner({"HUE_BRIDGE_UI_OWNER": " "}) == "owner"
    assert s.principals == frozenset({"owner"}) and principals({}) == frozenset({"owner"})
    assert s.allowed_hosts == frozenset({"localhost", "127.0.0.1"})
    assert s.api_pin == ">=1.78.0"


def test_deployment_overrides() -> None:
    s = load({**ONE, "HUE_BRIDGE_UI_OWNER": "ace", "HUE_BRIDGE_UI_ALLOWED_HOSTS": "ui.example,www.ui.example", "HUE_BRIDGE_UI_API_PIN": "1.78."})
    assert owner(s.env) == "ace" and s.principals == frozenset({"ace"})  # unset HUE_BRIDGE_UI_PRINCIPALS = the owner alone
    assert s.allowed_hosts == frozenset({"ui.example", "www.ui.example"}) and s.api_pin == "1.78."
    assert load({**ONE, "HUE_BRIDGE_UI_OWNER": "ace", "HUE_BRIDGE_UI_PRINCIPALS": "ace,apollo"}).principals == {"ace", "apollo"}


@pytest.mark.parametrize(("version", "ok"), [
    ("1.78.0", True), ("1.78.1", True), ("1.79.0", True), ("1.100.2", True),
    ("1.77.9", False), ("2.0.0", False), ("0.99.0", False), ("1.79.0-beta", False), ("", False), (None, False),
    (ENGINE_API_VERSION, False),
])
def test_default_pin_is_a_floor(version: str | None, ok: bool) -> None:
    pin, exact = pin_for("hue", load(ONE).api_pin)
    assert pin_ok(version, pin, exact) is ok
    if not ok:
        with pytest.raises(ApiVersionError, match="refusing to start"):
            check_apiversion("B", version, pin, exact)


def test_explicit_prefix_pin_and_engine_pin_unchanged() -> None:
    assert pin_ok("1.78.0", "1.78.") and not pin_ok("1.79.0", "1.78.")
    with pytest.raises(ApiVersionError, match=r"is not pinned '1\.78\.'x"):
        check_apiversion("B", "1.79.0", "1.78.")
    assert pin_for("engine", ">=1.78.0") == (ENGINE_API_VERSION, True)
    assert pin_ok(ENGINE_API_VERSION, ENGINE_API_VERSION, True) and not pin_ok("1.79.0", ENGINE_API_VERSION, True)


@pytest.mark.parametrize(("env", "tz"), [
    ({}, "UTC"), ({"TZ": ""}, "UTC"), ({"TZ": "America/New_York"}, "America/New_York"),
    ({"TZ": ":Europe/Berlin"}, "Europe/Berlin"), ({"TZ": "/etc/localtime"}, "UTC"), ({"TZ": "Not/AZone"}, "UTC"),
])
def test_engine_tz_defaults_to_tz_else_utc(env: dict[str, str], tz: str) -> None:
    assert default_tz(env) == tz


def test_bridge_cue_is_its_slug() -> None:
    assert Bridge("0017880AAAAAAAAA", "Backyard", "backyard", "10.0.0.2", "1.79.0", True, None, {}).cue == "backyard"


def test_no_house_literal_in_product_code() -> None:
    """The card's done-when: no `"ace"` literal, no real bridge id, no Middle-bridge words, no Sam's zone."""
    pat = re.compile(r'"ace"|ECB5FA[0-9A-F]{10}|Middle bridge|America/Los_Angeles')
    hits = [f"{p.relative_to(REPO)}:{i}" for p in sorted((REPO / "hue_bridge_ui").rglob("*"))
            if p.is_file() and p.suffix in {".py", ".html", ".js", ".css", ".md", ".txt", ".toml", ".json"}
            for i, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1) if pat.search(line)]
    assert hits == []
