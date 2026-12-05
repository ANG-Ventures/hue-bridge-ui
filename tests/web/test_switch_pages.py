"""Switch pages.

* the "what it does now" grid on the accessory page (lock 1)
* the conflict check per PHYSICAL INPUT (lock 2), in the plan and at install (ack by rule id)
* the headroom line (lock 3)
"""

from __future__ import annotations

import html
import json
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import pytest
from fastapi.testclient import TestClient

from hue_bridge_ui.control import DirectControl
from hue_bridge_ui.control.automation import plan_digest
from hue_bridge_ui.model.automation import Automation, Behavior, Button, Presence, Rotary, SetGroup, StepGroup
from hue_bridge_ui.web import programs as prog
from hue_bridge_ui.web.app import CSRF_HEADER, PRINCIPAL_HEADER, SECRET_HEADER, create_app
from tests._fixtures import DEV_BRIDGE
from hue_bridge_ui.writer.errors import WriteRefused
from tests.compiler.test_install import R, r  # noqa: F401  (the RuleBridge + writer fixture)
from tests.web.test_programmer import SECRET, _Cache, _pc, _text

DIMMER, WALL, MOTION = "60", "61", "3"  # Middle Mid Closet Dimmer (RWL022), Living Room Bar Lights (RDM004, no rules)
ROTARY = "900"  # planted ZLLRelativeRotary (Middle has no dial)


def _cond(sensor: str, value: int | str, attr: str = "buttonevent", op: str = "eq") -> dict[str, Any]:
    return {"address": f"/sensors/{sensor}/state/{attr}", "operator": op, "value": str(value)}


def _rule(name: str, *conds: Mapping[str, Any], status: str = "enabled", owner: str = "foreign") -> dict[str, Any]:
    return {"name": name, "owner": owner, "status": status, "recycle": False,
            "conditions": [*conds, {"address": conds[0]["address"].rsplit("/", 1)[0] + "/lastupdated",
                                    "operator": "dx"}] if conds else [],
            "actions": [{"address": "/groups/82/action", "method": "PUT", "body": {"on": True}}]}


def _btn(sensor: str, n: int, gesture: str = "short_release") -> Automation:
    return Automation("c2", "Switch test", (Behavior(Button(sensor, n, gesture), (SetGroup("82", on=True),)),))  # type: ignore[arg-type]


# =============================================================== the conflict check, pure (the four fixtures + the negative control)
@pytest.mark.parametrize("case,rules,source,want", [
    ("a: foreign press 1000 vs ours tap 1002", {"7": _rule("f", _cond("60", 1000))}, _btn("60", 1), ["7"]),
    ("b: foreign tap 1002 vs ours let-go 1003", {"7": _rule("f", _cond("60", 1002))}, _btn("60", 1, "long_release"),
     ["7"]),
    ("c: foreign rotary vs ours ring", {"7": _rule("f", _cond("900", 0, "expectedrotation", "gt"))},
     Automation("c2", "Switch", (Behavior(Rotary("900", True), (StepGroup("82", bri_inc=20),)),)), ["7"]),
    ("d: foreign presence vs ours motion", {"7": _rule("f", _cond("3", "true", "presence"))},
     Automation("c2", "Switch", (Behavior(Presence("3", True), (SetGroup("82", on=True),)),)), ["7"]),
    ("negative: foreign on button 2 vs ours on button 1", {"7": _rule("f", _cond("60", 2002))}, _btn("60", 1), []),
    ("disabled foreign rule does not run", {"7": _rule("f", _cond("60", 1002), status="disabled")}, _btn("60", 1), []),
    ("resourcedeleted does not run", {"7": _rule("f", _cond("60", 1000), status="resourcedeleted")}, _btn("60", 1), []),
    ("another sensor's button 1", {"7": _rule("f", _cond("62", 1002))}, _btn("60", 1), []),
    ("target group is not part of the test", {"7": {**_rule("f", _cond("60", 1001)), "actions": [
        {"address": "/groups/5/action", "method": "PUT", "body": {"on": False}}]}}, _btn("60", 1), ["7"]),
])
def test_conflict_is_per_physical_input(case: str, rules: dict[str, Any], source: Automation, want: list[str]) -> None:
    assert prog.conflicts(list(rules.items()), source) == want, case


# =============================================================== the grid (lock 1), pure
def _row(rid: str, body: Mapping[str, Any], ours: bool = False) -> dict[str, Any]:
    return {"id": rid, "name": str(body.get("name")), "status": str(body.get("status")), "cls": "own-foreign",
            "who": "iConnectHue", "words": "", "body": body, "ours": ours}


def test_grid_places_each_rule_in_its_button_and_gesture() -> None:
    rows = [_row("1", _rule("on tap", _cond("60", 1002))), _row("2", _rule("brighter press", _cond("60", 2000))),
            _row("3", _rule("helper", _cond("60", "PT00:00:05", "lastupdated", "ddx"))),
            _row("4", _rule("off", _cond("60", 4000), status="disabled"))]
    g = prog.switch_grid("dimmer", 1, "", "60", None, rows)
    assert g.cols == ("tap", "hold", "let go after hold", "press")
    filled = {(i, j): [r["id"] for r in c] for i, row in enumerate(g.rows) for j, c in enumerate(row.cells) if c}
    assert filled == {(0, 0): ["1"], (1, 3): ["2"], (3, 3): ["4"]}  # the disabled rule stays in its cell
    assert [r["id"] for r in g.helpers] == ["3"] and not any(row.both_run for row in g.rows)
    # both run: ours on tap + an enabled foreign rule on press of the same button
    g2 = prog.switch_grid("dimmer", 1, "", "60", None, [_row("9", _rule("ours", _cond("60", 2002)), ours=True), *rows])
    assert [row.both_run for row in g2.rows] == [False, True, False, False]


def test_range_and_wildcard_buttonevent_rules_cover_every_button() -> None:
    """A rule's buttonevent conditions are a conjunction. `eq`
    pins one event, `gt`/`lt` bound it and intersect, `dx` alone leaves it open. A binding conflicts with a rule
    whose interval meets n000..n003; the grid lists the rule in every cell its interval admits."""
    gt = _rule("above 1000", _cond("60", 1000, op="gt"))
    for n in (1, 2, 4):
        assert prog.conflicts([("7", gt)], _btn("60", n)) == ["7"], n
    lt = _rule("below 2000", _cond("60", 2000, op="lt"))
    assert prog.conflicts([("7", lt)], _btn("60", 1)) == ["7"] and prog.conflicts([("7", lt)], _btn("60", 4)) == []
    band = _rule("button 2 only", _cond("60", 1999, op="gt"), _cond("60", 3000, op="lt"))  # 2000..2999
    assert [n for n in range(1, 5) if prog.conflicts([("7", band)], _btn("60", n))] == [2]
    never = _rule("empty", _cond("60", 3000, op="gt"), _cond("60", 2000, op="lt"))
    assert not any(prog.conflicts([("7", never)], _btn("60", n)) for n in range(1, 5))
    inside = _rule("empty inside button 2", _cond("60", 2001, op="gt"), _cond("60", 2002, op="lt"))
    assert not any(prog.conflicts([("7", inside)], _btn("60", n)) for n in range(1, 5))
    anyb = _rule("any", _cond("60", "", op="dx"))
    assert all(prog.conflicts([("7", anyb)], _btn("60", n)) == ["7"] for n in range(1, 5))
    g = prog.switch_grid("dimmer", 1, "", "60", None, [_row("7", band), _row("9", _rule("o", _cond("60", 2002)), ours=True)])
    filled = {(i, j) for i, row in enumerate(g.rows) for j, c in enumerate(row.cells) if c and c[0]["id"] == "7"}
    assert filled == {(1, j) for j in range(4)} and not g.other
    assert [row.both_run for row in g.rows] == [False, True, False, False]
    assert [r["id"] for r in prog.switch_grid("dimmer", 1, "", "60", None, [_row("8", never)]).other] == ["8"]


def test_disabled_ours_rule_is_not_both_run() -> None:
    """`both run` needs an ENABLED rule of ours next to an enabled foreign one."""
    rows = [_row("1", _rule("f", _cond("60", 1000))),
            _row("9", _rule("ours off", _cond("60", 1002), status="disabled"), ours=True)]
    assert not prog.switch_grid("dimmer", 1, "", "60", None, rows).rows[0].both_run


def test_grid_shapes_follow_the_hardware() -> None:
    assert prog.switch_grid("wall", 2, "dualrocker", "61", None, []).cols == ("flip",)
    assert [r.label for r in prog.switch_grid("wall", 2, "dualrocker", "61", None, []).rows] == ["Input 1", "Input 2"]
    assert prog.switch_grid("wall", 1, "singlepushbutton", "61", None, []).cols == ("press",)
    dial = prog.switch_grid("dial", 1, "", "70", "71", [_row("5", _rule("ring", _cond("71", 0, "expectedrotation", "gt")))])
    assert dial.cols == ("tap", "hold") and dial.rows[-1].label == "Ring"
    assert [r["id"] for r in dial.rows[-1].cells[0]] == ["5"]


# =============================================================== HTTP over the writable fake (Middle, sensor 60)
def _isolate(r: R, sensor: str, plant: dict[str, dict[str, Any]]) -> None:  # noqa: F811
    """Make `sensor`'s rules exactly `plant` (foreign, owned by the fixture's iConnectHue key)."""
    rules = r.rb.dump["rules"]
    owner = next(iter(rules.values()))["owner"]
    for rid in [i for i, b in rules.items() if any(str(c.get("address", "")).startswith(f"/sensors/{sensor}/")
                                                   for c in b.get("conditions") or [])]:
        del rules[rid]
    for rid, body in plant.items():
        rules[rid] = {**body, "owner": owner}


class _NamedCache(_Cache):
    """The runtime cache also carries the whitelist names (owner badges say iConnectHue, not "other app")."""

    def bridge_meta(self, bridge_id: str) -> Mapping[str, Any]:
        wl = (self.full().get("config") or {}).get("whitelist") or {}
        return {**super().bridge_meta(bridge_id), "owner_names": {k: v.get("name", "") for k, v in wl.items()}}


def _web(r: R) -> tuple[TestClient, dict[str, str]]:  # noqa: F811
    """`test_programmer._web` over `_NamedCache`."""
    app = create_app(_NamedCache(r), secret=SECRET.encode(), principals=frozenset({"ace", "apollo"}),
                     allowed_hosts=frozenset({"ui.example"}), control=DirectControl({DEV_BRIDGE: r.w}, principal="ace"),
                     programs=_pc(r))
    c = TestClient(app, base_url="https://ui.example", raise_server_exceptions=False)
    h = {SECRET_HEADER: SECRET, PRINCIPAL_HEADER: "ace"}
    tok = c.get("/api/csrf", headers=h).json()["csrf"]
    return c, {**h, "origin": "https://ui.example", CSRF_HEADER: tok}


def _cell(page: str, key: str) -> str:
    m = re.search(rf'data-cell="{re.escape(key)}">(.*?)</div>(?=\s*<div class="ncell|\s*</div>)', page, re.S)
    assert m, key
    return _text(m.group(1))


def test_dimmer_page_badges_exactly_the_two_foreign_cells(r: R) -> None:  # noqa: F811
    """Unit: foreign rules on 1002 and 2000 render those two cells with iConnectHue; the other 14 gestures are
    not listed, they are counted on one line."""
    _isolate(r, DIMMER, {"901": _rule("XFD tap 1", _cond(DIMMER, 1002)), "902": _rule("XFD press 2", _cond(DIMMER, 2000))})
    c, h = _web(r)
    page = c.get(f"/devices/middle/dimmer/{DIMMER}", headers=h).text
    assert "What it does now" in _text(page)
    full = {f"{n}-{col}" for n in range(1, 5) for col in ("tap", "hold", "let go after hold", "press")}
    assert "iConnectHue" in _cell(page, "1-tap") and "XFD tap 1" in _cell(page, "1-tap")
    assert "iConnectHue" in _cell(page, "2-press") and "XFD press 2" in _cell(page, "2-press")
    for key in full - {"1-tap", "2-press"}:
        assert f'data-cell="{key}"' not in page, key
    assert "14 gestures do nothing." in _text(page)
    # the rule leads with what it does in words; its raw bridge name follows, small
    cell = re.search(r'data-cell="1-tap">(.*?)</div>\s*</div>', page, re.S)
    assert cell and re.search(r'<span class="nm">[^<]+</span><span class="pr">XFD tap 1</span>', cell.group(1)), page


def test_headroom_line_is_the_capacity_number(r: R) -> None:  # noqa: F811
    c, h = _web(r)
    caps = r.w.reader.capabilities()
    usable = max(0, caps["rules"]["available"] - 5)
    t = _text(c.get(f"/devices/middle/dimmer/{DIMMER}", headers=h).text)
    assert f"Middle Bridge: {usable} rule{'' if usable == 1 else 's'} Hue Bridge UI may use" in t
    assert "about" not in t.split("Hue Bridge UI may use")[0][-40:]


def _plan(c: TestClient, h: dict[str, str], did: str, q: Mapping[str, str]) -> tuple[str, dict[str, Any], str, list[str]]:
    page = c.get(f"/program/middle/{did}/plan?{urlencode(q)}", headers=h).text
    dg = re.search(r'data-digest="([0-9a-f]{16})"', page)
    src = re.search(r'name="source" value="([^"]+)"', page)
    assert dg and src, _text(page)[:600]
    ack = re.search(r'name="ack" value="([0-9,]*)"', page)
    return page, json.loads(html.unescape(src.group(1))), dg.group(1), (ack.group(1).split(",") if ack else [])


@pytest.mark.parametrize("plant,q", [
    ({"901": _rule("XFD press", _cond(DIMMER, 1000))}, {"g": "82", "b1_short_release": "on"}),  # (a)
    ({"901": _rule("XFD tap", _cond(DIMMER, 1002))}, {"g": "82", "b1_long_release": "off"}),  # (b)
])
def test_plan_lists_the_conflict_and_install_needs_the_ack(r: R, plant: dict[str, Any], q: dict[str, str]) -> None:  # noqa: F811
    _isolate(r, DIMMER, plant)
    before = json.dumps(r.rb.dump["rules"]["901"], sort_keys=True)
    struct = r.structure()
    c, h = _web(r)
    page, src, digest, ack = _plan(c, h, DIMMER, q)
    t = _text(page)
    assert "conflict: 1 enabled rule also run" in t and "rule 901" in t and "iConnectHue" in t
    assert "Both will run. I'll remove the old one in iConnectHue or later in Hue Bridge UI." in t
    assert re.search(r'<input type="checkbox" name="ack" value="901">', page)  # unchecked
    assert ack == ["901"]
    url = f"/api/write/program/{DEV_BRIDGE}/install"
    n = len(r.rb.writes)
    for body in ({"source": src, "digest": digest}, {"source": src, "digest": digest, "ack_conflicts": []},
                 {"source": src, "digest": digest, "ack_conflicts": ["901", "902"]},
                 {"source": src, "digest": digest, "ack_conflicts": ["7"]}):
        resp = c.post(url, json=body, headers=h)
        assert resp.status_code == 409 and resp.json()["code"] == "DEPENDENCY", resp.text
        assert resp.json()["reason"] == "foreign_conflict" and resp.json()["detail"] == "901"
    assert len(r.rb.writes) == n and r.ours_on_bridge() == []
    bad = c.post(url, json={"source": src, "digest": digest, "ack_conflicts": "901"}, headers=h)
    assert bad.status_code == 400 and bad.json()["reason"] == "ack_conflicts"
    ok = c.post(url, json={"source": src, "digest": digest, "ack_conflicts": ack}, headers=h)
    assert ok.status_code == 200, ok.text
    assert json.dumps(r.rb.dump["rules"]["901"], sort_keys=True) == before  # the foreign rule is never written
    url = f"/api/write/program/{DEV_BRIDGE}/uninstall/{ok.json()['receipt']['receipt_id']}"
    un = c.post(url, headers=h)
    assert un.status_code == 200 and r.ours_on_bridge() == [] and r.structure() == struct


def test_negative_control_other_button_installs_without_a_tick(r: R) -> None:  # noqa: F811
    _isolate(r, WALL, {"901": _rule("XFD input 2", _cond(WALL, 2000))})
    c, h = _web(r)
    page, src, digest, ack = _plan(c, h, WALL, {"g": "82", "b1_press": "toggle"})
    assert "conflict:" not in _text(page) and 'name="ack"' not in page and ack == []
    url = f"/api/write/program/{DEV_BRIDGE}/install"
    ok = c.post(url, json={"source": src, "digest": digest}, headers=h)
    assert ok.status_code == 200, ok.text
    url = f"/api/write/program/{DEV_BRIDGE}/uninstall/{ok.json()['receipt']['receipt_id']}"
    c.post(url, headers=h)
    assert r.ours_on_bridge() == []


def test_motion_and_ring_conflicts_at_the_seam(r: R) -> None:  # noqa: F811
    """(c) and (d) through ProgramControl on a fresh read: install refuses without the ack, lands with it."""
    rules = r.rb.dump["rules"]
    owner = next(iter(rules.values()))["owner"]
    r.rb.dump["sensors"][ROTARY] = {"name": "Planted Dial Ring", "type": "ZLLRelativeRotary", "modelid": "RDM002",
                                    "manufacturername": "Signify Netherlands B.V.",
                                    "uniqueid": "00:17:88:01:0b:00:00:01-01-fc00",
                                    "state": {"rotaryevent": 1, "expectedrotation": 0, "lastupdated": "none"},
                                    "config": {"on": True, "reachable": True}}
    rules["901"] = {**_rule("XFD ring", _cond(ROTARY, 0, "expectedrotation", "gt")), "owner": owner}
    pc = _pc(r)
    for src in (Automation("c2r", "Switch ring", (Behavior(Rotary(ROTARY, True), (StepGroup("82", bri_inc=20),)),)),
                Automation("c2m", "Switch motion", (Behavior(Presence(MOTION, True), (SetGroup("82", on=True),)),))):
        v = pc.view(DEV_BRIDGE)
        live = pc.conflicts(src, v)
        assert live, src.id
        d = plan_digest(pc.compile(src, v), v)
        with pytest.raises(WriteRefused) as e:
            pc.install(DEV_BRIDGE, src, d, "ace")
        assert e.value.reason == "foreign_conflict" and e.value.detail == ",".join(live)
        rec = pc.install(DEV_BRIDGE, src, d, "ace", ack_conflicts=live)
        pc.uninstall(DEV_BRIDGE, rec.receipt_id, "ace")
    assert pc.conflicts(Automation("c2r", "x", (Behavior(Rotary(ROTARY, True), (StepGroup("82", bri_inc=20),)),)),
                        pc.view(DEV_BRIDGE)) == ["901"]
    assert r.ours_on_bridge() == []


def test_ack_is_bound_to_the_ids_seen(r: R) -> None:  # noqa: F811
    """A foreign rule added after the preview changes the set: the old ack refuses."""
    _isolate(r, DIMMER, {"901": _rule("XFD press", _cond(DIMMER, 1000))})
    pc = _pc(r)
    src = _btn(DIMMER, 1)
    v = pc.view(DEV_BRIDGE)
    seen = pc.conflicts(src, v)
    d = plan_digest(pc.compile(src, v), v)
    owner = r.rb.dump["rules"]["901"]["owner"]
    r.rb.dump["rules"]["902"] = {**_rule("XFD hold", _cond(DIMMER, 1001)), "owner": owner}
    with pytest.raises(WriteRefused) as e:
        pc.install(DEV_BRIDGE, src, d, "ace", ack_conflicts=seen)
    assert e.value.reason == "foreign_conflict" and e.value.detail == "901,902" and r.ours_on_bridge() == []


_WATCH = {"name": "XFD any press", "status": "enabled", "recycle": False,  # fixture (e): lastupdated dx only
          "conditions": [_cond(DIMMER, "", "lastupdated", "dx")],
          "actions": [{"address": "/groups/82/action", "method": "PUT", "body": {"on": True}}]}


def test_lastupdated_watcher_conflicts_with_every_button() -> None:
    """Fixture (e): a rule whose sole condition is the sensor's `lastupdated dx` fires on every
    press, so it conflicts with a binding on any button and sits in every grid cell; a buttonevent condition beside
    it still narrows it."""
    for n in range(1, 5):
        assert prog.conflicts([("7", _WATCH)], _btn(DIMMER, n)) == ["7"], n
        assert prog.conflicts([("7", _WATCH)], _btn(DIMMER, n, "long_release")) == ["7"], n
    assert prog.conflicts([("7", _WATCH)], _btn("62", 1)) == []  # another sensor
    narrowed = {**_WATCH, "conditions": [*_WATCH["conditions"], _cond(DIMMER, 2002)]}
    assert [n for n in range(1, 5) if prog.conflicts([("7", narrowed)], _btn(DIMMER, n))] == [2]
    g = prog.switch_grid("dimmer", 1, "", DIMMER, None, [_row("7", _WATCH)])
    assert all(c and c[0]["id"] == "7" for row in g.rows for c in row.cells) and not g.helpers


def test_lastupdated_watcher_install_needs_the_ack(r: R) -> None:  # noqa: F811
    """Fixture (e) over HTTP: the plan lists the watcher, install without the tick is 409, with it lands."""
    _isolate(r, DIMMER, {"901": _WATCH})
    c, h = _web(r)
    page, src, digest, ack = _plan(c, h, DIMMER, {"g": "82", "b3_short_release": "on"})
    assert "rule 901" in _text(page) and ack == ["901"]
    url = f"/api/write/program/{DEV_BRIDGE}/install"
    resp = c.post(url, json={"source": src, "digest": digest}, headers=h)
    assert resp.status_code == 409 and resp.json()["reason"] == "foreign_conflict" and resp.json()["detail"] == "901"
    assert r.ours_on_bridge() == []
    ok = c.post(url, json={"source": src, "digest": digest, "ack_conflicts": ack}, headers=h)
    assert ok.status_code == 200, ok.text
    url = f"/api/write/program/{DEV_BRIDGE}/uninstall/{ok.json()['receipt']['receipt_id']}"
    c.post(url, headers=h)
    assert r.ours_on_bridge() == []


def test_tagged_rule_without_receipt_is_a_conflict(r: R) -> None:  # noqa: F811
    """A tag-shaped rule with no receipt is `recovered_claim`, which the ownership model says is NOT
    ours, so the conflict check counts it: the plan lists it and install without the tick is 409."""
    _isolate(r, DIMMER, {"901": _rule("XFD tap ha:ABCDEF", _cond(DIMMER, 1002))})
    base = r.ours_on_bridge()  # the planted tagged rule itself
    assert base == [("rules", "901")]
    pc = _pc(r)
    assert pc.conflicts(_btn(DIMMER, 1), pc.view(DEV_BRIDGE)) == ["901"]
    c, h = _web(r)
    page, src, digest, ack = _plan(c, h, DIMMER, {"g": "82", "b1_short_release": "on"})
    assert "rule 901" in _text(page) and ack == ["901"]
    url = f"/api/write/program/{DEV_BRIDGE}/install"
    resp = c.post(url, json={"source": src, "digest": digest}, headers=h)
    assert resp.status_code == 409 and resp.json()["reason"] == "foreign_conflict" and resp.json()["detail"] == "901"
    assert r.ours_on_bridge() == base
    ok = c.post(url, json={"source": src, "digest": digest, "ack_conflicts": ack}, headers=h)
    assert ok.status_code == 200, ok.text
    url = f"/api/write/program/{DEV_BRIDGE}/uninstall/{ok.json()['receipt']['receipt_id']}"
    c.post(url, headers=h)
    assert r.ours_on_bridge() == base


def test_both_run_counts_events_the_grid_has_no_column_for() -> None:
    """A dial shows tap/hold, but button 1 also emits press (1000) and let-go (1003). A
    foreign rule on 1000 sits in `other`, yet runs on the same physical input as ours on 1002: both run."""
    g = prog.switch_grid("dial", 1, "", "70", "71", [_row("7", _rule("f", _cond("70", 1000))),
                                                      _row("9", _rule("o", _cond("70", 1002)), ours=True)])
    assert [r["id"] for r in g.other] == ["7"]
    assert [row.both_run for row in g.rows] == [True, False, False, False, False]
    lone = prog.switch_grid("dial", 1, "", "70", "71", [_row("7", _rule("f", _cond("70", 2000))),
                                                         _row("9", _rule("o", _cond("70", 1002)), ours=True)])
    assert not any(row.both_run for row in lone.rows)  # negative control: another button


def test_install_caller_sends_the_ack_only_when_ticked() -> None:
    """The programmer JS (the one browser install caller) refuses an unticked conflict and posts ack_conflicts."""
    js = (Path(__file__).parents[2] / "hue_bridge_ui/web/static/app.js").read_text(encoding="utf-8")
    assert 'if (tick && !tick.checked)' in js and "ack_conflicts: ackIds" in js and '"foreign_conflict"' in js
