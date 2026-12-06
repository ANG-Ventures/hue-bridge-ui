"""The effects UI against a FAKE effects engine.

The engine (`control/EffectsControl`) is reached only through `hue_bridge_ui.web.effects.EffectsEngine`; these
tests stand a recording fake behind that seam over the 10-19 fixtures, so they prove the page and the routes, not
the engine. Covered: every Running state string rendered; the residency badge on card / row / receipt row;
non-streamable lights disabled; no override on busy or preempted rows; holder label escaped; the Undo contract
(uninstall stops and restores first) in the client; the tab contract; refusal words; cross-origin and CSRF; principals; direct controls of a
driven light refuse ("stop the effect first").
"""

from __future__ import annotations

import sqlite3

import json
import re
import secrets
import time
from collections.abc import Generator, Iterator
from html import unescape as html_unescape
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from hue_bridge_ui.backend import BridgeView, CompileError, Reason
from hue_bridge_ui.backend.hue_v1_rules.sequence import SEQUENCE_NAME_MAX, compile_sequence
from hue_bridge_ui.config import load
from hue_bridge_ui.core.address import Address, Class, Resource
from hue_bridge_ui.core.receipts import OpKind, OpOutcome, Receipt, ReceiptOp
from hue_bridge_ui.model.effects import Candle, Effect, Sequence, effect_from_json
from hue_bridge_ui.runtime import Runtime
from hue_bridge_ui.web import effects as fx
from hue_bridge_ui.web.app import create_app
from hue_bridge_ui.writer.errors import Code, WriteFailed, WriteRefused, WriteUnverified
from tests.stream.test_engine import ERig, _light8_never_restores, erig  # noqa: F401  (fixture)
from tests.web.test_web import _offline_root
from tests.writer.conftest import wrig  # noqa: F401  (fixture)
from tests._fixtures import HOUSE_ENV

MIDDLE = "EC5EEDFFFEAF55DC"
FRONT = "EC5EEDFFFEB09B94"  # not writable in these tests (named FRONT for "another bridge"; slug `backyard`)
HOLDER = '<img src=x onerror=alert(1)> "Sync Box"'


class FakeControl:
    """Only what `create_app` reads from a `DirectControl` to register the write guard and routes."""

    def writable(self) -> frozenset[str]:
        return frozenset({MIDDLE})


class FakeEngine:
    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []
        self.op_list: list[dict[str, Any]] = []
        self.seqs: list[dict[str, Any]] = []
        self.refuse: WriteRefused | CompileError | None = None
        self.n = 0

    def bridges(self) -> frozenset[str]:
        return frozenset({MIDDLE})

    def ops(self) -> list[dict[str, Any]]:
        return [o for o in self.op_list if not o.get("dismissed")]

    def _op(self, op_id: str) -> dict[str, Any]:
        op = next((o for o in self.op_list if o["op_id"] == op_id), None)
        if op is None:
            raise WriteRefused(Code.MISSING, "unknown_op", op_id)
        return op

    def start(self, bridge_id: str, lights: tuple[str, ...], spec: Effect, principal: str) -> dict[str, Any]:
        self.calls.append(("start", (bridge_id, lights, spec, principal)))
        if self.refuse:
            raise self.refuse
        self.n += 1
        from hue_bridge_ui.model.effects import effect_to_json
        op = {"op_id": f"op-{self.n}", "residency": "host", "bridge_id": bridge_id, "lights": list(lights),
              "spec": effect_to_json(spec), "state": "running", "reconnects": 0, "restore": {}, "close_reason": None,
              "started_at": time.time(), "principal": principal}
        self.op_list.append(op)
        return op

    def stop(self, op_id: str, principal: str) -> dict[str, Any]:
        self.calls.append(("stop", (op_id, principal)))
        op = self._op(op_id)
        op.update(state="closed", close_reason="stopped", restore={lid: "ok" for lid in op["lights"]})
        return op

    def restore(self, op_id: str, principal: str) -> dict[str, Any]:
        self.calls.append(("restore", (op_id, principal)))
        op = self._op(op_id)
        if "failed" not in op["restore"].values():
            raise WriteRefused(Code.SHAPE, "not_restorable", op_id)
        op["restore"] = {lid: "ok" for lid in op["lights"]}
        return op

    def dismiss(self, op_id: str, principal: str) -> None:
        self.calls.append(("dismiss", (op_id, principal)))
        self._op(op_id)["dismissed"] = True

    def sequences(self, bridge_id: str) -> list[dict[str, Any]]:
        return [s for s in self.seqs if s["bridge_id"] == bridge_id]

    def _receipt(self, bridge_id: str, rid: str, kind: OpKind) -> Receipt:
        op = ReceiptOp(Address(Class.sensors, "99"), kind, None, {"name": "seq"}, OpOutcome.ok)
        return Receipt(rid, bridge_id, "seq", "2026-11-03T00:00:00", "ace", (op,))

    def install_sequence(self, bridge_id: str, name: str, spec: Sequence, principal: str) -> Receipt:
        self.calls.append(("install", (bridge_id, name, spec, principal)))
        if self.refuse:
            raise self.refuse
        rid = f"rc-seq{len(self.seqs) + 1:04d}"
        from hue_bridge_ui.model.effects import effect_to_json
        self.seqs.append({"bridge_id": bridge_id, "receipt_id": rid, "name": name, "spec": effect_to_json(spec),
                          "running": False})
        return self._receipt(bridge_id, rid, OpKind.create)

    def start_sequence(self, bridge_id: str, receipt_id: str, principal: str) -> dict[str, Any]:
        self.calls.append(("seqstart", (bridge_id, receipt_id, principal)))
        self.n += 1
        op = {"op_id": f"op-{self.n}", "residency": "bridge", "bridge_id": bridge_id, "lights": ["23"],
              "spec": next((s["spec"] for s in self.seqs if s["receipt_id"] == receipt_id), {"kind": "sequence"}),
              "state": "running", "restore": {}, "close_reason": None}
        self.op_list.append(op)
        for s in self.seqs:
            if s["receipt_id"] == receipt_id:
                s.update(running=True, op_id=op["op_id"])
        return op

    def uninstall_sequence(self, bridge_id: str, receipt_id: str, principal: str) -> Receipt:
        for sq in self.seqs:  # uninstalling a running sequence is stop + restore first
            if sq["receipt_id"] == receipt_id and sq.get("op_id"):
                self.stop(sq["op_id"], principal)
        self.calls.append(("uninstall", (bridge_id, receipt_id, principal)))
        self.seqs = [s for s in self.seqs if s["receipt_id"] != receipt_id]
        return self._receipt(bridge_id, "rc-uninst01", OpKind.delete)


class App:
    def __init__(self, client: TestClient, engine: FakeEngine | None, rt: Runtime) -> None:
        self.c, self.engine, self.rt = client, engine, rt

    def get(self, path: str) -> str:
        r = self.c.get(path)
        assert r.status_code == 200, (path, r.text[:300])
        return str(r.text)


def _make(tmp_path: Path, engine: FakeEngine | None, obligations: Any = None) -> Generator[App, None, None]:
    secret = secrets.token_urlsafe(32)
    (tmp_path / "secret").write_text(secret + "\n")
    env = {"HUE_BRIDGE_UI_SECRET_FILE": str(tmp_path / "secret"), "HUE_BRIDGE_UI_SOCKET": str(tmp_path / "s.sock"),
           "HUE_BRIDGE_UI_DB": str(tmp_path / "state.db")}
    settings = load({**HOUSE_ENV, **env}, offline=_offline_root(tmp_path, poison=False))
    with Runtime(settings) as rt:
        rt.start_offline(settings.offline)  # type: ignore[arg-type]
        app = create_app(rt, secret=secret.encode(), principals=frozenset({"ace"}), allowed_hosts=frozenset({"ui.example"}),
                         control=FakeControl(), effects=engine, obligations=obligations)  # type: ignore[arg-type]
        c = TestClient(app, base_url="https://ui.example",
                       headers={"x-hue-bridge-ui-secret": secret, "x-hue-bridge-ui-principal": "ace", "origin": "https://ui.example"})
        c.headers["x-hue-bridge-ui-csrf"] = c.get("/api/csrf").json()["csrf"]
        try:
            yield App(c, engine, rt)
        finally:
            c.close()


@pytest.fixture
def app(tmp_path: Path) -> Iterator[App]:
    yield from _make(tmp_path, FakeEngine())


@pytest.fixture
def ro_app(tmp_path: Path) -> Iterator[App]:
    yield from _make(tmp_path, None)


CANDLE = {"kind": "candle", "colour": [0.5, 0.41], "band": [40, 200], "flicker_s": 0.3}


def _post(a: App, path: str, **kw: Any) -> Any:
    """Every POST here goes to Hue Bridge UI's own app (TestClient), never to a bridge (tests/test_exemptions.py)."""
    c = a.c
    url = f"/api/write/effects/{path}"
    return c.post(url, **kw)


def _run(a: App, lights: list[str], spec: dict[str, Any] = CANDLE, bridge: str = MIDDLE) -> Any:
    return _post(a, "run", json={"bridge_id": bridge, "lights": lights, "spec": spec})


# ---------------------------------------------------------------- tab contract

@pytest.mark.parametrize("tab", fx.TABS)
def test_tabs_render_and_mark_the_one_on(app: App, tab: str) -> None:
    html = app.get(f"/effects?tab={tab}&room=middle/82")
    on = re.findall(r'<a href="/effects\?tab=(\w+)[^"]*" class="on">', html)
    assert on == [tab]


@pytest.mark.parametrize("old", ["native", "anim", "bogus"])
def test_old_tabs_fall_back_to_run(app: App, old: str) -> None:
    html = app.get(f"/effects?tab={old}")
    assert re.findall(r'<a href="/effects\?tab=(\w+)[^"]*" class="on">', html) == ["run"]


def test_tab_links_keep_the_selection(app: App) -> None:
    html = app.get("/effects?tab=run&room=middle/82")
    assert 'href="/effects?tab=bridge&amp;room=middle/82"' in html
    html = app.get("/effects?tab=run&light=middle/8")
    assert 'href="/effects?tab=running&amp;light=middle/8"' in html


# ---------------------------------------------------------------- picker

def test_non_streamable_lights_disabled_with_words(app: App) -> None:
    # House Sensors zone is not a Room; Sam's Closet (82) holds light 8 only. Use a room with plugs: find one
    house_html = app.get("/effects?tab=run&room=middle/82")
    assert re.search(r'<input type="checkbox" name="light" value="8" checked>', house_html)
    # a room on Middle with a plug (light 1 "Nova Light" is a plug): find its room via the fixture
    rt = app.rt
    from hue_bridge_ui.web.model import build_house
    h = build_house(rt)
    g = next(g for g in h.bridge("middle").groups if g.type == "Room"  # type: ignore[union-attr]
             and any(lt.plug for lt in g.lights) and any(lt.streamable for lt in g.lights))
    html = app.get(f"/effects?tab=run&room=middle/{g.id}")
    for lt in g.lights:
        tag = re.search(rf'<input type="checkbox" name="light" value="{lt.id}"[^>]*>', html)
        assert tag, lt.id
        assert ("disabled" in tag.group(0)) is (not lt.streamable), (lt.id, tag.group(0))
    assert "on/off plug, can&#39;t stream" in html


def test_room_list_only_rooms_that_can_stream(app: App) -> None:
    from hue_bridge_ui.web.model import build_house
    h = build_house(app.rt)
    html = app.get("/effects?tab=run")
    for g in h.groups:
        if g.type != "Room":
            continue
        listed = f'room={g.bridge.slug}/{g.id}"' in html
        assert listed is any(lt.streamable for lt in g.lights), g.name


def test_bridge_tab_lists_every_room(app: App) -> None:
    # a sequence is bridge-resident: it needs no streaming light
    from hue_bridge_ui.web.model import build_house
    h = build_house(app.rt)
    html = app.get("/effects?tab=bridge")
    plug_only = [g for g in h.groups if g.type == "Room" and not any(lt.streamable for lt in g.lights)]
    assert plug_only
    for g in plug_only:
        assert f'href="/effects?tab=bridge&room={g.bridge.slug}/{g.id}"' in html, g.name


def test_engine_bridge_off_writable_is_read_only(tmp_path: Path) -> None:
    # the engine lists a bridge the write guard does not allow: no pill, page read-only
    class Off(FakeEngine):
        def bridges(self) -> frozenset[str]:
            return frozenset({MIDDLE, FRONT})

    gen = _make(tmp_path, Off())
    a = next(gen)
    try:
        html = a.get("/effects?tab=run&room=backyard/82")  # EC5EEDFFFEB09B94 is the Backyard bridge
        assert 'id="fxrun" data-b="EC5EEDFFFEB09B94" data-ro="1"' in html
        html = a.get("/effects?tab=run&room=middle/82")
        assert 'id="fxrun" data-b="EC5EEDFFFEAF55DC">' in html
    finally:
        gen.close()


def test_write_routes_refuse_an_engine_bridge_off_writable(tmp_path: Path) -> None:
    # the routes use the page's set (engine AND writable), not engine.bridges() alone
    class Off(FakeEngine):
        def bridges(self) -> frozenset[str]:
            return frozenset({MIDDLE, FRONT})

    eng = Off()
    eng.seqs.append({"bridge_id": FRONT, "receipt_id": "rc-front01", "name": "s", "spec": {}, "running": False})
    eng.op_list.append({"op_id": "op-front", "residency": "host", "bridge_id": FRONT, "lights": ["8"],
                        "spec": {"kind": "candle"}, "state": "running", "restore": {"8": "failed"}})
    gen = _make(tmp_path, eng)
    a = next(gen)
    try:
        from hue_bridge_ui.web.model import build_house
        lt = next(x for x in build_house(a.rt).bridge("backyard").lights if x.streamable)  # type: ignore[union-attr]
        seq = {"kind": "sequence", "steps": [{"xy": [0.5, 0.4], "bri": 254}, {"xy": [0.2, 0.3], "bri": 254}],
               "dwell_s": 3, "fade_s": 1, "order": "sequence", "loop": True, "target_group": "82"}
        posts = [("run", {"json": {"bridge_id": FRONT, "lights": [lt.id], "spec": CANDLE}}),
                 ("sequence/install", {"json": {"bridge_id": FRONT, "lights": [lt.id], "spec": seq}}),
                 (f"sequence/{FRONT}/rc-front01/start", {}), (f"sequence/{FRONT}/rc-front01/uninstall", {}),
                 ("op-front/stop", {}), ("op-front/restore", {}), ("op-front/dismiss", {})]
        for path, kw in posts:
            r = _post(a, path, **kw)
            assert r.status_code == 403, (path, r.status_code, r.text[:200])
            assert r.json()["reason"] == "bridge_not_writable", (path, r.json())
            assert "read-only" in r.json()["words"], path
        assert eng.calls == []  # nothing reached the engine
        # an op the listing does not show (dismissed, or unknown) fails closed
        eng.op_list[0]["dismissed"] = True
        for path in ("op-front/stop", "op-front/restore", "op-front/dismiss", "op-nope/stop"):
            r = _post(a, path)
            assert r.status_code == 404 and r.json()["reason"] == "unknown_op", (path, r.text[:200])
        assert eng.calls == []
        r = _run(a, ["8"])  # Middle is in both sets: still allowed
        assert r.status_code == 200, r.text[:200]
    finally:
        gen.close()


def test_light_deep_link_and_light_page_entry(app: App) -> None:
    html = app.get("/effects?tab=run&light=middle/8")
    assert 'value="8" checked' in html and "Sam&#39;s Closet Light" in html
    assert 'href="/effects?tab=run&amp;light=middle/8"' in app.get("/devices/middle/light/8")
    assert "/effects?tab=run&amp;light=middle/1" not in app.get("/devices/middle/plug/1")  # a plug offers no effect


def test_cards_carry_host_badge_and_bridge_form_carries_bridge_badge(app: App) -> None:
    run = app.get("/effects?tab=run&room=middle/82")
    assert run.count('class="fxbadge fx-host"') >= 3  # two cards + the Start hint
    assert "Runs on Hue Bridge UI" in run
    br = app.get("/effects?tab=bridge&room=middle/90")
    assert 'class="fxbadge fx-bridge"' in br and "Stored on bridge" in br



# ---------------------------------------------------------------- Run tab action bar
# Start was the last control of a long form, below the fold at 390x844 / 1280x800 / 1280x900, so picking an effect
# read as "nothing happened". The bar is the page section's last child (sticky over the whole section, not just the
# form), names the effect, and turns into the running state with Stop & restore in place after Start.

def _bar(html: str) -> str:
    return html[html.index('<div class="fxbar" id="fxbar"'):html.index("</section>")]


def test_run_tab_has_one_sticky_action_bar_outside_the_form(app: App) -> None:
    html = app.get("/effects?tab=run&room=middle/82")
    assert html.count('id="fxbar"') == 1
    form = html[html.index('<form class="fxform" id="fxrun"'):html.index("</form>")]
    assert 'type="submit"' not in form and 'id="fxbar"' not in form  # the only Start is in the bar
    bar = _bar(html)
    assert '<button type="submit" form="fxrun" class="pbtn pri" data-f="go">Start Candle</button>' in bar
    assert 'data-f="stop" hidden>Stop &amp; restore</button>' in bar
    assert 'data-room="Sam&#39;s Closet"' in bar and "Sam&#39;s Closet · 1 light<" in bar
    assert 'class="wnote" role="status"' in bar  # notes and refusals show in the bar, where the eye is
    assert bar.rstrip().endswith("</div>")  # nothing after the bar inside the section: it can stick to its bottom
    assert html.count('class="pbtn pri"') == 2  # Start and its running-state twin Stop & restore, one shown at a time


def test_action_bar_only_where_there_is_a_run_form(app: App) -> None:
    assert 'id="fxbar"' not in app.get("/effects?tab=run")
    assert 'id="fxbar"' not in app.get("/effects?tab=bridge&room=middle/82")
    assert 'id="fxbar"' not in app.get("/effects?tab=running")
    assert 'data-room="Sam&#39;s Closet Light"' in app.get("/effects?tab=run&light=middle/8")


def test_action_bar_css_sticks_above_the_nav() -> None:
    css = (Path(__file__).parents[2] / "hue_bridge_ui/web/static/style.css").read_text()
    rule = re.search(r"\.fxbar\{([^}]*)\}", css)
    assert rule and "position:sticky" in rule.group(1)
    assert "bottom:calc(var(--nav-h) + env(safe-area-inset-bottom)" in rule.group(1)
    assert "background:var(--slate)" in rule.group(1)  # opaque surface (DESIGN.md Elevation)
    assert re.search(r"body:has\(#fxbar\) \.toast\{bottom:", css)  # the toast rises above the bar
    assert ".fxpage .fxparams{scroll-margin-bottom:" in css


def test_js_run_form_starts_in_place_and_names_the_effect() -> None:
    start = JS[JS.index("async function fxStart"):JS.index("async function fxStop")]
    stop = JS[JS.index("async function fxStop"):JS.index("function effects()")]
    # from the bar: no navigation; a Running row's Run again / Stop update that row from the answer
    assert "location" not in start and "location" not in stop
    assert "if (live) live.running(" in start and "else if (isOpRow(scope)) { fxRowUpdate(scope, j);" in start
    assert "if (live) live.stopped();" in stop and "if (isOpRow(scope)) { fxRowUpdate(scope, j);" in stop
    assert "live ? () => live.start(b, lights, spec)" in stop  # Run again stays in place, through the bar's guard
    run = JS[JS.index('const run = document.getElementById("fxrun");'):JS.index('const seq = document.getElementById("fxseq");')]
    assert 'go.textContent = `Start ${KIND[k]}`;' in run
    assert 'if (ev.target.name === "kind") run.querySelector(".fxparams").scrollIntoView(' in run
    assert "await live.start(run.dataset.b, lights, spec);" in run
    assert "await fxStop(op.op_id, b, lights, spec, nb, live)" in run
    assert "if (busy || liveOp) return;" in run  # no second Start while one runs from this bar

    # refusal words unchanged, now shown in the bar's note
    for words in ("Pick at least one light that can stream. Nothing was sent.", "Pick a colour. Nothing was sent.",
                  "Pick 2 to 8 colours. Nothing was sent."):
        assert f'note(nb, "{words}", "ro")' in run
    assert "note(nb, fxWhy(e), \"bad\")" in run and "note(nb, RO_TEXT, \"ro\")" in run

def test_bar_renders_the_running_op_from_the_server(app: App) -> None:
    """A reload while an effect runs on these lights shows it running with Stop &
    restore, not "Start"; the bar carries the op so Stop reaches the right one."""
    assert _run(app, ["8"]).status_code == 200
    bar = _bar(app.get("/effects?tab=run&room=middle/82"))
    assert 'data-state="running"' in bar and 'data-op="op-1"' in bar and 'data-lights="8"' in bar
    assert 'data-row="running"' in bar and '"kind": "candle"' in html_unescape(bar)
    assert '<span class="t" data-f="what">Candle · running</span>' in bar
    assert 'data-f="go" hidden>Start Candle</button>' in bar
    assert '<button type="button" class="pbtn pri" data-f="stop">Stop &amp; restore</button>' in bar
    assert _post(app, "op-1/stop").status_code == 200  # stopped (or ended by itself): the bar is Start again
    bar = _bar(app.get("/effects?tab=run&room=middle/82"))
    assert 'data-state="idle"' in bar and "data-op=" not in bar and 'data-f="stop" hidden>' in bar


def test_bar_ignores_an_op_on_other_lights(app: App) -> None:
    from hue_bridge_ui.web.model import build_house
    h = build_house(app.rt)
    other = next(g for g in h.bridge("middle").groups if g.type == "Room"  # type: ignore[union-attr]
                 and "8" not in [x.id for x in g.lights] and any(x.streamable for x in g.lights))
    lid = next(x.id for x in other.lights if x.streamable)
    assert _run(app, [lid]).status_code == 200
    assert 'data-state="idle"' in _bar(app.get("/effects?tab=run&room=middle/82"))
    assert 'data-state="running"' in _bar(app.get(f"/effects?tab=run&room=middle/{other.id}"))


# ---------------------------------------------------------------- Running rows

STATES: list[tuple[dict[str, Any], str, set[str]]] = [
    ({"state": "activating"}, "starting", {"stop"}),
    ({"state": "running"}, "running", {"stop"}),
    ({"state": "reconnecting", "reconnects": 2}, "reconnecting 2/3", {"stop"}),
    ({"state": "stopping"}, "stopping, restoring your lights", set()),
    ({"state": "preempted", "holder": "Sync Box"}, "taken over by Sync Box", {"dismiss"}),
    ({"state": "closed", "close_reason": "preempted", "holder": "Sync Box"}, "taken over by Sync Box", {"dismiss"}),
    ({"state": "closed", "close_reason": "stopped", "restore": {"8": "failed", "23": "ok"}},
     "restore failed on Sam's Closet Light", {"restore", "dismiss"}),
    ({"state": "closed", "close_reason": "failed", "restore": {"8": "failed", "23": "ok"}, "unknown_owner": ["8"]},
     "Stream dropped. Couldn't confirm this light is still yours to restore.", {"restore", "dismiss"}),  # a dropped stream, light matching nothing
    ({"state": "closed", "close_reason": "interrupted", "restore": {"8": "skipped_stale"}},
     "not restored: lights changed since", {"dismiss"}),
    ({"state": "closed", "close_reason": "interrupted", "restore": {"8": "ok"}}, "stopped by restart, run again",
     {"run_again", "dismiss"}),
    ({"state": "closed", "close_reason": "failed", "restore": {"8": "ok"}}, "failed, lights restored",
     {"run_again", "dismiss"}),
]


@pytest.mark.parametrize(("over", "words", "acts"), STATES)
def test_row_view_states(over: dict[str, Any], words: str, acts: set[str]) -> None:
    op = {"op_id": "o1", "residency": "host", "bridge_id": MIDDLE, "lights": ["8", "23"], "spec": CANDLE, **over}
    rv = fx.row_view(op, {"8": "Sam's Closet Light"})
    assert rv.state == words and set(rv.actions) == acts
    assert "stop" not in rv.actions or rv.tone != "bad"


def test_every_running_state_rendered_with_badge(app: App) -> None:
    assert app.engine is not None
    for i, (over, _, _) in enumerate(STATES):
        app.engine.op_list.append({"op_id": f"o{i}", "residency": "bridge" if i % 2 else "host", "bridge_id": MIDDLE,
                                   "lights": ["8"], "spec": CANDLE, "started_at": 0, **over})
    html = app.get("/effects?tab=running")
    for over, words, _ in STATES:
        assert words.replace("'", "&#39;") in html, words
    assert html.count('class="ritem fxrow"') == len(STATES)
    assert html.count("fxbadge fx-host") == (len(STATES) + 1) // 2
    assert html.count("fxbadge fx-bridge") == len(STATES) // 2


def test_preempted_and_busy_offer_no_override(app: App) -> None:
    assert app.engine is not None
    app.engine.op_list.append({"op_id": "p1", "residency": "host", "bridge_id": MIDDLE, "lights": ["8"],
                               "spec": CANDLE, "state": "preempted", "holder": HOLDER})
    html = app.get("/effects?tab=running")
    row = html[html.index('data-op="p1"'):]
    row = row[:row.index("</div>\n      </div>") if "</div>\n      </div>" in row else len(row)]
    assert 'data-fx="dismiss"' in row
    for forbidden in ('data-fx="stop"', 'data-fx="restore"', 'data-fx="again"', "anyway", "override"):
        assert forbidden not in row, forbidden


def test_row_spec_round_trips_through_the_attribute(app: App) -> None:
    # "Run again" re-posts the row's spec: it must survive the HTML attribute (tojson has no `"` escaping)
    assert _run(app, ["8"]).status_code == 200
    html = app.get("/effects?tab=running")
    m = re.search(r"data-spec='([^']*)'", html)
    assert m and json.loads(m.group(1).replace("&#39;", "'"))["kind"] == "candle"


def test_holder_label_escaped(app: App) -> None:
    assert app.engine is not None
    app.engine.op_list.append({"op_id": "p1", "residency": "host", "bridge_id": MIDDLE, "lights": ["8"],
                               "spec": CANDLE, "state": "preempted", "holder": HOLDER})
    html = app.get("/effects?tab=running")
    assert "<img src=x" not in html
    assert "taken over by &lt;img src=x onerror=alert(1)&gt; &#34;Sync Box&#34;" in html


def test_slot_busy_refusal_in_words_and_escaped(app: App) -> None:
    assert app.engine is not None
    app.engine.refuse = WriteRefused(Code.OWNERSHIP, "slot_busy", "Living Room TV (HueSyncBox#1)")
    r = _run(app, ["8"])
    assert r.status_code == 403
    j = r.json()
    assert j["reason"] == "slot_busy" and "override" not in json.dumps(j)
    assert j["words"] == "Entertainment slot in use by Living Room TV (HueSyncBox#1). Nothing was sent."


# ---------------------------------------------------------------- header count (server-rendered, no polling)

def test_header_running_count(app: App) -> None:
    assert app.engine is not None
    assert re.search(r'data-f="fxn">0<', app.get("/"))
    assert _run(app, ["8"]).status_code == 200
    home = app.get("/")
    assert re.search(r'class="cap-pill fx-pill live"', home) and re.search(r'data-f="fxn">1<', home)
    op = app.engine.op_list[0]["op_id"]
    assert _post(app, f"{op}/stop").status_code == 200
    assert re.search(r'data-f="fxn">0<', app.get("/"))


def _pill(html: str) -> tuple[str, str, bool]:
    m = re.search(r'<a class="cap-pill fx-pill[^"]*" href="[^"]*" aria-label="([^"]*)"( hidden)?>(.*?)</a>', html)
    assert m, "no fx-pill"
    return m.group(1), re.sub(r"<[^>]+>", " ", m.group(3)).split().__str__(), bool(m.group(2))


def test_header_pill_words(app: App) -> None:
    # owner requests: singular at 1 (2026-11-21); at 0 the pill stays (2026-12-02)
    # in the page (so a Start can show it in place) but is hidden
    from hue_bridge_ui.web.model import build_house
    lights = [x.id for x in build_house(app.rt).bridge("middle").lights if x.streamable][:2]  # type: ignore[union-attr]
    assert len(lights) == 2
    assert _pill(app.get("/")) == ("0 effects running", "['0', 'effects', 'running']", True)
    assert _run(app, [lights[0]]).status_code == 200
    assert _pill(app.get("/")) == ("1 effect running", "['1', 'effect', 'running']", False)
    assert _run(app, [lights[1]]).status_code == 200
    assert _pill(app.get("/")) == ("2 effects running", "['2', 'effects', 'running']", False)


def test_no_engine_no_pill_no_routes(ro_app: App) -> None:
    html = ro_app.get("/effects?tab=run&room=middle/82")
    assert "fx-pill" not in html and "Effects are read-only here" in html
    assert _post(ro_app, "run", json={}).status_code == 404


# ---------------------------------------------------------------- start / stop / restore routes

def test_start_stop_records_the_caddy_principal(app: App) -> None:
    assert app.engine is not None
    r = _run(app, ["8"])
    assert r.status_code == 200 and r.json()["row"] == "running"
    kind, (bid, lights, spec, principal) = app.engine.calls[-1]
    assert (kind, bid, lights, principal) == ("start", MIDDLE, ("8",), "ace") and isinstance(spec, Candle)
    op = r.json()["op"]["op_id"]
    r = _post(app, f"{op}/stop")
    assert r.status_code == 200 and r.json()["row"] == "stopped, lights restored"
    assert app.engine.calls[-1] == ("stop", (op, "ace"))


def test_start_refuses_a_plug_even_hand_posted(app: App) -> None:
    assert app.engine is not None
    r = _run(app, ["8", "1"])
    assert r.status_code == 400 and r.json()["reason"] == "not_streamable"
    assert "Nova Light" in r.json()["words"]
    assert not app.engine.calls


def test_start_refuses_eleven_lights_and_bridge_effects(app: App) -> None:
    assert app.engine is not None
    r = _run(app, [str(i) for i in range(1, 12)])
    assert r.status_code == 400 and r.json()["reason"] == "too_many_lights"
    r = _run(app, ["8"], bridge=FRONT)  # FRONT is off writable_bridges: the guard's own words
    assert r.status_code == 403 and r.json()["reason"] == "bridge_not_writable"
    r = _run(app, ["8"], spec={"kind": "sequence"})
    assert r.status_code == 400 and r.json()["reason"] == "effect_spec"
    assert not app.engine.calls


def test_restore_only_for_failed(app: App) -> None:
    assert app.engine is not None
    app.engine.op_list.append({"op_id": "f1", "residency": "host", "bridge_id": MIDDLE, "lights": ["8"],
                               "spec": CANDLE, "state": "closed", "close_reason": "stopped", "restore": {"8": "ok"}})
    r = _post(app, "f1/restore")
    assert r.status_code == 400 and r.json()["words"] == "Nothing to restore on this effect."
    app.engine.op_list[0]["restore"] = {"8": "failed"}
    assert _post(app, "f1/restore").status_code == 200


@pytest.mark.parametrize("reason", ["slot_busy", "effect_already_running", "light_in_running_effect",
                                    "light_not_streamable", "too_many_ours_configs", "no_running_effect", "capacity",
                                    "budget", "host_op_active", "not_streamable"])
def test_every_engine_refusal_has_words(reason: str) -> None:
    w = fx.refusal_words(reason, "X")
    assert not w.startswith("Refused (") and reason not in w


def test_unknown_op_404_in_words(app: App) -> None:
    r = _post(app, "nope/stop")
    assert r.status_code == 404 and r.json()["words"] == "That effect is no longer listed. Reload the page."


# ---------------------------------------------------------------- sequences (bridge-resident)

SEQ = {"kind": "sequence", "steps": [{"xy": [0.6, 0.38], "bri": 254}, {"xy": [0.2, 0.3], "bri": 254},
                                     {"xy": [0.45, 0.45], "bri": 254}],
       "dwell_s": 3, "fade_s": 1, "order": "sequence", "loop": True, "target_group": "90"}


def test_install_start_uninstall_sequence(app: App) -> None:
    assert app.engine is not None
    r = _post(app, "sequence/install",
                   json={"bridge_id": MIDDLE, "lights": ["23"], "spec": SEQ, "name": "Guest cycle"})
    assert r.status_code == 200, r.text
    rid = r.json()["receipt"]["receipt_id"]
    html = app.get("/effects?tab=bridge&room=middle/90")
    assert "Guest cycle" in html and "Stored on bridge" in html and "uses 4 rules" in html
    assert f'href="/automations/middle/receipt/{rid}"' in html
    r = _post(app, f"sequence/{MIDDLE}/{rid}/start")
    assert r.status_code == 200 and r.json()["op"]["residency"] == "bridge"
    running = app.get("/effects?tab=running")
    assert "Sequence" in running and "fxbadge fx-bridge" in running and "Stored on bridge" in running
    r = _post(app, f"sequence/{MIDDLE}/{rid}/uninstall")
    assert r.status_code == 200 and [k for k, _ in app.engine.calls[-2:]] == ["stop", "uninstall"]
    assert "Guest cycle" not in app.get("/effects?tab=bridge&room=middle/90")


def test_install_refusals_in_words(app: App) -> None:
    assert app.engine is not None
    app.engine.refuse = WriteRefused(Code.CAPACITY, "capacity", "needs 4 rules, 2 free above the reserve")
    r = _post(app, "sequence/install", json={"bridge_id": MIDDLE, "lights": ["23"], "spec": SEQ})
    assert r.status_code == 507
    assert r.json()["words"] == "Not enough room on the bridge: needs 4 rules, 2 free above the reserve. Nothing was sent."
    r = _post(app, "sequence/install",
                   json={"bridge_id": MIDDLE, "lights": ["23"], "spec": {**SEQ, "dwell_s": 1}})
    assert r.status_code == 400 and r.json()["reason"] == "effect_spec"
    r = _post(app, "sequence/install", json={"bridge_id": MIDDLE, "lights": ["23"], "spec": CANDLE})
    assert r.status_code == 400


def test_sequence_name_fits_the_compiler(app: App) -> None:
    """Seen live: the sequence's "<name> armed" flag made the page's default "Guest Closet cycle" too long, and the
    CompileError escaped as a 500. The form, the route and the compiler now agree on one limit."""
    assert app.engine is not None
    html = app.get("/effects?tab=bridge&room=middle/90")
    form = html[html.index('id="fxseq"'):]
    m = re.search(r'name="name" maxlength="(\d+)" value="([^"]*)"', form)
    assert m and int(m.group(1)) == SEQUENCE_NAME_MAX and 0 < len(m.group(2)) <= SEQUENCE_NAME_MAX, m
    # the page's DEFAULT name compiles: the real compiler, not the constant, is the oracle
    caps: dict[str, Any] = {c: {"available": 100} for c in ("sensors", "rules", "resourcelinks")}
    caps["rules"].update(conditions={"available": 1000}, actions={"available": 1000})
    view = BridgeView(MIDDLE, {(Class.groups, "90"): Resource(Class.groups, "90", {"lights": ["23"]})}, caps, frozenset())
    spec = effect_from_json(SEQ)
    assert isinstance(spec, Sequence)
    compile_sequence("ui-default", html_unescape(m.group(2)), spec, view)
    r = _post(app, "sequence/install", json={"bridge_id": MIDDLE, "lights": ["23"], "spec": SEQ,
                                             "name": "Guest Closet cycle and more"})
    assert r.status_code == 200, r.text
    assert app.engine.calls[-1][1][1] == "Guest Closet cycle and more"[:SEQUENCE_NAME_MAX].rstrip()
    app.engine.refuse = CompileError(Reason.NAME_LENGTH, "too long")
    r = _post(app, "sequence/install", json={"bridge_id": MIDDLE, "lights": ["23"], "spec": SEQ})
    assert r.status_code == 422 and r.json()["reason"] == "NAME_LENGTH"
    assert r.json()["words"].startswith("Not stored: ") and r.json()["words"].endswith("Nothing was sent.")


# ---------------------------------------------------------------- write guard (as v0.1)

@pytest.mark.parametrize("path", ["run", "o1/stop", "sequence/install"])
def test_cross_origin_and_csrf_refused(app: App, path: str) -> None:
    assert app.engine is not None
    r = _post(app, path, json={}, headers={"origin": "https://evil.example"})
    assert r.status_code == 403
    r = _post(app, path, json={}, headers={"x-hue-bridge-ui-csrf": "wrong"})
    assert r.status_code == 403
    r = _post(app, path, json={}, headers={"host": "evil.example"})
    assert r.status_code == 400
    # Origin null is accepted only with Sec-Fetch-Site: same-origin, and a write still needs the CSRF header
    for site in ("cross-site", "same-site"):
        r = _post(app, path, json={}, headers={"origin": "null", "sec-fetch-site": site})
        assert r.status_code == 403 and r.json()["reason"] == "cross_origin", site
    r = _post(app, path, json={}, headers={"origin": "null"})
    assert r.status_code == 403 and r.json()["reason"] == "cross_origin"
    r = _post(app, path, json={}, headers={"origin": "null", "sec-fetch-site": "same-origin",
                                           "x-hue-bridge-ui-csrf": "wrong"})
    assert r.status_code == 403 and r.json()["reason"] == "csrf"
    assert not app.engine.calls


# ---------------------------------------------------------------- the interlock in the page: driven lights refuse direct writes

def test_driven_light_ribbon_and_lock(app: App) -> None:
    assert _run(app, ["8"]).status_code == 200
    light = app.get("/devices/middle/light/8")
    assert "In effect · stop the effect first" in light
    assert re.search(r'data-act="toggle" data-k="light" data-b="EC5EEDFFFEAF55DC" data-id="8" data-lock="1"', light)
    room = app.get("/room/middle/82")
    assert "In effect · stop the effect first" in room and 'data-id="82" data-lock="1"' in room
    other = app.get("/devices/middle/light/23")
    assert "In effect" not in other and 'data-lock="1"' not in other


# ---------------------------------------------------------------- client contract (static/app.js)

JS = (Path(__file__).parents[2] / "hue_bridge_ui/web/static/app.js").read_text()


def test_js_undo_after_start_posts_stop_and_none_after_stop() -> None:
    start = JS[JS.index("async function fxStart"):JS.index("async function fxStop")]
    assert "/api/write/effects/run" in start
    assert re.search(r'toast\([^;]*\(\) => fxStop\(op\.op_id[^;]*"Undo"\)', start, re.DOTALL)
    stop = JS[JS.index("async function fxStop"):JS.index("function effects()")]
    assert '/stop`' in stop
    # after Stop: the only toast action is Run again, never Undo
    assert '"Run again"' in stop and '"Undo"' not in stop


def test_js_effects_never_reload_or_navigate() -> None:
    # no effects action moves the page, on a timer or at once; each Undo / Run again toast keeps its 9 s
    fxjs = JS[JS.index("const isOpRow"):JS.index("// ------------------------------------------------------------------ pins")]
    assert "location" not in fxjs and "fxLater" not in JS
    # the one timer is seqWatch's read-only ask after a sequence that does not loop could have ended : a GET of the listing, no write and no navigation
    watch = fxjs[fxjs.index("function seqWatch"):fxjs.index("function wireRow")]
    assert "post(" not in watch and "/api/effects/sequences/" in watch
    assert "setTimeout" not in fxjs.replace(watch, "")
    assert re.search(r"undo \? 9000", JS)


def test_js_installed_sequence_shows_in_place_and_the_draft_empties() -> None:
    # the new sequence is a row under Installed at once (no reload that could drop a draft), so the draft
    # is emptied for the next one instead of frozen; Undo uninstalls and removes that row
    seq = JS[JS.index('const seq = document.getElementById("fxseq")'):JS.index("const clearAll")]
    assert "seqList.prepend(row); wireRow(row);" in seq and "steps.length = 0; draw();" in seq
    assert 'linkNote(sb, `Installed ${name}.`, "ok", `${BASE}/automations/${seq.dataset.b}/receipt/${rec.receipt_id}`, "See the receipt")' in seq
    undo = seq[seq.index('toast("Installed sequence"'):]
    assert "/uninstall`" in undo and "row.remove();" in undo


def test_js_draft_takes_no_edits_while_install_is_in_flight() -> None:
    # the request already holds the steps it sends
    seq = JS[JS.index('const seq = document.getElementById("fxseq")'):JS.index("const clearAll")]
    assert seq.count("if (frozen()) return;") == 2  # add a step, remove a step
    assert seq.index("if (frozen()) return;") < seq.index("steps.push(")
    assert "if (!busy) return false;" in seq


def test_js_sequence_row_actions_follow_the_response() -> None:
    # Start <-> Stop & restore swap from the response, not from the (possibly held) refresh
    rows = JS[JS.index('document.querySelectorAll(".fxrow")'):]
    assert 'seqBtn("stop", "Stop & restore", j.op.op_id)' in rows
    # the row's Stop, the toast's Undo, and the sequence that finished on its own
    assert rows.count('seqBtn("seqstart", "Start", null)') == 3


def test_js_uninstall_toast_has_no_undo() -> None:
    # the uninstall receipt holds deletes the writer never reverts
    rows = JS[JS.index('document.querySelectorAll(".fxrow")'):]
    un = rows[rows.index('act === "uninstall"'):]
    un = un[:un.index("} catch")]
    assert "done(" not in un and "undoer(" not in un
    assert 'toast("Uninstalled sequence")' in un


def test_js_refusal_table_matches_server_words() -> None:
    for reason in ("slot_busy", "host_op_active", "not_streamable", "too_many_lights", "capacity", "budget"):
        assert f"{reason}:" in JS[JS.index("const FX_WHY"):JS.index("function fxWhy")], reason
    assert "Entertainment slot in use by ${d" in JS and fx.refusal_words("slot_busy", "X").startswith(
        "Entertainment slot in use by X")


def test_js_server_host_op_active_gets_the_same_words() -> None:
    w = JS[JS.index("function why(e)"):JS.index("let toastT")]
    assert 'i.code === "HOST_OP_ACTIVE") return FX_LOCK' in w


def test_js_locked_controls_send_nothing() -> None:
    w = JS[JS.index("async function write("):JS.index("document.addEventListener(\"click\"")]
    lock = w.index("ctl.dataset.lock")
    assert lock < w.index("await post(")


def test_effects_never_imports_stream() -> None:
    src = (Path(__file__).parents[2] / "hue_bridge_ui/web/effects.py").read_text()
    assert "hue_bridge_ui.stream" not in src and "import stream" not in src


# ------------------------------------------------------------------ in-server restore / ack
class _Conn:
    """`http.client.HTTPConnection` shape over a TestClient that carries NO default headers (the CLI sends its own)."""

    def __init__(self, client: TestClient) -> None:
        self.c, self.r = client, None

    def request(self, method: str, path: str, body: Any = None, headers: Any = None) -> None:
        self.r = self.c.request(method, path, content=body, headers=headers)

    def getresponse(self) -> Any:
        return self

    @property
    def status(self) -> int:
        return int(self.r.status_code)  # type: ignore[union-attr]

    def read(self) -> bytes:
        return bytes(self.r.content)  # type: ignore[union-attr]

    def close(self) -> None:
        pass


def test_obligation_ack_and_restore_run_in_server_while_it_runs(tmp_path: Path, erig: ERig) -> None:
    """While the server holds the journals, ack and retry go through its write guard (same-origin +
    CSRF, principal = who); `hue_bridge_ui effects ack-failed` reaches the same route through the front door."""
    from types import SimpleNamespace

    from hue_bridge_ui.stream.service import Obligations, ack_via_server, operator_acks, restore_obligations
    r = erig
    ops = []
    for _ in range(2):
        op = r.eng.start(Candle((0.52, 0.41), (40, 254), 0.1), ("8", "23", "24"), "ace")
        with pytest.MonkeyPatch.context() as mp:
            _light8_never_restores(r, mp)
            r.eng.stop(op, "ace")
        ops.append(op)
        if len(ops) == 1:  # free light 8 again so the second effect can take it
            Obligations({MIDDLE: r.eng}).ack(f"{op}-8", "ace", "first one: dismissed")
            # a pre-image distinct from the injected readback (bri 3), so the second restore fails too
            r.wrig.fb.dump["lights"]["8"]["state"].update({"on": True, "bri": 120, "colormode": "xy", "xy": [0.3, 0.4]})
    assert [o["op_id"] for o in restore_obligations(r.eng)] == [ops[1]]
    gen = _make(tmp_path, FakeEngine(), Obligations({MIDDLE: r.eng}))
    a = next(gen)
    try:
        oid = f"{ops[1]}-8"
        assert _post(a, f"obligations/{oid}/ack", json={}).json()["reason"] == "ack_needs_why"
        assert _post(a, f"obligations/{oid}/ack", json={"why": "x"},
                     headers={"x-hue-bridge-ui-csrf": "wrong"}).status_code == 403
        assert _post(a, "obligations/op_00-8/restore").status_code == 404
        assert restore_obligations(r.eng)[0]["id"] == oid  # nothing above acked or wrote anything
        settings = SimpleNamespace(allowed_hosts=frozenset({"ui.example"}), secret=lambda: a.c.headers["x-hue-bridge-ui-secret"]
                                   .encode(), listen=None)
        bare = TestClient(a.c.app, base_url="https://ui.example")
        assert ack_via_server(settings, ops[1], "8", "mallory", "x", connect=lambda: _Conn(bare)) == 2
        assert ack_via_server(settings, ops[1], "8", "ace", "left as is", connect=lambda: _Conn(bare)) == 0
        assert restore_obligations(r.eng) == []
        acks = operator_acks(r.eng)
        assert (ops[1], "8") in acks
        assert _post(a, f"obligations/{oid}/restore").json()["reason"] == "not_restorable"
    finally:
        gen.close()


def test_obligation_restore_route_writes_and_resolves(tmp_path: Path, erig: ERig) -> None:
    from hue_bridge_ui.stream.service import Obligations, restore_obligations
    r = erig
    op = r.eng.start(Candle((0.52, 0.41), (40, 254), 0.1), ("8", "23", "24"), "ace")
    with pytest.MonkeyPatch.context() as mp:
        _light8_never_restores(r, mp)
        r.eng.stop(op, "ace")
    gen = _make(tmp_path, FakeEngine(), Obligations({MIDDLE: r.eng}))
    a = next(gen)
    try:
        resp = _post(a, f"obligations/{op}-8/restore")
        assert resp.status_code == 200 and resp.json()["result"] == "ok", resp.text
        assert restore_obligations(r.eng) == []
    finally:
        gen.close()


def test_row_of_a_closed_op_with_an_obligation_offers_restore_and_dismiss() -> None:
    op = {"op_id": "op_1", "state": "closed", "close_reason": "restore_failed", "restore": {"8": "failed", "23": "ok"},
          "lights": ["8", "23"], "residency": "host", "spec": {"kind": "candle"}}
    rv = fx.row_view(op, {"8": "Closet"})
    assert rv.actions == ("restore", "dismiss") and "restore failed on Closet" in rv.state
    assert "Restore or dismiss it first" in fx.refusal_words("restore_pending", "8")


# ---------------------------------------------------------------- Running / Recent, rows,
# room line, Install bar

def _op(op_id: str, bridge: str = MIDDLE, age_s: float = 60, **over: Any) -> dict[str, Any]:
    return {"op_id": op_id, "residency": "host", "bridge_id": bridge, "lights": ["8"], "spec": CANDLE,
            "started_at": time.time() - age_s, "reconnects": 0, "restore": {}, "close_reason": None, **over}


CLEAN = {"state": "closed", "close_reason": "stopped", "restore": {"8": "ok"}}


def _lists(html: str) -> tuple[list[str], list[str], str]:
    main = html.split('data-list="main">', 1)[1].split('data-f="none"', 1)[0]
    recent_box = html.split('<details class="section fxrecent"', 1)[1].split("</details>", 1)[0]
    recent = recent_box.split('data-list="recent">', 1)[1]
    return re.findall(r'data-op="([^"]+)"', main), re.findall(r'data-op="([^"]+)"', recent), recent_box


def test_running_lists_live_and_undecided_rows_and_recent_holds_clean_stops(app: App) -> None:
    assert app.engine is not None
    app.engine.op_list += [
        _op("live", state="running"),
        _op("clean", **CLEAN),
        _op("failed", state="closed", close_reason="stopped", restore={"8": "failed"}),  # restore failed: decide
        _op("taken", state="preempted", holder="Sync Box"),  # taken over: decide
        _op("old", age_s=2 * 86400, **CLEAN),  # a clean stop from two days ago drops off the page
    ]
    html = app.get("/effects?tab=running")
    main, recent, box = _lists(html)
    assert main == ["live", "failed", "taken"]
    assert recent == ["clean"] and "old" not in html
    assert box.startswith(">") and " hidden" not in box.split(">", 1)[0]  # shown, collapsed (no `open`)
    assert "open" not in box.split(">", 1)[0]
    assert '<small data-f="nrecent">1 stopped, lights restored</small>' in box
    assert "data-fx-clear>Clear all</button>" in box
    assert re.search(r'data-f="none" hidden>Nothing running', html)


def test_recent_is_hidden_when_nothing_finished_cleanly(app: App) -> None:
    html = app.get("/effects?tab=running")
    assert re.search(r'<details class="section fxrecent" hidden>', html)
    assert re.search(r'<p class="hint" data-f="none">Nothing running', html)


def test_split_rows_keeps_every_row_that_needs_a_decision() -> None:
    now = time.time()
    rows = [fx.row_view(_op(f"o{i}", **over)) for i, (over, _, _) in enumerate(STATES)]
    main, recent = fx.split_rows(rows, now)
    assert len(main) == len(STATES) and recent == []
    clean = [fx.row_view(_op("a", age_s=10, **CLEAN)), fx.row_view(_op("b", age_s=3600, **CLEAN)),
             fx.row_view(_op("c", age_s=fx.RECENT_S + 60, **CLEAN))]
    main, recent = fx.split_rows(clean, now)
    assert main == [] and [r.op_id for r in recent] == ["a", "b"]


def test_clear_all_forgets_only_clean_stops_on_writable_bridges(app: App) -> None:
    assert app.engine is not None
    app.engine.op_list += [_op("clean", **CLEAN), _op("old", age_s=2 * 86400, **CLEAN), _op("live", state="running"),
                           _op("failed", state="closed", close_reason="stopped", restore={"8": "failed"}),
                           _op("front", bridge=FRONT, **CLEAN)]
    r = _post(app, "clear")
    assert r.status_code == 200, r.text
    assert sorted(r.json()["cleared"]) == ["clean", "old"]
    # a dismiss is Hue Bridge UI's record only: nothing but dismiss reached the engine, and nothing else changed
    assert [c[0] for c in app.engine.calls] == ["dismiss", "dismiss"]
    assert sorted(o["op_id"] for o in app.engine.ops()) == ["failed", "front", "live"]


def test_clear_all_refused_part_way_still_names_the_rows_it_cleared(app: App) -> None:
    """A dismiss refused after earlier ones succeeded answers with the refusal AND the
    ids already cleared, so the page removes exactly those rows."""
    assert app.engine is not None
    eng = app.engine
    eng.op_list += [_op("a", **CLEAN), _op("b", **CLEAN), _op("c", **CLEAN)]
    real = eng.dismiss

    def dismiss(op_id: str, principal: str) -> None:
        if op_id == "b":
            raise WriteRefused(Code.MISSING, "no_such_op", "b")
        real(op_id, principal)

    eng.dismiss = dismiss  # type: ignore[method-assign]
    r = _post(app, "clear")
    assert r.status_code == 404, r.text
    j = r.json()
    assert j["reason"] == "no_such_op" and j["cleared"] == ["a"] and j["words"] and "fx_n" in j
    assert sorted(o["op_id"] for o in eng.ops()) == ["b", "c"]


@pytest.mark.parametrize(("exc", "status", "code", "words"), [
    (WriteFailed("rejected", "b"), 502, "BRIDGE", "The bridge rejected it"),
    (WriteUnverified("unverified", "b", None), 502, "BRIDGE", "The bridge did not confirm it"),
    (OSError("disk full"), 500, "LOCAL", "could not finish clearing"),
    (TimeoutError("read timed out"), 500, "LOCAL", "could not finish clearing"),
    (sqlite3.OperationalError("locked"), 500, "LOCAL", "could not finish clearing"),
])
def test_clear_all_failed_part_way_still_names_the_rows_it_cleared(app: App, exc: Exception, status: int, code: str,
                                                                    words: str) -> None:
    """A dismiss that FAILS (WriteFailed and its subclasses, the errors the effect
    `run` wrapper answers) after earlier ones succeeded also answers with the ids already cleared.
    An unverified outcome and a local failure are not worded as a bridge rejection."""
    assert app.engine is not None
    eng = app.engine
    eng.op_list += [_op("a", **CLEAN), _op("b", **CLEAN), _op("c", **CLEAN)]
    real = eng.dismiss

    def dismiss(op_id: str, principal: str) -> None:
        if op_id == "b":
            raise exc
        real(op_id, principal)

    eng.dismiss = dismiss  # type: ignore[method-assign]
    r = _post(app, "clear")
    assert r.status_code == status, r.text
    j = r.json()
    assert j["code"] == code and j["cleared"] == ["a"] and words in j["words"] and "fx_n" in j
    if code == "LOCAL" or isinstance(exc, WriteUnverified):
        assert "rejected" not in j["words"]
    if code == "LOCAL":  # a timeout after a request left may have reached a bridge; say only what is known
        assert "nothing was sent" not in j["words"] and "Cleared: a." in j["words"]


def test_sequence_install_answers_with_the_stored_name(app: App) -> None:
    """An empty name field is stored as "Sequence"; the answer says so."""
    r = _post(app, "sequence/install", json={"bridge_id": MIDDLE, "lights": ["23"], "spec": SEQ, "name": ""})
    assert r.status_code == 200 and r.json()["name"] == "Sequence", r.text
    r = _post(app, "sequence/install", json={"bridge_id": MIDDLE, "lights": ["23"], "spec": SEQ, "name": "Guest cycle  "})
    assert r.json()["name"] == "Guest cycle"


def test_clear_all_has_the_write_guard(app: App) -> None:
    assert app.engine is not None
    app.engine.op_list.append(_op("clean", **CLEAN))
    assert _post(app, "clear", headers={"x-hue-bridge-ui-csrf": "wrong"}).status_code == 403
    assert _post(app, "clear", headers={"origin": "https://evil.example"}).status_code == 403
    assert app.engine.calls == [] and [o["op_id"] for o in app.engine.ops()] == ["clean"]


def test_effect_answers_carry_the_row_the_page_shows(app: App) -> None:
    j = _run(app, ["8"]).json()
    assert j["row"] == "running" and j["tone"] == "ok" and j["actions"] == ["stop"] and j["recent"] is False
    j = _post(app, f"{j['op']['op_id']}/stop").json()
    assert j["row"] == "stopped, lights restored" and j["actions"] == ["run_again", "dismiss"] and j["recent"] is True


def test_restore_answer_names_lights_and_moves_the_row(app: App) -> None:
    assert app.engine is not None
    app.engine.op_list.append(_op("failed", state="closed", close_reason="stopped", restore={"8": "failed"}))
    html = app.get("/effects?tab=running")
    assert "restore failed on Sam&#39;s Closet Light" in html
    j = _post(app, "failed/restore").json()
    assert j["recent"] is True and j["row"] == "stopped, lights restored"


def test_picked_room_is_one_line_with_change_room(app: App) -> None:
    for tab in ("run", "bridge"):
        html = app.get(f"/effects?tab={tab}&room=middle/82")
        box = html.split('<details class="section first fxroompick">', 1)[1].split("</details>", 1)[0]
        assert re.search(r"<summary><h3>Room <small>Sam&#39;s Closet · [^<]+</small></h3><span class=\"pbtn\">Change room</span></summary>", box)
        assert 'class="refs fxrooms"' in box and "chip-selected" in box  # the chips are inside, hidden until opened
    html = app.get("/effects?tab=run")
    assert "fxroompick" not in html and 'class="refs fxrooms"' in html  # no room yet: the chips are the picker
    assert "fxroompick" not in app.get("/effects?tab=run&light=middle/8")


def test_bridge_tab_install_is_in_a_sticky_bar(app: App) -> None:
    html = app.get("/effects?tab=bridge&room=middle/82")
    form = html.split('<form class="fxform" id="fxseq"', 1)[1].split("</form>", 1)[0]
    assert 'type="submit"' not in form
    bar = html.split('<div class="fxbar" id="fxseqbar"', 1)[1].split("</section>", 1)[0]
    assert '<button type="submit" form="fxseq" class="pbtn pri">Install</button>' in bar
    assert 'class="wnote" role="status"' in bar and 'data-f="cost"' in bar
    assert bar.rstrip().endswith("</div>")  # nothing after the bar in the section: it sticks to its bottom
    assert 'class="rlist mine fxseqs"' in html and re.search(r'data-f="noseq">No sequence stored', html)
    css = (Path(__file__).parents[2] / "hue_bridge_ui/web/static/style.css").read_text()
    assert re.search(r"body:has\(#fxseqbar\) \.toast\{bottom:", css)


def test_every_effects_answer_carries_the_live_count(app: App) -> None:
    # the header pill, the Running tab badge and its heading follow each answer in place
    assert app.engine is not None
    r = _post(app, "run", json={"bridge_id": MIDDLE, "lights": ["8"], "spec": CANDLE})
    assert r.status_code == 200, r.text
    assert r.json()["fx_n"] == 1
    op = r.json()["op"]["op_id"]
    r = _post(app, f"{op}/stop")
    assert r.status_code == 200 and r.json()["fx_n"] == 0, r.text
    r = _post(app, "clear")
    assert r.status_code == 200 and r.json()["fx_n"] == 0, r.text
    page = app.get("/effects?tab=running")
    assert 'data-f="fxrun">0 driving lights now' in page and 'data-f="fxtab" hidden' in page


def test_sequence_listing_is_read_only_and_says_whether_each_runs(app: App) -> None:
    # the open Bridge-stored tab asks this after a sequence that does not loop could have ended
    assert app.engine is not None
    app.engine.seqs.append({"bridge_id": MIDDLE, "receipt_id": "rc-a", "name": "a", "spec": SEQ, "running": True,
                            "op_id": "op-x"})
    app.engine.seqs.append({"bridge_id": MIDDLE, "receipt_id": "rc-b", "name": "b", "spec": SEQ, "running": False})
    r = app.c.get(f"/api/effects/sequences/{MIDDLE}")
    assert r.status_code == 200, r.text
    assert r.json()["sequences"] == [{"receipt_id": "rc-a", "running": True, "op_id": "op-x"},
                                     {"receipt_id": "rc-b", "running": False, "op_id": None}]
    assert r.json()["fx_n"] == 0
    assert app.engine.calls == []  # a read: nothing reached the engine's write side
    assert app.c.get(f"/api/effects/sequences/{FRONT}").status_code == 404  # not an effects bridge here


def test_bridge_tab_marks_a_sequence_that_ends_on_its_own(app: App) -> None:
    # the page tells app.js which rows end on their own (and when), so a row already running when
    # the tab opens is watched too; a looping sequence carries no mark
    assert app.engine is not None
    app.engine.seqs.append({"bridge_id": MIDDLE, "receipt_id": "rc-once", "name": "once",
                            "spec": {**SEQ, "loop": False}, "running": True, "op_id": "op-x"})
    app.engine.seqs.append({"bridge_id": MIDDLE, "receipt_id": "rc-loop", "name": "loop", "spec": SEQ,
                            "running": True, "op_id": "op-y"})
    html = app.get("/effects?tab=bridge&room=middle/82")
    assert 'data-rid="rc-once" data-b="' in html and 'data-op="op-x" data-once="9.0"' in html
    loop_row = html[html.index('data-rid="rc-loop"'):]
    assert "data-once" not in loop_row[:loop_row.index(">")]
