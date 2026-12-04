"""The light and motion-sensor settings in a real browser against Hue Bridge UI's own app over the writable fake bridge
(`scene_site`): the new value shows in place with an Undo beside it, nothing navigates, and Undo puts the device back.
Skipped where Playwright or its Chromium is not installed.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any

import pytest

pytest.importorskip("playwright.sync_api")

from tests.web.test_in_place_results_browser import _stays, browser, scene_site  # noqa: E402,F401  (fixtures)
from tests.writer.conftest import WRig, wrig  # noqa: E402,F401  (fixture)
from tests.writer.test_controls_write_paths import B  # noqa: E402

LIGHT, MOTION = "8", "3"
SETTINGS = "[data-settings={}] .wnote"


def _undo_in_place(pg: Any, kind: str, label: str) -> None:
    pg.click(f"[data-settings={kind}] .wnote .wundo")
    _stays(pg, SETTINGS.format(kind), f"Undone: {label}.")


@pytest.mark.parametrize("w", [390, 1280], ids=["phone", "laptop"])
def test_rename_and_power_on_show_in_place_and_undo(scene_site: str, browser: Any, wrig: WRig, w: int) -> None:  # noqa: F811
    lt = wrig.fb.dump["lights"][LIGHT]
    old_name, old_mode = lt["name"], lt["config"]["startup"]["mode"]
    pg = browser(f"{scene_site}/devices/middle/light/{LIGHT}", w=w, h=844)

    pg.fill("[data-cfg=name] [name=name]", "Test closet")
    pg.click("[data-cfg=name] button[type=submit]")
    _stays(pg, SETTINGS.format("light"), "Renamed to Test closet. The bridge read it back.")
    assert pg.inner_text("[data-settings=light] [data-f=name]") == "Test closet" and lt["name"] == "Test closet"
    assert pg.inner_text("#toast .msg") == "Renamed to Test closet"
    _undo_in_place(pg, "light", "Renamed to Test closet")
    assert pg.inner_text("[data-settings=light] [data-f=name]") == old_name and lt["name"] == old_name
    assert pg.input_value("[data-cfg=name] [name=name]") == old_name

    pg.select_option("[data-cfg=startup] [name=mode]", "safety")
    pg.click("[data-cfg=startup] button[type=submit]")
    _stays(pg, SETTINGS.format("light"), "Power-on: On, at the default bright white.")
    assert lt["config"]["startup"]["mode"] == "safety"
    assert pg.inner_text("[data-settings=light] [data-f=startup]") == "On, at the default bright white"
    _undo_in_place(pg, "light", "Power-on: On, at the default bright white")
    assert lt["config"]["startup"]["mode"] == old_mode
    assert pg.input_value("[data-cfg=startup] [name=mode]") == old_mode


@pytest.mark.parametrize("w", [390, 1280], ids=["phone", "laptop"])
def test_sensitivity_shows_in_place_and_undo(scene_site: str, browser: Any, wrig: WRig, w: int) -> None:  # noqa: F811
    cfg = wrig.fb.dump["sensors"][MOTION]["config"]
    old = cfg["sensitivity"]
    new = 0 if old else cfg["sensitivitymax"]
    pg = browser(f"{scene_site}/devices/middle/motion/{MOTION}", w=w, h=844)
    pg.select_option("[data-cfg=sensitivity] [name=sensitivity]", str(new))
    pg.click("[data-cfg=sensitivity] button[type=submit]")
    label = f"Sensitivity: {new} of {cfg['sensitivitymax']}"
    _stays(pg, SETTINGS.format("motion"), f"{label}. The bridge read it back.")
    assert cfg["sensitivity"] == new
    _undo_in_place(pg, "motion", label)
    assert cfg["sensitivity"] == old
    assert pg.inner_text("[data-settings=motion] [data-f=sensitivity]") == f"{old} of {cfg['sensitivitymax']}"
    assert pg.input_value("[data-cfg=sensitivity] [name=sensitivity]") == str(old)


def test_undo_shows_what_the_bridge_holds_after_another_app_renamed(scene_site: str, browser: Any,  # noqa: F811
                                                                    wrig: WRig) -> None:  # noqa: F811
    """Another app renames the light after the page loaded: Undo puts back THAT name (the receipt's pre-image),
    and the settings row shows the name the revert read back, not the page's stale copy."""
    lt = wrig.fb.dump["lights"][LIGHT]
    pg = browser(f"{scene_site}/devices/middle/light/{LIGHT}")
    lt["name"] = "Hall"  # the other app's rename, behind this page
    pg.fill("[data-cfg=name] [name=name]", "Office")
    pg.click("[data-cfg=name] button[type=submit]")
    _stays(pg, SETTINGS.format("light"), "Renamed to Office.")
    _undo_in_place(pg, "light", "Renamed to Office")
    assert lt["name"] == "Hall"
    assert pg.inner_text("[data-settings=light] [data-f=name]") == "Hall"
    assert pg.input_value("[data-cfg=name] [name=name]") == "Hall"


@pytest.mark.parametrize("outcome,post,shown", [("unknown", None, None), ("lost_race", {"name": "Hall"}, "Hall")],
                         ids=["no-read-back", "lost-race"])
def test_unconfirmed_rename_never_shows_the_submitted_name(scene_site: str, browser: Any, wrig: WRig,  # noqa: F811
                                                            outcome: str, post: Any, shown: Any) -> None:
    """A receipt the bridge did not confirm: the page keeps the last value the bridge reported (the read-back when
    there is one), says it is not confirmed, and offers no success toast or Undo."""
    old = wrig.fb.dump["lights"][LIGHT]["name"]
    pg = browser(f"{scene_site}/devices/middle/light/{LIGHT}")
    rec = {"receipt_id": "r-unconfirmed", "bridge_id": B,
           "ops": [{"addr": f"/lights/{LIGHT}", "kind": "modify", "pre_image": {"name": old},
                    "post_image": post, "outcome": outcome}]}
    pg.route("**/api/write/config/**", lambda route: route.fulfill(status=200, content_type="application/json",
                                                                   body=json.dumps({"receipt": rec})))
    pg.fill("[data-cfg=name] [name=name]", "Test closet")
    pg.click("[data-cfg=name] button[type=submit]")
    _stays(pg, SETTINGS.format("light"), f"Not confirmed: the bridge did not confirm the change ({outcome}).")
    assert pg.inner_text("[data-settings=light] [data-f=name]") == (shown or old)
    assert pg.inner_text("#toast .msg") == f"Not confirmed by the bridge ({outcome})"
    assert pg.locator("[data-settings=light] .wnote .wundo").count() == 0
    assert not pg.locator("#toast .undo").is_visible()


@pytest.fixture
def custom_without_settings(wrig: WRig) -> Iterator[None]:  # noqa: F811
    """The light's power-on mode is custom with no saved settings: Hue Bridge UI does not offer it."""
    wrig.fb.dump["lights"][LIGHT]["config"]["startup"] = {"mode": "custom", "configured": True}
    yield


def test_power_on_placeholder_refuses_set_until_a_mode_is_chosen(custom_without_settings: None, scene_site: str,
                                                                 browser: Any, wrig: WRig) -> None:  # noqa: F811
    pg = browser(f"{scene_site}/devices/middle/light/{LIGHT}")
    assert pg.input_value("[data-cfg=startup] [name=mode]") == ""
    n = len(wrig.fb.writes)
    pg.click("[data-cfg=startup] button[type=submit]")
    pg.wait_for_timeout(1000)
    assert len(wrig.fb.writes) == n and wrig.fb.dump["lights"][LIGHT]["config"]["startup"]["mode"] == "custom"
    pg.select_option("[data-cfg=startup] [name=mode]", "safety")
    pg.click("[data-cfg=startup] button[type=submit]")
    _stays(pg, SETTINGS.format("light"), "Power-on: On, at the default bright white.")
    assert wrig.fb.dump["lights"][LIGHT]["config"]["startup"]["mode"] == "safety"
