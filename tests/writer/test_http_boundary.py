"""The HTTP write boundary validates types, it never coerces.

Offline: the real `create_app` write routes over a `DirectControl` on the writable fake bridge.
Every malformed body is a 400 SHAPE refusal and nothing reaches the bridge.
"""

from __future__ import annotations

from typing import Any

import pytest
from fastapi.testclient import TestClient

from hue_bridge_ui.control import DirectControl
from hue_bridge_ui.web.app import CSRF_HEADER, PRINCIPAL_HEADER, SECRET_HEADER, create_app
from tests._fixtures import DEV_BRIDGE
from tests.writer.conftest import WRig

B, LIGHT = DEV_BRIDGE, "8"
SECRET = "s" * 32


class _NoState:
    def bridge_ids(self) -> list[str]:
        return []

    def items(self, bridge_id: str, cls: str) -> list[tuple[str, dict[str, Any]]]:
        return []

    def bridge_meta(self, bridge_id: str) -> dict[str, Any]:
        return {}

    def our_key_tokens(self, bridge_id: str) -> frozenset[str]:
        return frozenset()

    def health(self) -> dict[str, Any]:
        return {}

    def state(self) -> dict[str, Any]:
        return {}


def _client(wrig: WRig) -> tuple[TestClient, dict[str, str]]:
    app = create_app(_NoState(), secret=SECRET.encode(), principals=frozenset({"ace", "apollo"}),
                     allowed_hosts=frozenset({"ui.example"}), control=DirectControl({B: wrig.w}, principal="ace"))
    c = TestClient(app, base_url="https://ui.example", raise_server_exceptions=False)
    h = {SECRET_HEADER: SECRET, PRINCIPAL_HEADER: "ace"}
    tok = c.get("/api/csrf", headers=h).json()["csrf"]
    return c, {**h, "origin": "https://ui.example", CSRF_HEADER: tok}


def test_on_string_false_is_refused_not_coerced(wrig: WRig) -> None:
    """Repro: `{"on":"false"}` to /api/write/light/EC5EEDFFFEAF55DC/8 produced `{"on":true}`."""
    c, h = _client(wrig)
    wrig.fb.dump["lights"][LIGHT]["state"]["on"] = False
    n = len(wrig.fb.writes)
    url = f"/api/write/light/{B}/{LIGHT}"
    r = c.post(url, json={"on": "false"}, headers=h)
    assert r.status_code == 400 and r.json()["code"] == "SHAPE" and r.json()["reason"] == "on_type", r.text
    assert len(wrig.fb.writes) == n and wrig.fb.dump["lights"][LIGHT]["state"]["on"] is False


@pytest.mark.parametrize("body,reason", [
    ({"xy": [0.3]}, "xy_type"),
    ({"bri": "abc"}, "bri_type"),
    ({"bri": True}, "bri_type"),
    ({"bri": 1.5}, "bri_type"),
    ({"bri": 999}, "bri_range"),
    ({"ct": "300"}, "ct_type"),
    ({"xy": ["a", "b"]}, "xy_type"),
    ({"xy": "0.3,0.3"}, "xy_type"),
    ({"xy": [0.3, 1.2]}, "xy_range"),
    ({"transitiontime": -1}, "transitiontime_range"),
    ({"on": 1}, "on_type"),
    ({"on": None, "bri": None}, "empty_state"),
])
def test_malformed_state_is_a_shape_refusal_not_a_500(wrig: WRig, body: dict[str, Any], reason: str) -> None:
    """Repro: `{"xy": [0.3]}` / `{"bri": "abc"}` raised into a 500."""
    c, h = _client(wrig)
    n = len(wrig.fb.writes)
    for kind in ("light", "group"):
        url = f"/api/write/{kind}/{B}/{LIGHT if kind == 'light' else '82'}"
        r = c.post(url, json=body, headers=h)
        assert r.status_code == 400 and r.json()["code"] == "SHAPE" and r.json()["reason"] == reason, (url, r.text)
    assert len(wrig.fb.writes) == n


def test_unknown_state_key_is_refused(wrig: WRig) -> None:
    c, h = _client(wrig)
    url = f"/api/write/light/{B}/{LIGHT}"
    r = c.post(url, json={"on": True, "effect": "colorloop"}, headers=h)
    assert r.status_code == 400


@pytest.mark.parametrize("body,reason", [
    ({"name": 5, "lights": [LIGHT]}, "name_type"),
    ({"name": "x", "lights": LIGHT}, "lights_type"),
    ({"name": "x", "lights": [True]}, "lights_type"),
    ({"name": "x", "lights": [LIGHT], "lightstates": {LIGHT: {"on": "yes"}}}, "on_type"),
    ({"name": "x", "lights": [LIGHT], "lightstates": {LIGHT: {"effect": "colorloop"}}}, "lightstates_keys"),
    ({"name": "x", "lights": [LIGHT], "lightstates": [1]}, "lightstates_type"),
])
def test_malformed_scene_body_is_a_shape_refusal(wrig: WRig, body: dict[str, Any], reason: str) -> None:
    c, h = _client(wrig)
    n = len(wrig.fb.writes)
    url = f"/api/write/scene/{B}"
    r = c.post(url, json=body, headers=h)
    assert r.status_code == 400 and r.json()["code"] == "SHAPE" and r.json()["reason"] == reason, r.text
    assert len(wrig.fb.writes) == n


def test_valid_bodies_still_write(wrig: WRig) -> None:
    c, h = _client(wrig)
    url = f"/api/write/light/{B}/{LIGHT}"
    r = c.post(url, json={"on": True, "bri": 61, "xy": [0.3, 0.3]}, headers=h)
    assert r.status_code == 200, r.text
    assert wrig.fb.dump["lights"][LIGHT]["state"]["bri"] == 61
    rid = r.json()["receipt"]["receipt_id"]
    url = f"/api/write/revert/{B}/{rid}"
    assert c.post(url, headers=h).status_code == 200
    url = f"/api/write/scene/{B}"
    s = c.post(url, json={"name": "ok", "lights": [LIGHT], "lightstates": {LIGHT: {"on": True, "bri": 10}}},
               headers=h)
    assert s.status_code == 200, s.text
