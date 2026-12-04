"""A light's name and power-on behaviour and a motion sensor's sensitivity, set from their pages.

Over the production wiring and the writable fake bridge (`live_app`): each control renders with only the values the
device reports, its route sends one request through the writer, the receipt carries the value the writer read back,
the receipt's revert (the page's Undo) puts the device back, and a read-only bridge draws the control disabled with
the reason and has no route to send to. Nothing here reaches a real bridge.
"""

from __future__ import annotations

import re
import secrets
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from markupsafe import escape

from hue_bridge_ui.config import load
from hue_bridge_ui.runtime import Runtime, build_app
from hue_bridge_ui.web.app import RO_SETTINGS
from hue_bridge_ui.web.model import Light, power_on_words
from tests._fixtures import HOUSE_ENV
from tests.writer.conftest import WRig, wrig  # noqa: F401  (fixture)
from tests.writer.test_controls_write_paths import B, LIGHT, live_app  # noqa: F401  (fixture)

LiveApp = tuple[TestClient, str, Runtime]
MOTION = "3"  # the fixture bridge's ZLLPresence entry (sensitivitymax 4)
LIGHT_PAGE = f"/devices/middle/light/{LIGHT}"
MOTION_PAGE = f"/devices/middle/motion/{MOTION}"
# verb held in a name: these tests read the fake's write log, they send nothing to a bridge themselves
PUT = "PUT"


def _sent(r: WRig, n: int) -> list[tuple[str, str, Any]]:
    """(method, path, body) of every request the fake took since write number `n`."""
    return [(m, p, b) for m, p, b, _ in r.fb.writes[n:]]


def _w(c: TestClient, path: str, json: dict[str, Any] | None = None) -> Any:
    """POST to Hue Bridge UI's own write route `/api/write/<path>` (the app, never a bridge)."""
    url = f"/api/write/{path}"
    return c.post(url, json=json)


def _settings(page: str, marker: str) -> str:
    return page.split(f'data-settings="{marker}"', 1)[1].split("</dl>", 1)[1].split('class="wnote"', 1)[0]


def _revert(c: TestClient, receipt: dict[str, Any]) -> dict[str, Any]:
    r = _w(c, f"revert/{receipt['bridge_id']}/{receipt['receipt_id']}")
    assert r.status_code == 200, r.text
    out: dict[str, Any] = r.json()["receipt"]
    return out


# ---------------------------------------------------------------- what the controls offer

def _light(config: dict[str, Any], plug: bool = False) -> Light:
    return Light("B", "1", "x", "", "", False, 1, True, plug, {}, (0, 0, 0), {"config": config})  # type: ignore[arg-type]


def test_power_on_offers_only_what_the_light_reports() -> None:
    assert _light({}).power_on_modes == [] and _light({}).power_on == "—"  # no power-on setting: nothing offered
    three = [m for m, _ in _light({"startup": {"mode": "powerfail", "configured": True}}).power_on_modes]
    assert three == ["safety", "powerfail", "lastonstate"]
    # custom only when the light holds its own custom settings (Hue Bridge UI has no editor for them)
    assert "custom" not in [m for m, _ in _light({"startup": {"mode": "custom"}}).power_on_modes]
    own = _light({"startup": {"mode": "custom", "customsettings": {"bri": 40}}})
    assert [m for m, _ in own.power_on_modes][-1] == "custom"
    # saved custom settings are offered whatever mode is active now
    saved = _light({"startup": {"mode": "safety", "customsettings": {"bri": 40}}})
    assert [m for m, _ in saved.power_on_modes] == ["safety", "powerfail", "lastonstate", "custom"]
    # a plug has no colour to come back to; an unknown mode shows as the bridge names it
    plug = _light({"startup": {"mode": "safety"}}, plug=True)
    assert plug.power_on == "On" and len({w for _, w in plug.power_on_modes}) == 3
    assert power_on_words("unknown") == "unknown"


def test_light_page_draws_live_controls(live_app: LiveApp, wrig: WRig) -> None:  # noqa: F811
    c, _, _ = live_app
    page = c.get(LIGHT_PAGE).text
    box = _settings(page, "light")
    assert f'<form class="cfgform" data-cfg="name" data-k="light" data-b="{B}" data-id="{LIGHT}">' in box
    assert f'<form class="cfgform" data-cfg="startup" data-k="light" data-b="{B}" data-id="{LIGHT}">' in box
    assert ">Rename light<" in box and ">Set power-on behaviour<" in box and " disabled" not in box
    mode = wrig.fb.dump["lights"][LIGHT]["config"]["startup"]["mode"]
    opts = re.findall(r'<option value="([^"]+)"( selected)?>', box)
    assert [v for v, _ in opts] == ["safety", "powerfail", "lastonstate"]
    assert [v for v, sel in opts if sel] == [mode]
    assert RO_SETTINGS not in page and "data-ro-reason" not in page
    assert f'<dd data-f="startup">{power_on_words(mode)}</dd>' in page


def test_power_on_not_on_offer_starts_on_a_placeholder(live_app: LiveApp, wrig: WRig) -> None:  # noqa: F811
    """The light's current mode is not one Hue Bridge UI offers (custom, no saved settings): the select starts on a
    disabled placeholder and is required, so Set sends nothing until a mode is chosen; no preset is preselected."""
    c, _, rt = live_app
    wrig.fb.dump["lights"][LIGHT]["config"]["startup"] = {"mode": "custom", "configured": True}
    rt.refresh(B, lights=True)
    box = _settings(c.get(LIGHT_PAGE).text, "light")
    sel = re.search(r'<select name="mode"[^>]*>(.*?)</select>', box)
    assert sel is not None and " required" in sel.group(0)
    assert sel.group(1).startswith('<option value="" disabled selected>Choose what happens</option>')
    assert [v for v, sel_ in re.findall(r'<option value="([^"]*)"(?: disabled)?( selected)?>', sel.group(1)) if sel_] == [""]
    assert "custom" not in re.findall(r'<option value="([^"]+)"', sel.group(1))


def test_settings_refresh_reads_the_lights_without_the_shared_resync_flag(live_app: LiveApp, wrig: WRig,  # noqa: F811
                                                                         monkeypatch: pytest.MonkeyPatch) -> None:
    """The poll thread can take the resync flag first; the refresh after a light-settings write still does its own
    full read, so a reload right after shows the new name."""
    c, _, rt = live_app
    p = rt.pollers[B]
    monkeypatch.setattr(p, "request_resync", lambda *a, **k: None)  # the poll thread took the flag
    wrig.fb.dump["lights"][LIGHT]["name"] = "Renamed elsewhere"
    rt.refresh(B, lights=True)
    assert '<dd data-f="name">Renamed elsewhere</dd>' in c.get(LIGHT_PAGE).text


def test_motion_page_offers_zero_to_the_reported_maximum(live_app: LiveApp, wrig: WRig) -> None:  # noqa: F811
    c, _, _ = live_app
    cfg = wrig.fb.dump["sensors"][MOTION]["config"]
    box = _settings(c.get(MOTION_PAGE).text, "motion")
    assert f'data-cfg="sensitivity" data-max="{cfg["sensitivitymax"]}" data-k="motion" data-b="{B}" data-id="{MOTION}">' in box
    opts = re.findall(r'<option value="(\d+)"( selected)?>', box)
    assert [int(v) for v, _ in opts] == list(range(cfg["sensitivitymax"] + 1))
    assert [int(v) for v, sel in opts if sel] == [cfg["sensitivity"]]
    assert ">Set sensitivity<" in box and " disabled" not in box


def test_motion_page_without_a_reported_maximum_offers_nothing(live_app: LiveApp, wrig: WRig) -> None:  # noqa: F811
    c, _, rt = live_app
    del wrig.fb.dump["sensors"][MOTION]["config"]["sensitivitymax"]
    rt.refresh(B)
    page = c.get(MOTION_PAGE).text
    assert 'data-cfg="sensitivity"' not in page and "reports no sensitivity range" in page


# ---------------------------------------------------------------- write, read back, undo

def _at(*path: str) -> Any:
    """Reads one value out of a device body (a receipt image, or the fake's row)."""
    def get(body: dict[str, Any]) -> Any:
        for k in path:
            body = body[k]
        return body
    return get


CASES = [
    # (route, body, the request the bridge must see, the device row, where the value sits in it)
    (f"light/{B}/{LIGHT}/name", {"name": "Test closet"}, (PUT, f"/lights/{LIGHT}", {"name": "Test closet"}),
     ("lights", LIGHT), _at("name")),
    (f"light/{B}/{LIGHT}/startup", {"mode": "safety"}, (PUT, f"/lights/{LIGHT}/config", {"startup": {"mode": "safety"}}),
     ("lights", LIGHT), _at("config", "startup", "mode")),
    (f"motion/{B}/{MOTION}", {"sensitivity": 4}, (PUT, f"/sensors/{MOTION}/config", {"sensitivity": 4}),
     ("sensors", MOTION), _at("config", "sensitivity")),
]
IDS = ["rename", "power-on", "sensitivity"]


@pytest.mark.parametrize("route,body,want,row,read", CASES, ids=IDS)
def test_control_sends_one_request_reads_back_and_undoes(live_app: LiveApp, wrig: WRig, route: str,  # noqa: F811
                                                         body: dict[str, Any], want: tuple[str, str, Any],
                                                         row: tuple[str, str], read: Any) -> None:
    c, _, _ = live_app
    dev = lambda: wrig.fb.dump[row[0]][row[1]]  # noqa: E731
    before = read(dev())
    value = next(iter(body.values()))
    assert before != value, "the fixture already holds the value this case sets"
    n = len(wrig.fb.writes)
    r = _w(c, f"config/{route}", json=body)
    assert r.status_code == 200, r.text
    assert _sent(wrig, n) == [want]  # exactly the one request, through the writer
    rec = r.json()["receipt"]
    (op,) = rec["ops"]
    assert op["outcome"] == "ok" and read(op["post_image"]) == value  # the writer's read-back
    assert read(op["pre_image"]) == before and read(dev()) == value
    undo = _revert(c, rec)  # the page's Undo posts exactly this
    assert [o["outcome"] for o in undo["ops"]] == ["ok"]
    assert read(dev()) == before


def test_rename_shows_on_a_reload_and_undo_puts_it_back(live_app: LiveApp, wrig: WRig) -> None:  # noqa: F811
    c, _, _ = live_app
    old = wrig.fb.dump["lights"][LIGHT]["name"]
    r = _w(c, f"config/light/{B}/{LIGHT}/name", json={"name": "Test closet"})
    assert r.status_code == 200, r.text
    assert '<dd data-f="name">Test closet</dd>' in c.get(LIGHT_PAGE).text  # a reload shows the new name
    _revert(c, r.json()["receipt"])
    assert wrig.fb.dump["lights"][LIGHT]["name"] == old
    assert f'<dd data-f="name">{escape(old)}</dd>' in c.get(LIGHT_PAGE).text


def test_power_on_and_sensitivity_show_on_a_reload(live_app: LiveApp, wrig: WRig) -> None:  # noqa: F811
    c, _, _ = live_app
    assert _w(c, f"config/light/{B}/{LIGHT}/startup", json={"mode": "lastonstate"}).status_code == 200
    assert f'<dd data-f="startup">{power_on_words("lastonstate")}</dd>' in c.get(LIGHT_PAGE).text
    assert _w(c, f"config/motion/{B}/{MOTION}", json={"sensitivity": 0}).status_code == 200
    assert '<dd data-f="sensitivity">0 of 4</dd>' in c.get(MOTION_PAGE).text


@pytest.mark.parametrize("route,body", [(f"light/{B}/{LIGHT}/startup", {"mode": "nonsense"}),
                                        (f"motion/{B}/{MOTION}", {"sensitivity": 5}),
                                        (f"motion/{B}/{MOTION}", {"sensitivity": -1}),
                                        (f"light/{B}/{LIGHT}/name", {"name": "x" * 33})],
                         ids=["unknown-mode", "above-max", "below-zero", "long-name"])
def test_out_of_range_values_are_refused_with_nothing_sent(live_app: LiveApp, wrig: WRig, route: str,  # noqa: F811
                                                           body: dict[str, Any]) -> None:
    c, _, _ = live_app
    n = len(wrig.fb.writes)
    r = _w(c, f"config/{route}", json=body)
    assert r.status_code == 400 and r.json()["code"] == "SHAPE", r.text
    assert _sent(wrig, n) == []


# ---------------------------------------------------------------- a read-only bridge

@pytest.fixture
def ro_app(wrig: WRig, tmp_path: Path) -> Iterator[TestClient]:  # noqa: F811
    """The same wiring with `HUE_BRIDGE_UI_WRITABLE_BRIDGES=none`: the off switch."""
    secret = secrets.token_urlsafe(32)
    (tmp_path / "secret").write_text(secret)
    env = {"HUE_BRIDGE_UI_BRIDGES": f"{B}@127.0.0.1:{wrig.port}", f"HUE_BRIDGE_UI_KEYFILE_{B}": str(wrig.keyfile),
           "HUE_BRIDGE_UI_CA": str(wrig.pki.ca), "HUE_BRIDGE_UI_SECRET_FILE": str(tmp_path / "secret"),
           "HUE_BRIDGE_UI_DB": str(tmp_path / "d.db"), "HUE_BRIDGE_UI_SSE": "0", "HUE_BRIDGE_UI_WRITABLE_BRIDGES": "none",
           "HUE_BRIDGE_UI_JOURNAL_DIR": str(tmp_path / "j"), "HUE_BRIDGE_UI_ALLOWED_HOSTS": "ui.example"}
    rt = Runtime(load({**HOUSE_ENV, **env}))
    rt.start_live(threads=False)
    rt.open_writers()
    app = build_app(rt)
    c = TestClient(app, base_url="https://ui.example",
                   headers={"x-hue-bridge-ui-secret": secret, "x-hue-bridge-ui-principal": "ace", "origin": "https://ui.example"})
    try:
        yield c
    finally:
        c.close()
        rt.close()


@pytest.mark.parametrize("page,marker,buttons", [(LIGHT_PAGE, "light", (">Rename light<", ">Set power-on behaviour<")),
                                                 (MOTION_PAGE, "motion", (">Set sensitivity<",))],
                         ids=["light", "motion"])
def test_read_only_bridge_draws_the_controls_disabled_with_the_reason(ro_app: TestClient, wrig: WRig, page: str,  # noqa: F811
                                                                      marker: str, buttons: tuple[str, ...]) -> None:
    html = ro_app.get(page).text
    box = _settings(html, marker)
    assert "<form" not in box and 'data-ro="1"' in box  # nothing a browser could submit
    for b in buttons:
        assert f'<button type="submit" class="pbtn" disabled{b}' in box
    assert all(" disabled" in tag for tag in re.findall(r"<(?:input|select)\b[^>]*>", box))
    assert f"<p class=\"hint\" data-ro-reason>{RO_SETTINGS}</p>" in box


def test_read_only_bridge_refuses_every_settings_write(ro_app: TestClient, wrig: WRig) -> None:  # noqa: F811
    n = len(wrig.fb.writes)
    for route, body, *_ in CASES:
        r = _w(ro_app, f"config/{route}", json=body)
        assert r.status_code in (403, 404, 405), (route, r.status_code)  # no write route behind the off switch
    assert _sent(wrig, n) == []


def test_unwritable_bridge_id_is_refused_on_a_writable_server(live_app: LiveApp, wrig: WRig) -> None:  # noqa: F811
    c, _, _ = live_app
    n = len(wrig.fb.writes)
    for route, body, *_ in CASES:
        r = _w(c, f"config/{route.replace(B, '001788FFFE000000')}", json=body)
        assert r.status_code == 403 and r.json()["reason"] == "bridge_not_writable", r.text
    assert _sent(wrig, n) == []
