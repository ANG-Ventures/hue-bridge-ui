"""Switch-conflict e2e: Mid Closet Dimmer (sensor 60).

The plan preview for "button 1 tap -> group 82 on" lists every enabled foreign rule on button 1 (any gesture) with
the "Both will run" tick; install without the tick refuses 409 and writes nothing; install with the tick lands a
receipt; every foreign rule is byte-equal afterwards; uninstall leaves rules + sensors as they were.

    pytest tests/compiler -k switch_conflict                                       # offline (RuleBridge, Middle dump)
    pytest tests/compiler/test_c2_switch_conflict.py --mode acceptance --proxy --bridge EC5EEDFFFEAF55DC

Live it writes only our own tagged rules (group 82 = light 8), through the rig's proxy and receipts; the rig's
exit path sweeps anything a failure leaves.
"""

from __future__ import annotations

import html
import json
import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode


from fastapi.testclient import TestClient

from hue_bridge_ui.backend.hue_v1_rules import HueV1RulesBackend
from hue_bridge_ui.control import DirectControl
from hue_bridge_ui.core.address import Class, Resource
from hue_bridge_ui.core.tag import tag_of
from hue_bridge_ui.web.app import CSRF_HEADER, PRINCIPAL_HEADER, SECRET_HEADER, create_app
from hue_bridge_ui.writer.writer import BridgeWriter
from tests.compiler.conftest import Rig
from tests.compiler.harness import GROUP, RESULTS

DIMMER = "60"  # Middle: Mid Closet Dimmer (RWL022)


@dataclass
class _R:
    """The two attributes `test_programmer._Cache` / `_pc` read, over the session rig."""
    w: BridgeWriter
    be: HueV1RulesBackend


def _client(rr: _R) -> tuple[TestClient, dict[str, str]]:
    """Hue Bridge UI's own app (TestClient) over the rig's writer: every POST below goes to /api/write, never a bridge."""
    from tests.web.test_programmer import SECRET, _pc
    from tests.web.test_switch_pages import _NamedCache

    app = create_app(_NamedCache(rr), secret=SECRET.encode(), principals=frozenset({"ace"}),  # type: ignore[arg-type]
                     allowed_hosts=frozenset({"ui.example"}), control=DirectControl({rr.w.bridge_id: rr.w}, principal="ace"),
                     programs=_pc(rr))  # type: ignore[arg-type]
    c = TestClient(app, base_url="https://ui.example", raise_server_exceptions=False)
    h = {SECRET_HEADER: SECRET, PRINCIPAL_HEADER: "ace"}
    tok = c.get("/api/csrf", headers=h).json()["csrf"]
    return c, {**h, "origin": "https://ui.example", CSRF_HEADER: tok}


def _text(h: str) -> str:
    return html.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", h)))


def _button1_foreign(full: dict[str, Any]) -> list[str]:
    """Independent of `programs.conflicts`: enabled untagged rules reading sensor 60's buttonevent at 1000..1003
    (or with no single value), or watching only its `lastupdated` with `dx` (every press)."""
    out = []
    be, upd = f"/sensors/{DIMMER}/state/buttonevent", f"/sensors/{DIMMER}/state/lastupdated"
    for rid, b in (full.get("rules") or {}).items():
        if b.get("status") != "enabled" or tag_of(Resource(Class.rules, str(rid), b)) is not None:
            continue
        cs = [(c.get("address"), c.get("operator")) for c in b.get("conditions") or []]
        if (upd, "dx") in cs and not any(a == be or (a == upd and o in ("ddx", "stable")) for a, o in cs):
            out.append(str(rid))
            continue
        for c in b.get("conditions") or []:
            if c.get("address") == f"/sensors/{DIMMER}/state/buttonevent":
                v = str(c.get("value", ""))
                if c.get("operator") in ("dx", "ddx") or (v.isdigit() and int(v) // 1000 == 1 and int(v) % 1000 <= 3):
                    out.append(str(rid))
                    break
    return sorted(out, key=int)


_VOLATILE = ("lasttriggered", "timestriggered", "state")  # a real press on the switch moves these, not us


def _stable(b: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in b.items() if k not in _VOLATILE}


def _snap(full: dict[str, Any]) -> str:
    return json.dumps({c: {i: _stable(b) for i, b in (full.get(c) or {}).items()} for c in ("rules", "sensors")},
                      sort_keys=True)


def test_switch_conflict_plan_tick_install_uninstall(crig: Rig) -> None:
    rr = _R(crig.w, crig.backend)
    pre = crig.w.reader.full()
    want = _button1_foreign(pre)
    assert want, f"sensor {DIMMER} has no enabled foreign rule on button 1: the drill cannot show a conflict"
    before = _snap(pre)
    foreign_before = {i: json.dumps(_stable(pre["rules"][i]), sort_keys=True) for i in want}

    c, h = _client(rr)
    page = c.get(f"/program/middle/{DIMMER}/plan?{urlencode({'g': GROUP, 'b1_short_release': 'on'})}", headers=h).text
    t = _text(page)
    n = len(want)
    assert f"conflict: {n} enabled rule{'' if n == 1 else 's'} also run" in t, t[:800]
    shown = re.findall(r'data-conflict="(\d+)"', page)
    assert shown == want, (shown, want)
    tick = re.search(r'<input type="checkbox" name="ack" value="([0-9,]+)">', page)
    assert tick and tick.group(1).split(",") == want
    assert "Both will run. I'll remove the old one in iConnectHue or later in Hue Bridge UI." in t
    dg = re.search(r'data-digest="([0-9a-f]{16})"', page)
    src = re.search(r'name="source" value="([^"]+)"', page)
    assert dg and src
    body = {"source": json.loads(html.unescape(src.group(1))), "digest": dg.group(1)}
    url = f"/api/write/program/{crig.w.bridge_id}/install"

    no = c.post(url, json=body, headers=h)
    assert no.status_code == 409 and no.json()["reason"] == "foreign_conflict", no.text
    assert no.json()["detail"] == ",".join(want)
    assert _snap(crig.w.reader.full()) == before, "a refused install wrote something"

    ok = c.post(url, json={**body, "ack_conflicts": want}, headers=h)
    assert ok.status_code == 200, ok.text
    rec = ok.json()["receipt"]
    assert rec["ops"] and all(o["outcome"] == "ok" for o in rec["ops"]), rec
    mid = crig.w.reader.full()
    for i in want:
        assert json.dumps(_stable(mid["rules"][i]), sort_keys=True) == foreign_before[i], f"foreign rule {i} changed"

    url = f"/api/write/program/{crig.w.bridge_id}/uninstall/{rec['receipt_id']}"
    un = c.post(url, headers=h)
    assert un.status_code == 200, un.text
    after = crig.w.reader.full()
    assert _snap(after) == before, "uninstall left residue or touched a foreign resource"
    RESULTS["c2"] = {"passed": True, "conflicts": want, "receipt": rec["receipt_id"]}  # the coordinator row's grade
    print(f"\nC2 SWITCH CONFLICT ({crig.tier}): sensor {DIMMER} button 1 conflicts {want}; 409 without tick; "
          f"receipt {rec['receipt_id']} ({len(rec['ops'])} ops) with tick; uninstall {un.json()['receipt']['receipt_id']}; "
          f"rules+sensors byte-equal ({len(after['rules'])} rules, {len(after['sensors'])} sensors)")


def test_coordinator_row_admits_exactly_this_file() -> None:
    """The coordinator's `c2_switch_conflict` row: this file alone (with the live flags) starts it; mixed with a
    golden it refuses; the row is clean only on its own completion record."""
    import pytest

    from tests.harness import coordinator as co

    me = "tests/compiler/test_c2_switch_conflict.py"
    row = co.validate_selection([me, "-q", "-s", "--proxy", "--mode=acceptance", f"--bridge={co.BRIDGE}"])
    assert row.name == "c2_switch_conflict" and row.recovery_kind == "compiler" and row.bound_s
    assert row.require == {"tier": "live", "selection": "c2_switch_conflict", "passed": True, "restored": True}
    for bad in ([me, "tests/compiler/test_goldens.py"], [me, me], [me, "-k", "x"]):
        with pytest.raises(co.CoordinatorRefused):
            co.validate_selection(bad)
