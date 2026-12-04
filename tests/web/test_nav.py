"""Navigation + widths."""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

import pytest

from hue_bridge_ui.web.model import Bridge, Group, room_from_rules
from tests.web.test_web import Served, serve_offline

FRONT, MIDDLE = "EC5EEDFFFE1475F8", "EC5EEDFFFEAF55DC"


@pytest.fixture
def served(tmp_path: Path) -> Iterator[Served]:
    yield from serve_offline(tmp_path, poison=False)


# ---------------------------------------------------------------- room from rule targets (unit)
_B = Bridge(id="X", name="X Bridge", slug="x", ip="", apiversion="", reachable=True, capabilities=None, meta={})


def _g(gid: str, name: str, typ: str = "Room") -> Group:
    return Group(bid="X", id=gid, name=name, type=typ, klass="", lights=[], bridge=_B)


def _rule(sensor: str, *groups: str, status: str = "enabled") -> tuple[str, Mapping[str, Any]]:
    return (f"r{sensor}{''.join(groups)}{status}", {
        "status": status, "conditions": [{"address": f"/sensors/{sensor}/state/buttonevent", "operator": "eq",
                                          "value": "1002"}],
        "actions": [{"address": f"/groups/{g}/action", "method": "PUT", "body": {"on": True}} for g in groups]})


GROUPS = [_g("1", "Kitchen"), _g("2", "Pantry"), _g("3", "Kitchen Island", "Zone"), _g("0", "All", "LightGroup")]


def test_room_is_the_most_targeted_room() -> None:
    rules = [_rule("5", "2"), _rule("5", "2"), _rule("5", "1")]
    assert room_from_rules("Kitchen Switch", ["5"], rules, GROUPS) == (GROUPS[1], False)


def test_zones_group0_and_disabled_rules_count_toward_no_room() -> None:
    rules = [_rule("5", "3"), _rule("5", "3"), _rule("5", "0"), _rule("5", "2", status="disabled"), _rule("5", "1")]
    assert room_from_rules("Odd Name", ["5"], rules, GROUPS) == (GROUPS[0], False)


def test_tie_goes_to_the_room_sharing_name_words() -> None:
    rules = [_rule("5", "1"), _rule("5", "2")]
    assert room_from_rules("Pantry Dimmer", ["5"], rules, GROUPS) == (GROUPS[1], False)


def test_unbroken_tie_or_no_room_target_falls_back_to_by_name() -> None:
    tied = [_rule("5", "1"), _rule("5", "2")]
    assert room_from_rules("Hall Dimmer", ["5"], tied, GROUPS) == (None, True)
    assert room_from_rules("Kitchen Dimmer", ["5"], [_rule("5", "3")], GROUPS) == (GROUPS[0], True)
    # another device's rules never count
    assert room_from_rules("Kitchen Dimmer", ["6"], [_rule("5", "2")], GROUPS) == (GROUPS[0], True)


def test_companion_entries_count_motion_rule_on_lightlevel() -> None:
    rules = [_rule("8", "2")]  # a rule on the motion sensor's light-level companion (id 8)
    assert room_from_rules("Sensor", ["7", "8"], rules, GROUPS) == (GROUPS[1], False)


# ---------------------------------------------------------------- room from rule targets, on the fixtures
def _drow_names(html: str) -> list[str]:
    return re.findall(r'<a class="drow dark" href="/devices/[^"]+"><span class="dev">.*?<span class="nm">(.*?)</span>', html)


def test_guest_bathroom_lists_the_accessories_whose_rules_target_group_93(served: Served) -> None:
    """/room/front/93 once said 0 switches. The dimmer (sensor 69) has 3 enabled rules on groups/93/action."""
    r = served.get("/room/front/93")
    assert r.status_code == 200
    names = _drow_names(r.text)
    assert "Guest Bathroom Dimmer" in names, names
    # the wall module (sensor 74) only targets zones 89/92, so it lands here by name (Room before Zone)
    assert "Guest Bathroom Switch" in names, names
    # the dimmer row links to its own device page, and that page links back to the room (by rule targets, not "by name")
    dev = served.get("/devices/front/dimmer/69").text
    assert '<dt>Room</dt><dd><a href="/room/front/93">Guest Bathroom</a>' in dev


def test_room_link_resolves(served: Served) -> None:
    dev = served.get("/devices/front/dimmer/69").text
    href = re.search(r'<dt>Room[^<]*</dt><dd><a href="([^"]+)"', dev)
    assert href is not None
    assert served.get(href.group(1)).status_code == 200


def test_by_name_label_stays_when_no_rule_targets_a_room(served: Served) -> None:
    # Front wall 97 "Hallway Switch" has no enabled rule on a Room: the name guess, labelled
    dev = served.get("/devices/front/wall/97").text
    assert "<dt>Room (by name)</dt>" in dev


# ---------------------------------------------------------------- bridge chips (switches only: a real filter)
@pytest.mark.parametrize("path", ["/switches"])
def test_bridge_chips_on_switches(served: Served, path: str) -> None:
    html = served.get(f"{path}?bridge=backyard").text
    nav = re.search(r'<nav class="bchips" aria-label="Bridge">(.*?)</nav>', html)
    assert nav is not None
    chips = re.findall(r'<a class="chip( chip-selected)?" href="([^"]+)"[^>]*>([^<]+)</a>', nav.group(1))
    assert sorted(c[2] for c in chips) == ["back", "backyard", "front", "middle"]
    assert [c[2] for c in chips if c[0]] == ["backyard"]
    assert all(c[1].startswith(f"{path}?bridge=") for c in chips)


def test_switches_chip_filters_to_one_bridge(served: Served) -> None:
    html = served.get("/switches?bridge=middle&kind=motion").text
    assert html.count('class="acc"') == 6  # Middle has 6 motion sensors
    assert "/switches?bridge=front&amp;kind=motion" in html or "/switches?bridge=front&kind=motion" in html


def _open_bridges(html: str) -> list[str]:
    return re.findall(r'<section class="bridge open" id="br-([^"]+)">', html)


def test_search_still_spans_every_bridge(served: Served) -> None:
    html = served.get("/devices?q=dimmer").text
    assert sorted(_open_bridges(html)) == ["back", "backyard", "front", "middle"]
    assert "chip-selected" not in html


def test_devices_has_no_bridge_chips(served: Served) -> None:
    for path in ("/devices", "/devices?bridge=backyard", "/devices?q=dimmer", "/devices?open=front,back"):
        assert 'class="bchips"' not in served.get(path).text, path


def test_devices_first_load_opens_the_first_bridge(served: Served) -> None:
    html = served.get("/devices").text
    assert _open_bridges(html) == ["front"]
    # its header closes it; another header adds its bridge to the open set (house order), keeping this one
    assert 'href="/devices?open=#br-front" aria-expanded="true"' in html
    assert 'href="/devices?open=front,middle#br-middle" aria-expanded="false"' in html


def test_two_bridges_open_at_once_and_each_header_toggles_only_itself(served: Served) -> None:
    html = served.get("/devices?open=middle,front").text
    assert _open_bridges(html) == ["front", "middle"]
    assert 'href="/devices?open=middle#br-front" aria-expanded="true"' in html
    assert 'href="/devices?open=front#br-middle" aria-expanded="true"' in html
    assert 'href="/devices?open=front,back,middle#br-back" aria-expanded="false"' in html
    # every bridge closed is a state of its own, not the first-load default
    assert _open_bridges(served.get("/devices?open=").text) == []
    assert _open_bridges(served.get("/devices?open=front,nowhere").text) == ["front"]


def test_old_bridge_link_still_opens_that_bridge(served: Served) -> None:
    assert _open_bridges(served.get("/devices?bridge=backyard").text) == ["backyard"]
    assert _open_bridges(served.get("/devices?bridge=none").text) == []


def test_search_opens_every_bridge_with_a_match(served: Served) -> None:
    # "closet" matches rows on Front and Middle only: with no open set both open; the rest are not listed
    for path in ("/devices?q=closet", "/devices?q=closet&bridge=back"):
        html = served.get(path).text
        assert _open_bridges(html) == ["front", "middle"], path
        assert 'id="br-back"' not in html and 'id="br-backyard"' not in html, path
    some = served.get("/devices?q=zz-no-such-device").text
    assert _open_bridges(some) == [] and "Nothing on any bridge matches" in some


def test_under_a_search_a_header_toggles_only_its_bridge_and_keeps_the_search(served: Served) -> None:
    # a header tap during a search closes or reopens that bridge's section and keeps q in the URL
    html = served.get("/devices?q=closet").text
    assert 'href="/devices?q=closet&amp;open=middle#br-front" aria-expanded="true"' in html
    assert 'href="/devices?q=closet&amp;open=front#br-middle" aria-expanded="true"' in html
    html = served.get("/devices?q=closet&open=middle").text
    assert _open_bridges(html) == ["middle"] and 'id="br-front"' in html  # Front still listed, closed
    assert 'href="/devices?q=closet&amp;open=front%2Cmiddle#br-front" aria-expanded="false"' in html
    assert 'href="/devices?q=closet&amp;open=#br-middle" aria-expanded="true"' in html
    assert _open_bridges(served.get("/devices?q=closet&open=").text) == []
    assert 'value="closet"' in served.get("/devices?q=closet&open=").text  # the box still holds the search


# ---------------------------------------------------------------- /bridge/<slug>
def test_bridge_slug_page_renders(served: Served) -> None:
    r = served.get("/bridge/front")
    assert r.status_code == 200
    html = r.text
    assert "<h2>Front Bridge</h2>" in html
    assert "Rules by owner" in html and "iConnectHue" in html
    for href in ("/devices?bridge=front", "/switches?bridge=front", "/scenes", "/bridge/front/advanced"):
        assert f'href="{href}"' in html, href
    assert served.get("/bridge/front/advanced").status_code == 200


@pytest.mark.parametrize("bid,slug", [(FRONT, "front"), (MIDDLE, "middle"), (MIDDLE.lower(), "middle")])
def test_bridge_id_form_redirects_to_slug(served: Served, bid: str, slug: str) -> None:
    r = served.get(f"/bridge/{bid}")
    assert r.status_code == 307 and r.headers["location"] == f"/bridge/{slug}"


def test_unknown_bridge_404(served: Served) -> None:
    assert served.get("/bridge/nowhere").status_code == 404


# ---------------------------------------------------------------- 390: meta leads with the room; back links
def test_meta_line_leads_with_room(served: Served) -> None:
    html = served.get("/devices?bridge=backyard").text
    metas = re.findall(r'<span class="pr">(.*?)</span></span>', html)
    assert metas
    led = [m for m in metas if m.startswith("<em>") or m.startswith("in no room")]
    assert len(led) == len(metas), [m for m in metas if m not in led][:5]


@pytest.mark.parametrize("path", ["/devices/middle/light/8", "/devices/middle/plug/1", "/devices/middle/motion/3",
                                  "/devices/back/dial/93", "/devices/front/dimmer/26", "/devices/front/wall/74"])
def test_device_pages_back_to_their_bridge(served: Served, path: str) -> None:
    slug = path.split("/")[2]
    assert f'<a class="back" href="/devices?bridge={slug}">' in served.get(path).text


def test_no_inline_style_on_new_pages(served: Served) -> None:
    for path in ("/bridge/front", "/devices?bridge=backyard", "/switches?bridge=middle", "/room/front/93"):
        assert " style=" not in served.get(path).text, path


# ---------------------------------------------------------------- home: All by default, a room/zone search
def test_home_defaults_to_all(served: Served) -> None:
    html = served.get("/").text
    assert html.count('<article class="tile') == 59  # 28 rooms + 31 zones, as /?f=all
    assert re.findall(r'<a href="/\?f=(\w+)" class="on">', html) == ["all"]
    for f, n in (("room", 28), ("zone", 31), ("bogus", 59)):
        assert served.get(f"/?f={f}").text.count('<article class="tile') == n, f
    assert re.findall(r'<a href="/\?f=(\w+)" class="on">', served.get("/?f=room").text) == ["room"]


def test_home_filter_reads_all_rooms_zones(served: Served) -> None:
    """All sits first, then Rooms, then Zones (owner request); the f= values are unchanged."""
    html = served.get("/").text
    nav = re.search(r'<nav class="seg" aria-label="Show">(.*?)</nav>', html, re.S)
    assert nav is not None
    assert re.findall(r'<a href="/\?f=(\w+)"[^>]*>([^<]+)</a>', nav.group(1)) == [
        ("all", "All"), ("room", "Rooms"), ("zone", "Zones")]


def test_home_search_markup(served: Served) -> None:
    html = served.get("/").text
    assert re.search(r'<form class="searchrow" method="get" id="tilesearch" role="search"><svg[^>]*>.*?</svg>'
                     r'<input type="search" [^>]*aria-label="Search rooms and zones"', html)
    assert '<button type="button" class="clr" aria-label="Clear search" hidden>' in html
    assert '<p class="hint" id="tilenone" role="status" hidden>No room or zone matches.</p>' in html  # announced
    # every tile carries the name the search reads, next to its live-state token
    tiles = re.findall(r'<article class="tile[^"]*" data-name="([^"]+)" data-ls="[^"]+">', html)
    assert len(tiles) == 59
    # the search sits above the tiles, below the Pinned strip (which it does not filter)
    assert html.index('class="favs"') < html.index('id="tilesearch"') < html.index('class="tiles"')
