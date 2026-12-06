"""The programmer: every route and form, offline.

Three rigs:
  * `served`  the real runtime over the 2026-10-19 fixtures (no writer; the read-only/offline case)
  * `pc`      `ProgramControl` + `HueV1RulesBackend` over the writable RuleBridge (no HTTP)
  * `web`     `create_app` with DirectControl + ProgramControl over that RuleBridge, through the real
              TLS pin and recording proxy: the full UI flow preview -> install -> receipt -> uninstall
"""

from __future__ import annotations

import html
import json
import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import pytest
from fastapi.testclient import TestClient

from hue_bridge_ui.backend.hue_v1_rules.compiler import compile_automation
from hue_bridge_ui.control import DirectControl
from hue_bridge_ui.control.automation import INSTALL_GATE_OPEN, ProgramControl, plan_digest
from hue_bridge_ui.core.address import Class, Resource
from hue_bridge_ui.core.tag import tag_of
from hue_bridge_ui.model.automation import (Automation, Behavior, Button, Cycle, DarkIs, GroupIs, Presence, RecallScene,
                                     Rotary, SetGroup, StepGroup, TimeWindow, Toggle, Wait, from_json, to_json)
from hue_bridge_ui.model.automation import FlagIs, GroupPower, SetFlag, Virtual
from hue_bridge_ui.model.automation import Dark, EnableSensor, Gesture, SetLight
from hue_bridge_ui.web import programs as prog
from hue_bridge_ui.web.app import CSRF_HEADER, DEMO_TEXT, PRINCIPAL_HEADER, RO_TEXT, SECRET_HEADER, create_app
from tests._fixtures import DEV_BRIDGE
from tests.compiler.test_install import R, r  # noqa: F401  (the RuleBridge + writer fixture)
from tests.web.test_web import Served, serve_offline

SECRET = "s" * 32
DIMMER = "60"  # Middle "Mid Closet Dimmer" (RWL022)
MOTION = "3"  # Middle "Laundry Room Sensor" (SML003; light level = 4)
WALL2 = "22"  # Middle "Patio & Entryway Switch" (RDM004)
OFFLINE_BRIDGE = "EC5EEDFFFEAF55DC"  # Middle as served offline (no writer)
OTHER_BRIDGE = "EC5EEDFFFEB09B94"  # a read-only bridge


@pytest.fixture
def served(tmp_path: Path) -> Iterator[Served]:
    yield from serve_offline(tmp_path, poison=False)


def _text(h: str) -> str:
    return html.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", h)))


def _csrf(served: Served) -> str:
    m = re.search(r'name="csrf" value="([^"]+)"', served.get("/automations/middle/source").text)
    assert m, "the editor form carries no csrf"
    return html.unescape(m.group(1))


def _post_src(served: Served, text: str, bridge: str = "middle", csrf: str | None = None,
              headers: dict[str, str] | None = None) -> Any:
    """Submit the generic editor as the browser does: a same-origin form POST, source in the body.
    `headers` replaces the default request headers whole (to send another Origin / Sec-Fetch-Site)."""
    c = served.http
    url = f"http://ui.example/automations/{bridge}/source"
    tok = _csrf(served) if csrf is None else csrf
    if headers is None:
        headers = {"host": "ui.example", SECRET_HEADER: served.secret, PRINCIPAL_HEADER: "ace",
                   "origin": "https://ui.example", "content-type": "application/x-www-form-urlencoded"}
    return c.post(url, content=urlencode({"csrf": tok, "src": text}), headers=headers)


# =============================================================== pure: slots / form -> source / words
def test_slots_follow_the_hardware() -> None:
    dimmer = prog.slots("dimmer")
    assert {s.button for s in dimmer} == {1, 2, 3, 4}
    assert {s.gesture for s in dimmer} == {"short_release", "hold", "long_release", "press"}  # repeat = hold
    assert [s.key for s in prog.slots("wall", inputs=2, devicemode="dualrocker")] == ["b1_press", "b2_press"]
    assert len(prog.slots("wall", inputs=1, devicemode="singlepushbutton")) == 4
    assert {s.button for s in prog.slots("dial")} == {1, 2, 3, 4}
    assert prog.slots("motion") == []


def _f(**kw: Any) -> prog.Form:
    q: dict[str, list[str]] = {}
    for k, v in kw.items():
        q[k] = v if isinstance(v, list) else [str(v)]
    return prog.form_from(q, [s.key for s in prog.slots("dimmer")])


def test_switch_form_compiles_every_supported_shape() -> None:
    f = _f(g="82", b1_short_release="cycle", b1_short_release_c=["sA", "sB", "sC"], cr="30",
           b2_hold="up", b3_hold="down", b4_short_release="off", b2_short_release="on", b2_short_release_p="50",
           b2_short_release_t="5", ws="18:00", we="23:00", wd=["sat", "sun"])
    a = prog.switch_automation(DEV_BRIDGE, DIMMER, "Mid Closet Dimmer", DIMMER, None, prog.slots("dimmer"), f)
    assert a is not None, f.errors
    kinds = {(p.trigger.button, p.trigger.gesture.value): p for p in a.programs if isinstance(p.trigger, Button)}
    cyc = kinds[(1, "short_release")]
    assert isinstance(cyc, Cycle) and [s[0].scene for s in cyc.steps] == ["sA", "sB", "sC"]  # type: ignore[union-attr]
    assert cyc.reset_after_s == 30
    assert kinds[(2, "hold")].actions == (StepGroup("82", bri_inc=254, transitiontime=50),)  # type: ignore[union-attr]
    # hold-to-dim stops on release although the release slot was left empty
    assert kinds[(2, "long_release")].actions == (StepGroup("82", bri_inc=0),)  # type: ignore[union-attr]
    assert kinds[(3, "long_release")].actions == (StepGroup("82", bri_inc=0),)  # type: ignore[union-attr]
    assert kinds[(2, "short_release")].actions == (SetGroup("82", on=True, bri=127), Wait(300),  # type: ignore[union-attr]
                                                   SetGroup("82", on=False))
    win = (TimeWindow("18:00:00", "23:00:00", ("sat", "sun")),)
    assert a.restrictions == ()  # the window rides on each program, so the release stop can skip it
    assert cyc.restrictions == win and kinds[(2, "hold")].restrictions == win
    assert kinds[(2, "long_release")].restrictions == ()  # the stop is never gated
    assert from_json(json.loads(json.dumps(to_json(a)))) == a  # what the generic editor round-trips
    assert len(a.name) <= 18 and a.id == prog.auto_id(DEV_BRIDGE, DIMMER)


def test_hold_stop_runs_outside_the_window() -> None:
    """Hold at 22:59 inside an 18:00-23:00 window, release at 23:00:01. The ramp's stop
    must not be windowed or the group keeps ramping. An explicit 'stop' plus a windowed scene on the same
    release splits into an ungated stop and the windowed rest."""
    f = _f(g="82", b2_hold="up", b2_long_release="stop", b3_hold="down", b3_long_release="scene",
           b3_long_release_s="sA", ws="18:00", we="23:00")
    a = prog.switch_automation(DEV_BRIDGE, DIMMER, "D", DIMMER, None, prog.slots("dimmer"), f)
    assert a is not None, f.errors
    win = (TimeWindow("18:00:00", "23:00:00"),)
    rel = [p for p in a.programs if isinstance(p.trigger, Button) and p.trigger.gesture.value == "long_release"]
    assert Behavior(Button(DIMMER, 2, "long_release"), (StepGroup("82", bri_inc=0),)) in rel  # type: ignore[arg-type]
    assert Behavior(Button(DIMMER, 3, "long_release"), (StepGroup("82", bri_inc=0),)) in rel  # type: ignore[arg-type]
    assert Behavior(Button(DIMMER, 3, "long_release"), (RecallScene("82", "sA"),), win) in rel  # type: ignore[arg-type]
    assert len(rel) == 3
    stops = [p for p in a.programs if isinstance(p, Behavior) and p.actions == (StepGroup("82", bri_inc=0),)]
    assert len(stops) == 2 and all(p.restrictions == () for p in stops)


def test_toggle_and_ring() -> None:
    f = prog.form_from({"g": ["82"], "b1_short_release": ["toggle"], "ring": ["10"]},
                       [s.key for s in prog.slots("dial")])
    a = prog.switch_automation(DEV_BRIDGE, "93", "Dial", "93", "94", prog.slots("dial"), f)
    assert a is not None, f.errors
    assert Behavior(Button("93", 1), (Toggle("82"),)) in a.programs
    assert Behavior(Rotary("94", True), (StepGroup("82", bri_inc=25, transitiontime=4),)) in a.programs
    assert Behavior(Rotary("94", False), (StepGroup("82", bri_inc=-25, transitiontime=4),)) in a.programs


@pytest.mark.parametrize("kw,want", [
    ({}, "Nothing is bound yet"),
    ({"g": ""}, "Pick the room"),
    ({"b1_short_release": "cycle", "b1_short_release_c": "only"}, "2 to 10 scenes"),
    ({"b1_short_release": "scene"}, "pick a scene"),
    ({"b1_short_release": "on", "b1_short_release_p": "150"}, "outside 1..100"),
    ({"b1_short_release": "on", "b1_short_release_p": "x"}, "not a whole number"),
    ({"b1_hold": "toggle"}, "not offered for this event"),
    ({"b1_short_release": "off", "ws": "18:00"}, "both a start and an end"),
    ({"b1_short_release": "off", "ws": "25:00", "we": "23:00"}, "HH:MM"),
    ({"b1_short_release": "toggle", "b1_short_release_t": "5"}, "cannot carry a countdown"),
])
def test_incomplete_switch_forms_say_why(kw: dict[str, str], want: str) -> None:
    f = _f(**({"g": "82"} | kw))
    assert prog.switch_automation(DEV_BRIDGE, DIMMER, "D", DIMMER, None, prog.slots("dimmer"), f) is None
    assert any(want in e for e in f.errors), f.errors


def test_motion_form() -> None:
    f = prog.form_from({"g": ["82"], "m": ["on"], "m_p": ["60"], "dark": ["1"], "only_off": ["1"], "after": ["5"],
                        "then": ["dim"], "ws": ["22:00"], "we": ["06:00"]}, [])
    a = prog.motion_automation(DEV_BRIDGE, MOTION, "Laundry Room Sensor", MOTION, "4", f)
    assert a is not None, f.errors
    on, dim, off, manual = a.programs
    assert on == Behavior(Presence(MOTION, True), (SetGroup("82", on=True, bri=152), SetFlag("@a", True)),
                          (TimeWindow("22:00:00", "06:00:00"), DarkIs("4", True), GroupIs("82", False)))
    # the timers act only if THIS program lit the room (flag @a), never on a scene
    # someone turned on by hand; a manual off forgets the claim
    armed = (FlagIs("@a", True),)
    assert dim == Behavior(Presence(MOTION, False, 300), (SetGroup("82", bri=51),), armed)
    assert off == Behavior(Presence(MOTION, False, 330), (SetGroup("82", on=False), SetFlag("@a", False)), armed)
    assert manual == Behavior(GroupPower("82", False), (SetFlag("@a", False),), armed)
    assert a.virtuals == (Virtual("a", flag=True),)
    assert from_json(json.loads(json.dumps(to_json(a)))) == a
    # without only_off the timers stay unguarded (they own the room by design) and no memory is declared
    plain = prog.form_from({"g": ["82"], "m": ["on"], "after": ["5"]}, [])
    pa = prog.motion_automation(DEV_BRIDGE, MOTION, "x", MOTION, None, plain)
    assert pa is not None and pa.virtuals == () and all(p.restrictions == () for p in pa.programs[1:])
    s = prog.motion_summary(f, "Laundry", {}, 12)
    assert "dark (below about 12 lux)" in s and "Laundry is off" in s and "dim Laundry to 20%" in s
    nolux = prog.form_from({"g": ["82"], "m": ["on"], "dark": ["1"]}, [])
    assert prog.motion_automation(DEV_BRIDGE, MOTION, "x", MOTION, None, nolux) is None
    assert any("no light-level entry" in e for e in nolux.errors)


def test_describe_rule_reads_negated_windows() -> None:
    """An iConnectHue rule with `not in` is true OUTSIDE the range; never show it as 'between'."""
    def cond(op: str) -> dict[str, Any]:
        return {"conditions": [{"address": "/config/localtime", "operator": op, "value": "W124/T08:00:00/T17:00:00"}],
                "actions": []}
    assert prog.describe_rule(cond("in"), {}).startswith("between 08:00–17:00 Mon,Tue,Wed,Thu,Fri")
    out = prog.describe_rule(cond("not in"), {})
    assert out.startswith("outside 08:00–17:00 Mon,Tue,Wed,Thu,Fri") and "between" not in out


def test_describe_rule_brightness_only_is_not_on() -> None:
    """`bri` without `on: true` leaves an off group off; never describe it as 'on'."""
    one = prog.describe_rule({"actions": [{"address": "/groups/1/action", "body": {"bri": 51}}]}, {"g1": "Bedroom"})
    assert one == "always → Bedroom: brightness 20% if on"
    on = prog.describe_rule({"actions": [{"address": "/groups/1/action", "body": {"on": True, "bri": 51}}]},
                            {"g1": "Bedroom"})
    assert on == "always → Bedroom: on 20%"


def test_binding_an_unreported_input_is_refused_in_words(served: Served) -> None:
    """Input 2 of a single-rocker module is refused, never exported as source."""
    sl = prog.slots("wall", inputs=1, devicemode="singlerocker")
    f = prog.form_from({"g": ["82"], "b2_press": ["on"]}, [s.key for s in sl])
    assert prog.switch_automation(DEV_BRIDGE, WALL2, "W", WALL2, None, sl, f) is None
    assert any("b2_press" in e and "does not report" in e for e in f.errors), f.errors
    t = _text(served.get(f"/program/middle/{WALL2}/plan?g=82&b2_press=on").text)
    assert "does not report that event" in t and "button=2" not in t


def test_source_editor_over_the_limit_keeps_the_text(served: Served) -> None:
    """Over SOURCE_MAX the editor says so and keeps every character; nothing compiles."""
    from hue_bridge_ui.web.app import SOURCE_MAX
    body = json.dumps(to_json(_src()))
    text = body[:-1] + "," + '"pad": "' + "x" * SOURCE_MAX + '"}'
    h = _post_src(served, text).text
    t = _text(h)
    assert f"the limit is {SOURCE_MAX}" in t and "Nothing was compiled" in t
    assert "x" * SOURCE_MAX in html.unescape(h)  # the full text is still in the editor
    assert "rules to create" not in t


def test_source_editor_never_echoes_a_bridge_key(served: Served) -> None:
    """A pasted /api/<key>/ address is stripped from the page and every link."""
    key = "A" * 40
    raw = {"version": 1, "id": "k", "name": "K", "programs": [{"kind": "behavior", "trigger": {
        "kind": "button", "sensor": DIMMER, "button": 1}, "actions": [{"kind": "raw", "address":
                                                                      f"/api/{key}/groups/82/action",
                                                                      "body": {"on": True}}]}]}
    h = _post_src(served, json.dumps(raw)).text
    assert key not in h and "contained a bridge key" in _text(h)
    js = (Path(__file__).parents[2] / "hue_bridge_ui/web/static/app.js").read_text(encoding="utf-8")
    assert "form.srcform" in js and "redactKeys(ta.value)" in js  # the client still strips (defence in depth)


def _js_bridge_key() -> str:
    js = (Path(__file__).parents[2] / "hue_bridge_ui/web/static/app.js").read_text(encoding="utf-8")
    m = re.search(r"const BRIDGE_KEY = /(.+)/g;", js)
    assert m, "BRIDGE_KEY not found in app.js"
    return m.group(1)


def test_bridge_key_pattern_is_one_pattern_in_js_and_python() -> None:
    """The client guard and the server guard are the same regex (JS escapes its slashes)."""
    from hue_bridge_ui.web.app import BRIDGE_KEY_RE
    assert _js_bridge_key().replace("\\/", "/") == BRIDGE_KEY_RE


_TAILS = ["", "/", "/groups/82/action", "?x=1", "#f", " ", "'"]
_USERS = ["abcdefghij", "0123456789abcdefghi", "0123456789abcdef0123456789abcdef01234567", "ace_hue_user_1",
          "ace-hue-user-2", "a_b-c"]


def _js_redact(node: str, text: str) -> str:
    """Run app.js's own redactKeys (extracted verbatim) in node."""
    import subprocess
    js = (Path(__file__).parents[2] / "hue_bridge_ui/web/static/app.js").read_text(encoding="utf-8")
    a = js.index("  const BRIDGE_KEY = ")
    b = js.index("  function programmer()")
    prog = js[a:b] + "\nprocess.stdout.write(redactKeys(process.argv[1]));\n"
    return subprocess.run([node, "-e", prog, text], capture_output=True, text=True, check=True).stdout


def _served_page_and_log(served: Served, sent: str) -> tuple[str, str, list[str]]:
    import logging
    access = logging.getLogger("uvicorn.access")
    lines: list[str] = []

    class _H(logging.Handler):
        def emit(self, rec: logging.LogRecord) -> None:
            lines.append(rec.getMessage())

    hd, lvl = _H(), access.level
    access.addHandler(hd)
    access.setLevel(logging.INFO)
    try:
        r = _post_src(served, sent)
        url = str(r.request.url)
    finally:
        access.removeHandler(hd)
        access.setLevel(lvl)
    return url, r.text, lines


def _raw(address: str) -> str:
    return json.dumps({"version": 1, "id": "k", "name": "K", "programs": [{"kind": "behavior", "trigger": {
        "kind": "button", "sensor": DIMMER, "button": 1}, "actions": [{"kind": "raw", "address": address,
                                                                       "body": {"on": True}}]}]})


@pytest.mark.parametrize("user", _USERS)
def test_bridge_key_stripped_by_structure(served: Served, user: str) -> None:
    """The segment after /api/ is a key whatever its length (10, 19, 40) or charset
    (`_`, `-`), in all 7 endings. The server guard alone keeps it out of the page; the browser guard (the real
    app.js function, run in node where installed) keeps it out of the sent URL and the access log. The endings
    are looped, not parametrized: one served app per username keeps the full suite under a 1024-fd ulimit."""
    from hue_bridge_ui.web.app import _redact_keys
    import shutil
    node = shutil.which("node")
    for tail in _TAILS:
        pasted = _raw(f"http://bridge/api/{user}{tail}")
        h = _post_src(served, pasted).text
        assert html.unescape(h).count(f"/api/{user}") == 0 and "contained a bridge key" in _text(h)
        sent, hit = _redact_keys(pasted)
        assert hit and f"/api/{user}" not in sent and "/api/<key>" in sent
        if node is not None:
            js_sent = _js_redact(node, pasted)
            assert f"/api/{user}" not in js_sent and "/api/<key>" in js_sent
            sent = js_sent
        url, page_text, lines = _served_page_and_log(served, sent)
        for hay in [url, page_text, *lines]:
            assert f"/api/{user}" not in html.unescape(hay)
        assert lines


def _log_lines(fn: Any) -> tuple[Any, list[str]]:
    import logging
    access = logging.getLogger("uvicorn.access")
    lines: list[str] = []

    class _H(logging.Handler):
        def emit(self, rec: logging.LogRecord) -> None:
            lines.append(rec.getMessage())

    hd, lvl = _H(), access.level
    access.addHandler(hd)
    access.setLevel(logging.INFO)
    try:
        out = fn()
    finally:
        access.removeHandler(hd)
        access.setLevel(lvl)
    return out, lines


def _links(page: str) -> list[str]:
    """Every rendered href, form action and src attribute (unescaped)."""
    return [html.unescape(v) for v in re.findall(r'\b(?:href|action|src)="([^"]*)"', page)]


def test_editor_transport_carries_no_source_in_a_url(served: Served) -> None:
    """The CLASS: the editor POSTs its source in the body. The original malformed \\u0061pi payload,
    the 7 endings and a raw 40-hex key, submitted through the editor: the access log has 0 occurrences of the
    key and no src= at all, and no Location/href/action on the response carries the key or a src= query.
    No redactor is involved: the malformed payload is not caught by it, and it still never reaches a URL."""
    from hue_bridge_ui.web.app import _redact_keys
    hexkey = "0123456789abcdef0123456789abcdef01234567"
    malformed = '{"address":"/\\u0061pi/' + hexkey + '/groups/82/action",'
    assert _redact_keys(malformed) == (malformed, False)  # the instance the redactor cannot see
    payloads = [(hexkey, malformed), (hexkey, _raw(f"/api/{hexkey}/groups/82/action"))]
    payloads += [(hexkey, _raw(f"http://bridge/api/{hexkey}{t}")) for t in _TAILS]
    tok = _csrf(served)
    for key, sent in payloads:
        r, lines = _log_lines(lambda: _post_src(served, sent, csrf=tok))
        assert r.status_code == 200 and lines
        for ln in lines:
            assert key not in ln and "src=" not in ln and "?" not in ln.split('"')[1], ln
        assert key not in str(r.request.url) and "src" not in str(r.request.url)
        assert "location" not in r.headers
        for link in _links(r.text):
            assert key not in link and "src=" not in link, link
        assert r.history == []


def test_get_editor_ignores_a_src_query(served: Served) -> None:
    """The GET takes no source: a src= query (an old link, a hand-typed URL) renders the empty editor and
    compiles nothing."""
    good = json.dumps(to_json(_src()))
    h = served.get(f"/automations/middle/source?{urlencode({'src': good})}").text
    assert "rules to create" not in h and "Refused" not in _text(h)
    assert html.escape(good) not in h


def test_editor_post_needs_the_form_csrf(served: Served) -> None:
    good = json.dumps(to_json(_src()))
    assert _post_src(served, good, csrf="nope").status_code == 403
    assert _post_src(served, good, csrf="").status_code == 403
    c = served.http
    url = "http://ui.example/automations/middle/source"
    r = c.post(url, content=urlencode({"csrf": _csrf(served), "src": good}), headers={
        "host": "ui.example", SECRET_HEADER: served.secret, PRINCIPAL_HEADER: "ace", "origin": "https://evil.example",
        "content-type": "application/x-www-form-urlencoded"})
    assert r.status_code == 403 and r.json()["reason"] == "cross_origin"
    r2 = c.post(url, content="x" * (9 * 20000), headers={
        "host": "ui.example", SECRET_HEADER: served.secret, PRINCIPAL_HEADER: "ace", "origin": "https://ui.example",
        "content-type": "application/x-www-form-urlencoded"})
    assert r2.status_code == 413


# Referrer-Policy no-referrer: a browser's NATIVE form POST (the editor's preview, the plan page's "open it in the
# generic editor") carries `Origin: null`, even to its own origin. Measured in Chromium 148 behind the Caddy front
# door: Origin null + Sec-Fetch-Site same-origin, refused 403 cross_origin before this row set.
@pytest.mark.parametrize(("origin", "fetch_site", "status"), [
    ("null", "same-origin", 200),               # the browser's own form: accepted
    ("null", "same-site", 403),                 # another port / subdomain of this site: not this origin
    ("null", "cross-site", 403),                # a foreign page's form (Caddy rewrites its Origin to null)
    ("null", None, 403),                        # no Sec-Fetch-Site to vouch for the null
    ("https://evil.example", "same-origin", 403),  # a real foreign Origin is never overridden
    (None, None, 403),                          # neither header
    (None, "same-origin", 403),                 # Sec-Fetch-Site alone does not stand in for a missing Origin
])
def test_editor_post_null_origin_needs_sec_fetch_site_same_origin(served: Served, origin: str | None,
                                                                  fetch_site: str | None, status: int) -> None:
    headers = {"host": "ui.example", SECRET_HEADER: served.secret, PRINCIPAL_HEADER: "ace",
               "content-type": "application/x-www-form-urlencoded"}
    if origin is not None:
        headers["origin"] = origin
    if fetch_site is not None:
        headers["sec-fetch-site"] = fetch_site
    good = json.dumps(to_json(_src()))
    r = _post_src(served, good, headers=headers)
    assert r.status_code == status, r.text
    if status == 403:
        assert r.json()["reason"] == "cross_origin"
    else:
        assert "Refused · CAPACITY" in _text(r.text)  # the preview ran (offline: no free counts, said in words)


@pytest.mark.parametrize("path", ["/automations/middle/source", f"/program/middle/{DIMMER}",
                                  f"/program/middle/{DIMMER}/plan?g=82&b1_short_release=toggle",
                                  "/automations?bridge=middle"])
def test_no_rendered_link_carries_source(served: Served, path: str) -> None:
    """Every href / form action on the editor, programmer, plan and programs pages: no src= at all. The plan
    page's "open in the generic editor" is a POST form whose hidden src is the canonical re-serialised source."""
    h = served.get(path).text
    for link in _links(h):
        assert "src=" not in link, (path, link)
    for form in re.findall(r"<form\b[^>]*>.*?</form>", h, re.S):  # a source field only ever rides a POST body
        if 'name="src"' in form:
            assert re.match(r'<form\b[^>]*\bmethod="post"', form), (path, form[:120])
    if path.endswith("/plan?g=82&b1_short_release=toggle"):
        m = re.search(r'<form class="hint" method="post" action="/automations/middle/source">.*?'
                      r'name="src" value="([^"]+)"', h, re.S)
        assert m, "the plan page's editor link is a POST form"
        src = html.unescape(m.group(1))
        assert src == json.dumps(to_json(from_json(json.loads(src))), indent=1)  # canonical
        t = _text(_post_src(served, src).text)
        assert "Refused · CAPACITY" in t and "Not a valid automation" not in t  # compiled (offline: no free counts)


@pytest.mark.parametrize("form", ["json-escaped", "pct2f", "u002f"])
def test_bridge_key_stripped_in_escaped_forms(served: Served, form: str) -> None:
    """`\\/api\\/<key>\\/` (JSON-escaped), `%2Fapi%2F<key>%2F` and `\\u002f` are decoded before
    the scan, by both guards."""
    from hue_bridge_ui.web.app import _redact_keys
    user = "ace_hue_user_1"
    if form == "json-escaped":
        pasted = _raw(f"http://bridge/api/{user}/groups/82/action").replace("/", "\\/")
    elif form == "pct2f":
        pasted = _raw(f"http://bridge%2Fapi%2F{user}%2Fgroups%2F82%2Faction")
    else:
        pasted = _raw(f"http://bridge/api/{user}/groups/82/action").replace("/", "\\u002f")
    assert f"/api/{user}" not in pasted and json.loads(pasted)  # the raw text hides the key from a naive scan
    h = _post_src(served, pasted).text
    assert user not in h and "contained a bridge key" in _text(h)
    sent, hit = _redact_keys(pasted)
    assert hit and user not in sent
    import shutil
    node = shutil.which("node")
    if node is not None:
        js_sent = _js_redact(node, pasted)
        assert user not in js_sent and "/api/<key>" in js_sent


@pytest.mark.parametrize("addr", ["/api/config", "/api/0/config", "/api/", "/api/capabilities",
                                  "/api/<key>/groups/1"])
def test_unauthenticated_addresses_not_redacted(addr: str) -> None:
    """`/api/config`, `/api/0/config` and other non-key segments are left alone, in Python and in node."""
    from hue_bridge_ui.web.app import _redact_keys
    text = f"see {addr} here"
    assert _redact_keys(text) == (text, False)
    import shutil
    node = shutil.which("node")
    if node is not None:
        assert _js_redact(node, text) == text


def test_key_allowlist_is_the_pattern() -> None:
    """The allowlist constant and the regex name the same segments (one source for the reviewer to read)."""
    from hue_bridge_ui.web.app import BRIDGE_KEY_ALLOW, BRIDGE_KEY_CLASSES, BRIDGE_KEY_PLACEHOLDERS, BRIDGE_KEY_RE
    groups = [tuple(g.split("|")) for g in re.findall(r"\(\?:([^()]*)\)", BRIDGE_KEY_RE) if "[" not in g]
    assert groups[0] == BRIDGE_KEY_PLACEHOLDERS and groups[1:] == [BRIDGE_KEY_CLASSES] * 2
    assert BRIDGE_KEY_ALLOW == BRIDGE_KEY_PLACEHOLDERS + BRIDGE_KEY_CLASSES


def test_eleven_step_cycle_round_trips_and_is_refused(served: Served) -> None:
    """Every existing cycle entry is rendered (11 selects for 11 steps), so re-submitting
    the draft keeps all 11; validation still refuses it in plain words."""
    steps = [("Vh9GeuR33CAMZEyf", "6UarNHAiGKe84tIT")[i % 2] for i in range(11)]  # two real room-82 scenes
    q = urlencode({"g": "82", "b1_short_release": "cycle", "b1_short_release_c": steps}, doseq=True)
    h = served.get(f"/program/middle/{DIMMER}?{q}").text
    sels = re.findall(r'<select name="b1_short_release_c">(.*?)</select>', h, re.S)
    assert len(sels) == 11
    chosen = [m.group(1) for s in sels for m in [re.search(r'<option value="([^"]*)" selected', s)] if m]
    assert chosen == steps  # the re-submitted form carries all 11, in order
    assert "a cycle needs 2 to 10 scenes (has 11)" in _text(h)


def test_double_install_is_refused(r: R) -> None:  # noqa: F811
    """Server side: a second install of the same program refuses already_installed."""
    from hue_bridge_ui.writer.errors import WriteRefused
    pc = _pc(r)
    view = pc.view(DEV_BRIDGE)
    d = plan_digest(pc.compile(_src(), view), view)
    rec = pc.install(DEV_BRIDGE, _src(), d, "ace", ack_conflicts=pc.conflicts(_src(), view))
    n = len(r.rb.writes)
    with pytest.raises(WriteRefused) as e:
        pc.install(DEV_BRIDGE, _src(), d, "ace", ack_conflicts=pc.conflicts(_src(), view))
    assert e.value.reason == "already_installed" and len(r.rb.writes) == n
    pc.uninstall(DEV_BRIDGE, rec.receipt_id, "ace")
    js = (Path(__file__).parents[2] / "hue_bridge_ui/web/static/app.js").read_text(encoding="utf-8")
    assert "if (installing) return;" in js and "btn.disabled = true" in js


def test_oversized_cycle_is_refused_not_truncated() -> None:
    """11 scenes stay 11 and the 2..10 check refuses; never a silent 10-step cycle."""
    f = _f(g="82", b1_short_release="cycle", b1_short_release_c=[f"s{i}" for i in range(1, 12)])
    assert len(f.cyc["b1_short_release"]) == 11
    assert prog.switch_automation(DEV_BRIDGE, DIMMER, "D", DIMMER, None, prog.slots("dimmer"), f) is None
    assert any("2 to 10 scenes (has 11)" in e for e in f.errors), f.errors


def test_describe_rule_strips_bridge_credentials() -> None:
    """Another app's authenticated address never puts its key on a page."""
    key = "0123456789abcdef"
    out = prog.describe_rule({"conditions": [{"address": f"/api/{key}/sensors/5/state/buttonevent",
                                              "operator": "eq", "value": "1002"}],
                              "actions": [{"address": f"/api/{key}/groups/1/action", "body": {"on": True}},
                                          {"address": f"/api/{key}/lights/3/state", "body": {"alert": "select"}}]},
                             {"g1": "Bedroom"})
    assert key not in out and out == "button 1 tap → Bedroom: on; light 3: alert"


def test_scene_from_another_room_is_refused(served: Served) -> None:
    """A scene that shares no light with the target room (kept after a room change) is
    refused in words for a recall, a cycle step and the motion scene."""
    from hue_bridge_ui.web.model import build_house  # noqa: F401
    house_scene, other = "Vh9GeuR33CAMZEyf", "83"  # group 82's scene (light 8); group 83 = Hall Closet
    for path, q in [(f"/program/middle/{DIMMER}/plan", {"g": other, "b1_short_release": "scene",
                                                         "b1_short_release_s": house_scene}),
                    (f"/program/middle/{DIMMER}/plan", {"g": other, "b1_short_release": "cycle",
                                                         "b1_short_release_c": [house_scene, house_scene]}),
                    (f"/program/middle/{MOTION}/plan", {"g": other, "m": "scene", "m_s": house_scene})]:
        t = _text(served.get(f"{path}?{urlencode(q, doseq=True)}").text)
        assert "does not include any light in this room" in t, (q, t[:600])
    ok = _text(served.get(f"/program/middle/{DIMMER}/plan?" + urlencode(
        {"g": "82", "b1_short_release": "scene", "b1_short_release_s": house_scene})).text)
    assert "does not include any light in this room" not in ok


def test_wall_inputs_follow_the_configured_devicemode(served: Served) -> None:
    """An RDM004 set to singlerocker reports one input; the programmer draws one."""
    single = _text(served.get(f"/program/middle/{WALL2}").text)  # RDM004, devicemode singlerocker
    dual = _text(served.get("/program/front/74").text)  # RDM004, devicemode dualrocker
    assert "Input 2" not in single and "Switch" in single
    assert "Input 1" in dual and "Input 2" in dual


def test_summary_is_the_contract_words() -> None:
    f = _f(g="82", b1_short_release="scene", b1_short_release_s="sA", b1_short_release_t="10", b2_hold="up",
           ws="18:00", we="23:00")
    s = prog.switch_summary(prog.slots("dimmer"), f, "Closet", {"sA": "Read"}, False)
    assert "On · tap: Closet → Read, then off after 10 min" in s
    assert "Brighter · hold: Closet brighter while held; letting go stops" in s
    assert "between 18:00 and 23:00 by the bridge clock" in s


@pytest.mark.parametrize("code", ["FOREIGN_ADDRESS", "FOREIGN_SCENE", "SCHEDULE_OP", "RESOURCELINK_OP",
                                  "RECYCLE_TARGET", "CYCLE", "CYCLE_UNKNOWN", "CAPACITY", "ALLOWLIST", "NAME_LENGTH",
                                  "MISSING", "UNSUPPORTED", "RULE_LIMIT", "ID_POISONED", "LINK_FOREIGN", "LINK_CAP"])
def test_every_refusal_code_has_plain_words(code: str) -> None:
    from hue_bridge_ui.backend import Reason
    assert Reason(code)  # the list above is the backend's own enum
    assert prog.reason_words(code) != prog.reason_words("NOT_A_CODE")


def test_every_reason_code_is_covered() -> None:
    from hue_bridge_ui.backend import Reason
    assert {r.value for r in Reason} == set(prog._REASONS)


# =============================================================== ProgramControl over the writable RuleBridge
@dataclass
class _Cache:
    """StateView over the writer's own (tokenised) read: what the runtime cache holds."""

    r: R

    def full(self) -> dict[str, Any]:
        return self.r.w.reader.full()

    def bridge_ids(self) -> list[str]:
        return [DEV_BRIDGE]

    def items(self, bridge_id: str, cls: str) -> list[tuple[str, dict[str, Any]]]:
        return list((self.full().get(cls) or {}).items()) if bridge_id == DEV_BRIDGE else []

    def bridge_meta(self, bridge_id: str) -> Mapping[str, Any]:
        return {"name": "Middle Bridge", "ip": "127.0.0.1", "reachable": True,
                "capabilities": self.r.w.reader.capabilities()}

    def our_key_tokens(self, bridge_id: str) -> frozenset[str]:
        return frozenset({self.r.w.reader.our_token})

    def health(self) -> dict[str, Any]:
        return {}

    def state(self) -> dict[str, Any]:
        return {}


def _pc(r: R, *, enabled: bool = True) -> ProgramControl:  # noqa: F811
    return ProgramControl(_Cache(r), compile_fn=compile_automation, backend=r.be, install_enabled=enabled,
                          writable=frozenset({DEV_BRIDGE}))


def _src(sensor: str = DIMMER) -> Automation:
    return Automation("p3b", "P3B test", (Behavior(Button(sensor, 1), (SetGroup("82", on=True, bri=200),)),))


def test_install_gate_is_open_in_this_commit() -> None:
    assert INSTALL_GATE_OPEN is True  # opened in a reviewed commit once the install safety work merged


def test_gated_install_refuses_before_any_read_or_write(r: R) -> None:  # noqa: F811
    pc = _pc(r, enabled=False)
    n = len(r.rb.writes)
    from hue_bridge_ui.writer.errors import WriteRefused
    with pytest.raises(WriteRefused) as e:
        pc.install(DEV_BRIDGE, _src(), "x", "ace")
    assert e.value.reason == "install_gated" and len(r.rb.writes) == n


def test_install_uninstall_through_the_seam(r: R) -> None:  # noqa: F811
    pc = _pc(r)
    view = pc.view(DEV_BRIDGE)
    plan = pc.compile(_src(), view)
    rec = pc.install(DEV_BRIDGE, _src(), plan_digest(plan, view), "ace", ack_conflicts=pc.conflicts(_src(), view))
    assert [x.receipt_id for x in pc.installed(DEV_BRIDGE)] == [rec.receipt_id]
    assert r.ours_on_bridge()
    un = pc.uninstall(DEV_BRIDGE, rec.receipt_id, "apollo")  # a principal other than the owner may revert
    assert un.principal == "apollo" and r.be.principal == "ace"
    assert r.ours_on_bridge() == [] and pc.installed(DEV_BRIDGE) == []


def test_digest_binds_referenced_resource_identity(r: R) -> None:  # noqa: F811
    """The target group re-created under the same id (same ops, different resource)
    changes the digest, so install refuses plan_changed instead of writing against a resource Sam never saw."""
    from hue_bridge_ui.writer.errors import WriteRefused
    pc = _pc(r)
    view = pc.view(DEV_BRIDGE)
    digest = plan_digest(pc.compile(_src(), view), view)
    r.rb.dump["groups"]["82"]["name"] = "Recreated by another app"
    view2 = pc.view(DEV_BRIDGE)
    plan2 = pc.compile(_src(), view2)
    assert [o.body for o in plan2.ops] == [o.body for o in pc.compile(_src(), view).ops]  # ops identical
    assert plan_digest(plan2, view2) != digest
    # a member light replaced under the same id behind the same membership list
    r.rb.dump["groups"]["82"]["name"] = view.resources[(Class.groups, "82")].body["name"]
    assert plan_digest(pc.compile(_src(), pc.view(DEV_BRIDGE)), pc.view(DEV_BRIDGE)) == digest
    lid = str(r.rb.dump["groups"]["82"]["lights"][0])
    r.rb.dump["lights"][lid]["uniqueid"] = "00:17:88:01:ff:ff:ff:ff-0b"
    view3 = pc.view(DEV_BRIDGE)
    assert plan_digest(pc.compile(_src(), view3), view3) != digest
    n = len(r.rb.writes)
    with pytest.raises(WriteRefused) as e:
        pc.install(DEV_BRIDGE, _src(), digest, "ace")
    assert e.value.reason == "plan_changed" and len(r.rb.writes) == n and r.ours_on_bridge() == []


def test_install_refusals(r: R) -> None:  # noqa: F811
    from hue_bridge_ui.writer.errors import WriteRefused
    pc = _pc(r)
    view = pc.view(DEV_BRIDGE)
    plan = pc.compile(_src(), view)
    for args, reason in [((DEV_BRIDGE, _src(), "stale", "ace"), "plan_changed"),
                         ((DEV_BRIDGE, _src(), plan_digest(plan, view), "apollo"), "principal"),
                         ((OTHER_BRIDGE, _src(), plan_digest(plan, view), "ace"), "bridge_not_writable")]:
        with pytest.raises(WriteRefused) as e:
            pc.install(*args)
        assert e.value.reason == reason
    with pytest.raises(WriteRefused) as e2:
        pc.uninstall(DEV_BRIDGE, "rc_nope", "ace")
    assert e2.value.reason == "no_such_program"
    assert r.ours_on_bridge() == []


# =============================================================== HTTP: offline runtime (no writer)
DIMMER_FULL = {"g": "82", "b1_short_release": "on", "b1_short_release_p": "80", "b1_short_release_t": "5",
               "b2_hold": "up", "b3_hold": "down", "b4_short_release": "off", "ws": "18:00", "we": "23:00"}
FORMS: dict[str, tuple[str, dict[str, Any]]] = {
    "dimmer": ("/program/middle/60", DIMMER_FULL),
    "dimmer-cycle": ("/program/middle/60", {"g": "82", "b1_short_release": "cycle",
                                            "b1_short_release_c": ["Vh9GeuR33CAMZEyf", "6UarNHAiGKe84tIT"]}),
    "wall": ("/program/front/74", {"g": "81", "b1_press": "toggle", "b2_press": "off"}),
    "wall-single": ("/program/middle/22", {"b1_press": "toggle"}),
    "dial": ("/program/back/93", {"b1_short_release": "on", "ring": "10"}),
    "motion": ("/program/middle/3", {"m": "on", "m_p": "70", "dark": "1", "after": "5", "then": "dim"}),
    "pushbutton": ("/program/front/74", {"b1_press": "on"}),
}


@pytest.mark.parametrize("name", list(FORMS))
def test_programmer_and_plan_render_for_every_kind(served: Served, name: str) -> None:
    path, q = FORMS[name]
    qs = urlencode(q, doseq=True)
    for p in (path, f"{path}?{qs}", f"{path}/plan?{qs}"):
        resp = served.get(p)
        assert resp.status_code == 200, (p, resp.text[:300])
        assert "In plain words" in resp.text
    # offline: no /capabilities, no writer -> every plan is refused with words, never a 500
    plan = _text(served.get(f"{path}/plan?{qs}").text)
    assert "Not installable:" in plan or "Nothing to preview" in plan


def test_offline_plan_refusal_is_in_words_with_code(served: Served) -> None:
    t = _text(served.get(f"/program/middle/60/plan?{urlencode(DIMMER_FULL)}").text)
    assert "Refused · CAPACITY" in t
    assert "Not installable: the bridge is too full" in t
    assert "bridge reported no free count" in t  # the compiler's own detail, shown verbatim


def test_foreign_scene_refusal_reads_in_plain_words(served: Served) -> None:
    q = urlencode({"g": "82", "b1_short_release": "scene", "b1_short_release_s": "Vh9GeuR33CAMZEyf"})
    t = _text(served.get(f"/program/middle/60/plan?{q}").text)
    assert "Refused · " in t and "Not installable: " in t


def test_programmer_summary_and_echo(served: Served) -> None:
    h = served.get(f"/program/middle/60?{urlencode(DIMMER_FULL)}").text
    t = _text(h)
    assert "On · tap: Sam's Closet on at 80%, then off after 5 min" in t
    assert "Between 18:00" not in t and "between 18:00 and 23:00 by the bridge clock" in t
    assert re.search(r'<option value="on" selected>Turn on</option>', h)
    assert 'name="ws" value="18:00"' in h


def test_scene_picker_separates_ours_from_foreign(served: Served) -> None:
    h = served.get("/program/middle/60?g=82&b1_short_release=scene").text
    assert "Another app's (Hue Bridge UI cannot recall these)" in h


def test_foreign_rules_on_the_device_are_shown_read_only(served: Served) -> None:
    t = _text(served.get("/program/middle/24").text)  # Sam's Closet Switch: iConnectHue programs it
    assert "What runs on this device today" in t
    assert "XFDWS24Btn1002" in t and "read-only" in t
    assert re.search(r"(iConnectHue|other app) XFDWS24Btn1002", t)
    assert "button 1 tap" in t


def test_other_bridges_say_read_only_until_acceptance(served: Served) -> None:
    # `served` is the offline demo house: its refusal is DEMO_TEXT (a real read-only install's RO_TEXT:
    # tests/web/test_demo_house.py)
    for p in ("/program/front/26", "/program/back/93"):  # plain words
        t = served.get(p).text
        assert DEMO_TEXT in t and RO_TEXT not in t and "Phase " + "3" not in t and "only the Middle bridge" not in t, p
    t = served.get("/automations?bridge=backyard").text  # automations.html, same words
    assert DEMO_TEXT in t and "Phase " + "3" not in t


@pytest.mark.parametrize("path", ["/automations", "/automations?bridge=front", "/automations/middle/source",
                                  "/automations/front/source"])
def test_automation_pages_render(served: Served, path: str) -> None:
    assert served.get(path).status_code == 200


def test_generic_editor_compiles_and_refuses_in_words(served: Served) -> None:
    good = json.dumps(to_json(Automation("g", "Generic", (Behavior(Button(DIMMER, 1), (SetGroup("82", on=True),)),))))
    t = _text(_post_src(served, good).text)
    assert "Refused · CAPACITY" in t  # offline: no free counts, said in words
    bad = json.dumps({"version": 1, "id": "g", "name": "x", "programs": [], "bogus": 1})
    t2 = _text(_post_src(served, bad).text)
    assert "Not a valid automation: automation: unknown keys ['bogus']" in t2
    t3 = _text(_post_src(served, '{not json').text)
    assert "Not a valid automation" in t3
    sched = json.dumps(to_json(Automation("g", "G", (Behavior(Button(DIMMER, 1), (
        from_json({"version": 1, "id": "x", "name": "x", "programs": [{"kind": "behavior", "trigger": {
            "kind": "button", "sensor": DIMMER, "button": 1}, "actions": [{"kind": "raw", "address": "/schedules/1",
                                                                           "body": {"status": "enabled"}}]}]})
        .programs[0].actions[0],)),))))  # type: ignore[union-attr]
    t4 = _text(_post_src(served, sched).text)
    assert "Refused · SCHEDULE_OP" in t4 and "never authors schedules" in t4


def test_previewing_the_editors_own_example_is_an_in_page_error(served: Served) -> None:
    """The example's SENSOR_ID / GROUP_ID placeholders come back as the editor's in-page refusal, never a 500."""
    from hue_bridge_ui.web.app import _EXAMPLE
    resp = _post_src(served, json.dumps(_EXAMPLE, indent=1))
    t = _text(resp.text)
    assert resp.status_code == 200, t[:300]
    assert "Refused · MISSING" in t and "program 1: bad decimal id 'SENSOR_ID'" in t and "rules to create" not in t


_PH = "PLACEHOLDER_ID"


@pytest.mark.parametrize("auto", [
    Automation("p", "P", (Behavior(Button(DIMMER, 1), (SetGroup(_PH, on=True),)),)),  # the example's GROUP_ID
    Automation("p", "P", (Behavior(Button(_PH, 1, Gesture.hold), (SetGroup("82", on=True),)),)),
    Automation("p", "P", (Behavior(Rotary(_PH), (SetGroup("82", on=True),)),)),
    Automation("p", "P", (Behavior(Presence(_PH), (SetGroup("82", on=True),)),)),
    Automation("p", "P", (Behavior(Dark(_PH), (SetGroup("82", on=True),)),)),
    Automation("p", "P", (Behavior(GroupPower(_PH), (SetGroup("82", on=True),)),)),
    Automation("p", "P", (Behavior(Button(DIMMER, 1), (SetGroup("82", on=True),), (GroupIs(_PH, True),)),)),
    Automation("p", "P", (Behavior(Button(DIMMER, 1), (SetGroup("82", on=True),)),), (DarkIs(_PH, True),)),
    Automation("p", "P", (Behavior(Button(DIMMER, 1), (RecallScene(_PH, "abcdefghijklmno"),)),)),
    Automation("p", "P", (Behavior(Button(DIMMER, 1), (RecallScene("82", _PH),)),)),
    Automation("p", "P", (Behavior(Button(DIMMER, 1), (SetLight(_PH, on=True),)),)),
    Automation("p", "P", (Behavior(Button(DIMMER, 1), (Toggle(_PH),)),)),
    Automation("p", "P", (Behavior(Button(DIMMER, 1), (StepGroup(_PH, bri_inc=10),)),)),
    Automation("p", "P", (Behavior(Button(DIMMER, 1), (EnableSensor(_PH, True),)),)),
], ids=["set_group", "button_hold", "rotary", "presence", "dark", "group_power", "group_is", "dark_is",
        "recall_group", "recall_scene", "set_light", "toggle", "step_group", "enable_sensor"])
def test_a_placeholder_id_anywhere_is_refused_in_page(served: Served, auto: Automation) -> None:
    """Every id kind with an id no bridge has: the editor's refusal (200, the id named), never a 500."""
    resp = _post_src(served, json.dumps(to_json(auto)))
    t = _text(resp.text)
    assert resp.status_code == 200, t[:300]
    assert ("Refused · " in t or "Not a valid automation" in t) and _PH in t.split("Compile and preview", 1)[1], t


@pytest.mark.parametrize("path", ["/program/middle/9999/plan", "/automations/nowhere/source",
                                  "/automations/middle/receipt/rc_nope"])
def test_programmer_404s(served: Served, path: str) -> None:
    assert served.get(path).status_code == 404


def test_offline_has_no_program_write_route(served: Served) -> None:
    c = served.http
    url = f"http://ui.example/api/write/program/{OFFLINE_BRIDGE}/install"
    r = c.post(url, headers={"host": "ui.example", SECRET_HEADER: served.secret, PRINCIPAL_HEADER: "ace"}, json={})
    assert r.status_code == 405


def test_bridge_names_stay_inert_in_programmer(tmp_path: Path) -> None:
    from tests.web.test_web import XSS
    for s in serve_offline(tmp_path, poison=True):
        h = s.get(f"/program/EC5EEDFFFEAF55DC/60?{urlencode(DIMMER_FULL)}").text
        assert "<script>alert(1)</script>" not in h and "{{ 7*7 }}" in html.unescape(h)
        h2 = s.get(f"/program/EC5EEDFFFEAF55DC/60/plan?{urlencode(DIMMER_FULL)}").text
        assert "<script>alert(1)</script>" not in h2
        assert XSS


# =============================================================== HTTP: the full flow over the writable fake
def _web(r: R, *, enabled: bool = True) -> tuple[TestClient, dict[str, str]]:  # noqa: F811
    cache = _Cache(r)
    app = create_app(cache, secret=SECRET.encode(), principals=frozenset({"ace", "apollo"}),
                     allowed_hosts=frozenset({"ui.example"}), control=DirectControl({DEV_BRIDGE: r.w}, principal="ace"),
                     programs=_pc(r, enabled=enabled))
    c = TestClient(app, base_url="https://ui.example", raise_server_exceptions=False)
    h = {SECRET_HEADER: SECRET, PRINCIPAL_HEADER: "ace"}
    tok = c.get("/api/csrf", headers=h).json()["csrf"]
    return c, {**h, "origin": "https://ui.example", CSRF_HEADER: tok}


def _plan_form(c: TestClient, h: dict[str, str], q: Mapping[str, Any]) -> tuple[str, dict[str, Any], str]:
    page = c.get(f"/program/middle/{DIMMER}/plan?{urlencode(q, doseq=True)}", headers=h).text
    digest = re.search(r'data-digest="([0-9a-f]{16})"', page)
    src = re.search(r'name="source" value="([^"]+)"', page)
    assert digest and src, _text(page)[:800]
    return page, json.loads(html.unescape(src.group(1))), digest.group(1)


def test_ui_flow_preview_install_receipt_uninstall(r: R) -> None:  # noqa: F811
    c, h = _web(r)
    before = r.structure()
    page, src, digest = _plan_form(c, h, DIMMER_FULL)
    t = _text(page)
    assert "7 rules to create" in t and "1 memory sensor" in t and "Hue Bridge UI · new" in t
    m = re.search(r"(\d+) rules free after \(now (\d+)\)", t)
    assert m and int(m.group(2)) - int(m.group(1)) == 7
    assert "Install 9 resources" in t and " disabled" not in re.search(r"<button type=\"submit\" class=\"pbtn pri\"[^>]*>",
                                                                       page).group(0)  # type: ignore[union-attr]
    url = f"/api/write/program/{DEV_BRIDGE}/install"
    ack = re.search(r'name="ack" value="([0-9,]+)"', page)
    assert ack, "the plan shows the conflict tick for this dimmer (foreign rules on buttons 1-4)"
    resp = c.post(url, json={"source": src, "digest": digest, "ack_conflicts": ack.group(1).split(",")}, headers=h)
    assert resp.status_code == 200, resp.text
    rec = resp.json()["receipt"]
    created = [o for o in rec["ops"] if o["kind"] == "create"]
    assert len(created) == 9 and all(o["outcome"] == "ok" for o in created)  # 7 rules, 1 sensor, the bundle
    rules = {i: b for i, b in r.rb.dump["rules"].items() if tag_of(Resource(Class.rules, i, b))}
    assert len(rules) == 7 and all(b["owner"] for b in rules.values())
    # receipt page + the device's own programmer list it; "Programs" lists it
    rp = _text(c.get(f"/automations/middle/receipt/{rec['receipt_id']}", headers=h).text)
    assert rec["receipt_id"] in rp and "create · ok" in rp and "Uninstall this program" in rp
    assert rec["receipt_id"][3:9] in _text(c.get(f"/program/middle/{DIMMER}", headers=h).text)
    assert "Mid Closet Dimmer" in _text(c.get("/automations?bridge=middle", headers=h).text)
    # the installed rules now show as Hue Bridge UI-owned on the device
    assert "Hue Bridge UI Mid Closet Dimmer r0" in _text(c.get(f"/program/middle/{DIMMER}", headers=h).text)
    url = f"/api/write/program/{DEV_BRIDGE}/uninstall/{rec['receipt_id']}"
    un = c.post(url, headers=h)
    assert un.status_code == 200, un.text
    assert un.json()["receipt"]["source_snapshot"]["reverts"] == rec["receipt_id"]
    assert r.ours_on_bridge() == [] and r.structure() == before


def test_install_route_refusals(r: R) -> None:  # noqa: F811
    c, h = _web(r)
    _, src, digest = _plan_form(c, h, DIMMER_FULL)
    url = f"/api/write/program/{DEV_BRIDGE}/install"
    n = len(r.rb.writes)
    cases = [
        ({"source": src, "digest": "0" * 16}, h, 409, "plan_changed"),
        ({"source": src, "digest": digest, "extra": 1}, h, 400, "body_keys"),
        ({"source": {"version": 1}, "digest": digest}, h, 400, "source"),
        ({"source": src, "digest": digest}, {**h, PRINCIPAL_HEADER: "apollo"}, 403, "principal"),
        ({"source": src, "digest": digest}, {k: v for k, v in h.items() if k != CSRF_HEADER}, 403, "csrf"),
        ({"source": src, "digest": digest}, {**h, "origin": "https://evil.example"}, 403, "cross_origin"),
    ]
    for body, hh, status, reason in cases:
        resp = c.post(url, json=body, headers=hh)
        assert resp.status_code == status and resp.json()["reason"] == reason, (reason, resp.text)
    url = f"/api/write/program/{OTHER_BRIDGE}/install"
    other = c.post(url, json={"source": src, "digest": digest}, headers=h)
    assert other.status_code == 403 and other.json()["reason"] == "bridge_not_writable"
    assert len(r.rb.writes) == n and r.ours_on_bridge() == []


def test_install_route_refuses_while_gated(r: R) -> None:  # noqa: F811
    c, h = _web(r, enabled=False)
    page, src, digest = _plan_form(c, h, DIMMER_FULL)
    assert "Installing is switched off" in _text(page)
    assert re.search(r'<button type="submit" class="pbtn pri" disabled>', page)
    n = len(r.rb.writes)
    url = f"/api/write/program/{DEV_BRIDGE}/install"
    resp = c.post(url, json={"source": src, "digest": digest}, headers=h)
    assert resp.status_code == 403 and resp.json()["reason"] == "install_gated"
    assert len(r.rb.writes) == n and r.ours_on_bridge() == []


def test_compile_refusal_on_install_is_in_words(r: R) -> None:  # noqa: F811
    c, h = _web(r)
    src = to_json(Automation("p3b", "P3B", (Behavior(Button(DIMMER, 1), (RecallScene("82", "Vh9GeuR33CAMZEyf"),)),)))
    url = f"/api/write/program/{DEV_BRIDGE}/install"
    resp = c.post(url, json={"source": src, "digest": "x" * 16}, headers=h)
    assert resp.status_code == 422 and resp.json()["code"] == "FOREIGN_SCENE"
    assert "another app made" in resp.json()["reason"]


def test_runtime_wires_programs_from_the_gate(tmp_path: Path) -> None:
    for s in serve_offline(tmp_path, poison=False):
        pc = s.rt.programs()
        assert pc.install_enabled is INSTALL_GATE_OPEN and pc.writable() == frozenset()
