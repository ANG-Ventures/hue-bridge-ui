"""Plain words and the page's links, in-process, GET only."""

from __future__ import annotations

import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from hue_bridge_ui.web.app import DEMO_TEXT
from tests.web.test_programmer import _text
from tests.web.test_web import Served, serve_offline

FRONT = "EC5EEDFFFE1475F8"


@pytest.fixture
def served(tmp_path: Path) -> Iterator[Served]:
    yield from serve_offline(tmp_path, poison=False)


def test_capacity_links_advanced_by_slug_and_advanced_goes_back_to_the_bridge(served: Served) -> None:
    """Every capacity panel links its advanced page by slug; the advanced page's back link is the bridge page."""
    cap = served.get("/capacity").text
    assert re.findall(r'href="/bridge/([^"/]+)/advanced"', cap) == ["front", "back", "middle", "backyard"]
    assert f"/bridge/{FRONT}/advanced" not in cap
    adv = served.get("/bridge/front/advanced").text
    assert '<a class="back" href="/bridge/front">' in adv and 'class="back" href="/capacity"' not in adv


def test_advanced_page_speaks_plain_words(served: Served) -> None:
    """No spec section, no raw ownership verdict as a badge; the badge classes still carry the verdict."""
    adv = served.get("/bridge/middle/advanced").text
    t = _text(adv)
    assert "core spec" not in t and "shared_unowned" not in t and "recovered_claim" not in t
    assert 'class="badge own-shared_unowned"' in adv and ">shared</span>" in adv and "another app's" in t
    # the page classifies without Hue Bridge UI's receipts: it says "marked", never "no record"
    assert ">marked Hue Bridge UI</span>" in adv and "no record" not in t


def test_devices_inventory_one_line_and_capacity_chips(served: Served) -> None:
    """A short inventory line (the full breakdown is its title); a bridge's capacity numbers are stat chips."""
    t = served.get("/devices").text
    assert ">82 lights · 18 plugs · 49 switches · 12 sensors</div>" in t
    sec = t.split('class="bridge open"', 1)[1].split("</section>", 1)[0]
    stats = re.findall(r'<span class="stat"><b>[^<]+</b> ([a-z ]+)</span>', sec)
    assert stats == ["lights", "rules", "scenes", "sensor slots"]
    assert not re.search(r'class="sub">\s*·', sec)  # no stray leading dot


def test_programmer_and_plan_have_no_internal_wording(served: Served) -> None:
    """The button names what it does; no phase, card or hardening jargon reaches the page."""
    for p in ("/program/middle/62", "/program/front/26", "/program/middle/62/plan"):
        t = _text(served.get(p).text)
        assert "Phase " + "3" not in t and not re.search(r"\bt_[0-9a-f]{8}\b", t) and "automation-core" not in t, p
        assert "Preview what will be written" not in t, p
    assert "Preview the install" in served.get("/program/middle/62").text


def test_accessory_counts_idle_gestures_on_one_line(served: Served) -> None:
    """Only gestures with a rule are listed; the rest are one line."""
    page = served.get("/devices/middle/dimmer/62").text
    n = int(re.search(r'data-idle="(\d+)"', page).group(1))  # type: ignore[union-attr]
    shown = len(re.findall(r'class="ncell" data-cell=', page))
    assert shown >= 1 and n + shown == 16 and "nnone" not in page
    assert f"{n} gestures do nothing." in _text(page)


def test_marked_rows_say_install_records_were_not_checked(served: Served, monkeypatch: pytest.MonkeyPatch) -> None:
    """A "marked Hue Bridge UI" row's badge tooltip says this page did not check
    the install records, never the raw "tag without receipt" verdict (hue_bridge_ui/core/ownership.py's reason for a tag
    with no receipt, which is every tagged row here: the page classifies with no receipts)."""
    from hue_bridge_ui.web import app as web_app

    real = web_app._badge_rows

    def rows(view: Any, bridge_id: str, cls: str) -> list[dict[str, Any]]:  # the fixture house has no tagged item
        extra = [{"id": "900", "body": {"name": "tagged"}, "own": "recovered_claim", "why": "tag without receipt"},
                 {"id": "901", "body": {"name": "mirror"}, "own": "recovered_claim",
                  "why": "v1 mirror of v2: tag without receipt"}]
        return real(view, bridge_id, cls) + (extra if cls == "rules" else [])

    monkeypatch.setattr(web_app, "_badge_rows", rows)
    adv = served.get("/bridge/middle/advanced").text
    titles = re.findall(r'<span class="badge own-recovered_claim" title="([^"]*)"', adv)
    assert titles == ["carries Hue Bridge UI&#39;s mark; install records were not checked on this page",
                      "v1 mirror of v2: carries Hue Bridge UI&#39;s mark; install records were not checked on this page"]
    assert "tag without receipt" not in adv


def test_no_page_shows_a_phase_number(served: Served) -> None:
    """The automations note says it the way the programmer does, and no page prints "Phase N"."""
    for p in ("/automations", "/automations?bridge=front", "/automations?bridge=backyard", "/program/front/26", "/",
              "/scenes", "/effects", "/devices", "/capacity"):
        t = _text(served.get(p).text)
        assert not re.search(r"\bPhase \d", t), p
    t = served.get("/automations?bridge=backyard").text
    assert DEMO_TEXT in t and "only on the Middle bridge" not in t  # offline: the one demo sentence
