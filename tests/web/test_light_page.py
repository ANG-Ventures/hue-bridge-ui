"""Light page: the white bar's knob
and native thumb share one mapping over the light's own caps, identify (blink once), the page order, and
the same-name scene cue on the light page."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from hue_bridge_ui.bridge.client import BridgeError
from hue_bridge_ui.control import DirectControl
from hue_bridge_ui.core.address import Address, Class
from hue_bridge_ui.core.receipts import OpKind, OpOutcome
from hue_bridge_ui.runtime import Runtime
from hue_bridge_ui.web.model import ct_knob, ct_slider
from hue_bridge_ui.writer.errors import WriteFailed, WriteRefused
from hue_bridge_ui.writer.session import BridgeRejected
from hue_bridge_ui.writer.writer import Op, Plan, ack_missing, ack_only, unacknowledged
from tests.writer.conftest import WRig, wrig  # noqa: F401  (fixture)
from tests.writer.test_controls_write_paths import B, LIGHT, live_app  # noqa: F401  (fixture)

APP_JS = Path(__file__).resolve().parents[2] / "hue_bridge_ui" / "web" / "static" / "app.js"
LiveApp = tuple[TestClient, str, Runtime]


@pytest.fixture
def app_client(live_app: LiveApp) -> Iterator[TestClient]:  # noqa: F811
    """A client on Hue Bridge UI's OWN app (the production wiring over the writable fake, `live_app`), with
    the same frontdoor headers + CSRF; every POST below goes to /api/write/* of this app, never a bridge."""
    c0 = live_app[0]
    with TestClient(app=c0.app, base_url="https://ui.example", headers=dict(c0.headers)) as c:
        yield c


def thumb(ct: int, lo: int, hi: int) -> float:
    """Where the browser draws a range thumb: (value - min) / (max - min), in %."""
    return (ct_slider(ct, lo, hi) - lo) / (hi - lo) * 100


# ---------------------------------------------------------------- one mapping, knob == thumb

def test_knob_on_a_153_500_light() -> None:
    assert ct_knob(500, 153, 500) == 0
    assert ct_knob(153, 153, 500) == 100
    assert ct_knob(452, 153, 500) < 20  # light 1 at 2200 K: warm side (was 86 %)


def test_knob_on_a_153_454_light_and_thumb_matches() -> None:
    assert ct_knob(452, 153, 454) < 2
    for lo, hi in ((153, 500), (153, 454), (200, 370)):
        for ct in range(lo, hi + 1, 7):
            assert abs(ct_knob(ct, lo, hi) - thumb(ct, lo, hi)) <= 1, (ct, lo, hi)


def test_slider_round_trips_and_clamps() -> None:
    for ct in (153, 300, 454):
        assert ct_slider(ct_slider(ct, 153, 454), 153, 454) == ct  # the handler's ct = lo + hi - value
    assert ct_slider(600, 153, 454) == 153 and ct_knob(600, 153, 454) == 0
    assert ct_knob(300, 300, 300) == 0  # degenerate caps never divide by zero


def test_app_js_uses_the_same_mapping() -> None:
    js = APP_JS.read_text()
    assert "(s.ct - 153) / 347" not in js
    assert "const ctPos = (ct, lo, hi) => hi > lo ? clamp(Math.round((hi - ct) / (hi - lo) * 100), 0, 100) : 0;" in js
    assert "ctMirror(v, lo, hi)" in js and "ctMirror(v, d.ctmin, d.ctmax)" in js  # light page + scene editor


def test_light_page_renders_knob_and_mirrored_thumb(live_app: LiveApp) -> None:  # noqa: F811
    c, _, _ = live_app
    page = c.get(f"/devices/middle/light/{LIGHT}").text
    ct = int(re.search(r" · (\d+) mired", page).group(1))  # type: ignore[union-attr]
    m = re.search(r'<div class="ctbar" data-ctmin="153" data-ctmax="500"><div class="k (\S+)"></div>'
                  r'<input type="range" min="153" max="500" value="(\d+)" data-act="ct"', page)
    assert m, "white bar with caps + mirrored value"
    assert int(m.group(2)) == 153 + 500 - ct
    assert m.group(1) == f"l-{ct_knob(ct, 153, 500)}"  # the drawn knob uses the same mapping as the thumb


# ---------------------------------------------------------------- identify

def test_identify_writes_alert_select_one_op(app_client: TestClient, wrig: WRig) -> None:  # noqa: F811
    c = app_client
    n = len(wrig.fb.writes)
    url = f"/api/write/identify/{B}/{LIGHT}"
    r = c.post(url, json={})
    assert r.status_code == 200, r.text
    ops = r.json()["receipt"]["ops"]
    assert [(o["addr"], o["kind"], o["outcome"]) for o in ops] == [(f"/lights/{LIGHT}/state", "modify", "ok")]
    sent = wrig.fb.writes[n:]
    assert len(sent) == 1 and sent[0][2] == {"alert": "select"}, sent


def test_identify_without_a_success_entry_is_not_ok(wrig: WRig, monkeypatch: pytest.MonkeyPatch) -> None:
    """`alert` never reads back, so the bridge's success entry is the only proof of a
    blink. An envelope that omits it records the op `unknown`, never `ok`."""
    dc = DirectControl({B: wrig.w}, principal="ace")
    assert [o.outcome for o in dc.identify(B, LIGHT).ops] == [OpOutcome.ok]
    session = wrig.w._session
    real = session.send

    def drop_alert(method: str, path: str, body: Any = None) -> list[dict[str, Any]]:
        out = real(method, path, body)
        return [x for x in out if "alert" not in json.dumps(x)] or [{"success": {f"{path}/on": True}}]
    monkeypatch.setattr(session, "send", drop_alert)
    assert [o.outcome for o in dc.identify(B, LIGHT).ops] == [OpOutcome.unknown]


def test_blink_undo_is_refused_and_leaves_power_alone(wrig: WRig) -> None:
    """The blink's mask is empty, so its inverse is empty; a revert would otherwise
    PUT the pre-image's `on` and could switch the light off/on."""
    dc = DirectControl({B: wrig.w}, principal="ace")
    r = dc.identify(B, LIGHT)
    assert r.ops[0].written == frozenset()
    assert wrig.w.inverse(r).ops == ()
    n = len(wrig.fb.writes)
    with pytest.raises(WriteRefused) as e:
        dc.revert(B, r.receipt_id)
    assert e.value.reason == "nothing_to_revert" and len(wrig.fb.writes) == n


def test_lost_response_blink_settles_unknown(wrig: WRig, monkeypatch: pytest.MonkeyPatch) -> None:
    """A lost response carries no envelope, so the blink cannot be claimed `ok`."""
    session = wrig.w._session
    real = session.send

    def lost(method: str, path: str, body: Any = None) -> list[dict[str, Any]]:
        real(method, path, body)
        raise BridgeError("timeout after send")
    monkeypatch.setattr(session, "send", lost)
    with pytest.raises(WriteFailed) as e:
        DirectControl({B: wrig.w}, principal="ace").identify(B, LIGHT)
    rec = wrig.w.store.get(e.value.receipt_id)
    assert rec is not None and [o.outcome for o in rec.ops] == [OpOutcome.unknown]


def test_crash_recovered_blink_is_unknown(wrig: WRig, monkeypatch: pytest.MonkeyPatch) -> None:
    """A blink whose intent is journaled but whose outcome is not (a crash) is
    recovered `unknown`: the readback cannot show `alert`, and there is no envelope."""
    session = wrig.w._session

    def crash(method: str, path: str, body: Any = None) -> list[dict[str, Any]]:
        raise SystemExit("crash mid-plan")
    monkeypatch.setattr(session, "send", crash)
    with pytest.raises(SystemExit):
        DirectControl({B: wrig.w}, principal="ace").identify(B, LIGHT)
    wrig.w.close()
    wrig.w = wrig.writer()  # reopen: `_reconcile` finishes the plan from the live bridge
    recs = [r for r in (wrig.w.store.get(rid) for rid, _, _ in wrig.w.store.all_rows())
            if r is not None and r.automation_id == f"direct:identify:{LIGHT}"]
    assert recs and [o.outcome for o in recs[-1].ops] == [OpOutcome.unknown]


def test_unacknowledged_reads_the_envelope() -> None:
    a = Address(Class.lights, "8", ("state",))
    assert unacknowledged(a, {"alert": "select"}, [{"success": {"/lights/8/state/alert": "select"}}]) == []
    assert unacknowledged(a, {"alert": "select"}, [{"success": {"/lights/9/state/alert": "select"}}]) == ["alert"]
    assert unacknowledged(a, {"alert": "select"}, [{"error": {"address": "/lights/8/state/alert"}}]) == ["alert"]
    assert unacknowledged(a, {"alert": "select"}, [{"success": {"/lights/8/state/alert": "lselect"}}]) == ["alert"]
    assert unacknowledged(a, {"on": True}, []) == []  # readback-verified fields are not ack-only
    assert unacknowledged(Address(Class.groups, "1", ("action",)), {"alert": "select"}, []) == []


# ---------------------------------------------------------------- ack_only: one predicate, four sites

def _identify_with(wrig: WRig, monkeypatch: pytest.MonkeyPatch, envelope: Any) -> OpOutcome:
    """Blink light LIGHT through the real writer; the bridge applies it but answers with `envelope`."""
    session = wrig.w._session
    real = session.send

    def answer(method: str, path: str, body: Any = None) -> Any:
        real(method, path, body)
        return envelope(path) if callable(envelope) else envelope
    monkeypatch.setattr(session, "send", answer)
    return DirectControl({B: wrig.w}, principal="ace").identify(B, LIGHT).ops[0].outcome


@pytest.mark.parametrize("envelope, want", [
    ([], OpOutcome.unknown),                                                          # envelope []
    (lambda p: [{"success": {f"{p}/on": True}}], OpOutcome.unknown),                  # unrelated entry
    (lambda p: [{"success": {"/lights/999/state/alert": "select"}}], OpOutcome.unknown),  # another light
    (lambda p: [{"success": {f"{p}/alert": "none"}}], OpOutcome.unknown),             # wrong value
    (lambda p: [{"success": {f"{p}/alert/x": "select"}}], OpOutcome.unknown),         # not exactly the key
    (lambda p: [{"success": {f"{p}/alert": "select"}}], OpOutcome.ok),                # the proper entry
], ids=["empty", "unrelated", "other-light", "wrong-value", "sub-path", "proper"])
def test_identify_ok_only_on_its_own_success_entry(wrig: WRig, monkeypatch: pytest.MonkeyPatch,
                                                   envelope: Any, want: OpOutcome) -> None:
    assert _identify_with(wrig, monkeypatch, envelope) is want


def test_ack_only_predicate() -> None:
    a = Address(Class.lights, "8", ("state",))
    assert ack_only(a, frozenset())  # identify: nothing a readback can show
    assert not ack_only(a, frozenset({"state.on"}))
    assert not ack_only(a, None)
    assert not ack_only(Address(Class.groups, "1", ("action",)), frozenset())
    # recovery and lost-response have no envelope: an ack-only op is never proven there
    assert ack_missing(a, {"alert": "select"}, frozenset(), None)
    assert ack_missing(a, {"alert": "select"}, frozenset(), [])
    assert not ack_missing(a, {"alert": "select"}, frozenset(), [{"success": {"/lights/8/state/alert": "select"}}])


def test_recovery_with_the_post_applied_blink_is_unknown(wrig: WRig, monkeypatch: pytest.MonkeyPatch) -> None:
    """The crash lands AFTER the bridge applied the blink, so the live
    readback matches the pre-image exactly and `verify()` alone would say `ok`. Recovery never promotes
    an ack-only op: `unknown`."""
    session = wrig.w._session
    real = session.send

    def crash_after(method: str, path: str, body: Any = None) -> Any:
        real(method, path, body)
        raise SystemExit("crash after send")
    monkeypatch.setattr(session, "send", crash_after)
    with pytest.raises(SystemExit):
        DirectControl({B: wrig.w}, principal="ace").identify(B, LIGHT)
    monkeypatch.undo()
    wrig.w.close()
    wrig.w = wrig.writer()
    recs = [r for r in (wrig.w.store.get(rid) for rid, _, _ in wrig.w.store.all_rows())
            if r is not None and r.automation_id == f"direct:identify:{LIGHT}"]
    assert recs and [o.outcome for o in recs[-1].ops] == [OpOutcome.unknown]
    assert recs[-1].ops[0].written == frozenset()  # and its inverse is empty: undo touches nothing
    assert wrig.w.inverse(recs[-1]).ops == ()


def test_rejected_mixed_write_keeps_the_accepted_mask_when_the_blink_is_unverified(
        wrig: WRig, monkeypatch: pytest.MonkeyPatch) -> None:
    """`{on, alert, bri}` answered with an error envelope that accepts `on`, echoes `alert`
    with another value and rejects `bri`. The op is `unknown` (the blink is unproven), but it wrote at most
    `on`: its mask is {state.on}, never the whole body, so its revert restores only what was accepted.
    (An envelope that simply rejects `alert` settles `ok` for the accepted part, the mixed-envelope rule.)"""
    session = wrig.w._session
    real = session.send

    def mixed(method: str, path: str, body: Any = None) -> Any:
        real(method, path, {"on": True})
        raise BridgeRejected(method, path, [{"success": {f"{path}/on": True}}, {"success": {f"{path}/alert": "none"}},
                                            {"error": {"type": 201, "address": f"{path}/bri"}}])
    monkeypatch.setattr(session, "send", mixed)
    plan = Plan(B, "direct:light:" + LIGHT, (Op(OpKind.modify, Address(Class.lights, LIGHT, ("state",)),
                                                {"on": True, "alert": "select", "bri": 10}, expect_tag=None),))
    with pytest.raises(WriteFailed) as e:
        wrig.w.execute(plan, principal="ace")
    rec = wrig.w.store.get(e.value.receipt_id)
    assert rec is not None
    assert [(o.outcome, o.written) for o in rec.ops] == [(OpOutcome.unknown, frozenset({"state.on"}))]


def test_identify_on_a_non_writable_bridge_is_403(app_client: TestClient, wrig: WRig) -> None:  # noqa: F811
    c = app_client
    n = len(wrig.fb.writes)
    url = f"/api/write/identify/EC5EEDFFFE1475F8/{LIGHT}"
    r = c.post(url, json={})
    assert r.status_code == 403
    assert r.json()["code"] == "OWNERSHIP" and r.json()["reason"] == "bridge_not_writable"
    assert len(wrig.fb.writes) == n


def test_identify_button_on_light_and_plug(live_app: LiveApp, wrig: WRig) -> None:  # noqa: F811
    c, _, _ = live_app
    page = c.get(f"/devices/middle/light/{LIGHT}").text
    assert f'data-act="identify" data-k="light" data-b="{B}" data-id="{LIGHT}"' in page and ">Blink once<" in page
    plug = next((i for i, lt in wrig.fb.dump["lights"].items() if lt.get("type") == "On/Off plug-in unit"), None)
    if plug is None:
        pytest.skip("fixture bridge has no plug")
    assert 'data-act="identify"' in c.get(f"/devices/middle/plug/{plug}").text


# ---------------------------------------------------------------- page contract + scene chips

def test_page_order_settings_before_device_panel(live_app: LiveApp) -> None:  # noqa: F811
    c, _, _ = live_app
    page = c.get(f"/devices/middle/light/{LIGHT}").text
    order = [page.index(s) for s in ('class="back"', 'class="hero"', 'data-act="ct"', 'data-act="identify"',
                                     "<h3>Rooms", "<h3>In scenes", 'class="panel settings"', "<h3>Device")]
    assert order == sorted(order)
    settings = page.split('class="panel settings"', 1)[1].split("</div>\n", 2)
    assert ">Rename light<" in settings[0] + settings[1] and ">Set power-on behaviour<" in page  # live controls
    assert "Change them in the Hue app for now." not in page and "change power-on behaviour yet" not in page  # no "not yet"
    assert "not built yet" not in page


def test_scene_chips_owner_cue_and_twin_disambiguation(app_client: TestClient, live_app: LiveApp) -> None:
    """Two identical "Twin" scenes (both from the light's current state) show as ONE card that says
    so; owner cues stay on every card; no id fragment."""
    c = app_client
    url = f"/api/write/scene/{B}"
    made = [c.post(url, json={"name": "Twin", "lights": [LIGHT]}).json()["receipt"] for _ in range(2)]
    ids = [r["ops"][0]["addr"].split("/")[2] for r in made]
    rt = live_app[2]
    while rt.pollers[B].scene_pass():
        pass
    page = c.get(f"/devices/middle/light/{LIGHT}").text
    cards = re.findall(r'<div class="t">([^<]*)</div>(?:<div class="cue">[^<]*</div>)?\s*<div class="n">([^<]*)</div>',
                       page)
    twins = [n for t, n in cards if t == "Twin"]
    assert len(twins) == 1 and "2 identical copies" in twins[0] and "made here" in twins[0]
    assert not any(i[:4] in twins[0] for i in ids)
    others = [n for t, n in cards if t != "Twin"]
    assert others and all("another app's" in n for n in others)
    assert all(len(n.split(" · ")) >= 2 for t, n in cards if t != "Twin")
    for r in reversed(made):
        url = f"/api/write/revert/{B}/{r['receipt_id']}"
        assert c.post(url).status_code == 200
