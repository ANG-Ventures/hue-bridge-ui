"""Web layer: every route on a real socket from the --offline fixture runtime ."""

from __future__ import annotations

import json
import re
import secrets
import socket
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn
from fastapi.routing import APIRoute

from hue_bridge_ui.config import load
from hue_bridge_ui.runtime import Runtime, build_app
from hue_bridge_ui.web.app import CSP, PRINCIPAL_HEADER, SECRET_HEADER
from tests._fixtures import FIXTURES, HOUSE_ENV

BRIDGES = ("EC5EEDFFFEB09B94", "EC5EEDFFFE1475F8", "EC5EEDFFFE1D90AC", "EC5EEDFFFEAF55DC")
ROUTES = ["/", "/capacity", "/health", "/api/state", "/static/style.css",
          *[f"/bridge/{b}/advanced" for b in BRIDGES]]  # DESIGN.md routes: tests/web/test_ui_shell.py
XSS = "{{ 7*7 }}<script>alert(1)</script><b x-data=\"{p:1}\" @click=\"p()\">x</b>"


@dataclass
class Served:
    rt: Runtime
    sock: Path
    secret: str
    http: httpx.Client
    servers: list[Any]

    def get(self, path: str, *, principal: str | None = "ace", secret: str | None = None,
            host: str = "ui.example", **headers: str) -> httpx.Response:
        h = {"host": host, **headers}
        if principal is not None:
            h[PRINCIPAL_HEADER] = principal
        s = self.secret if secret is None else secret
        if s:
            h[SECRET_HEADER] = s
        return self.http.get(f"http://ui.example{path}", headers=h)


def _offline_root(tmp: Path, poison: bool) -> Path:
    root = tmp / "fx"
    for d in FIXTURES.iterdir():
        dump = json.loads((d / "v1_full.json").read_text())
        if poison and dump["config"]["bridgeid"] == "EC5EEDFFFEAF55DC":
            dump["config"]["name"] = XSS[:40]
            dump["lights"]["8"]["name"] = XSS
            dump["groups"]["82"]["name"] = XSS
            next(iter(dump["rules"].values()))["name"] = XSS
            next(iter(dump["scenes"].values()))["name"] = XSS
        (root / d.name).mkdir(parents=True)
        (root / d.name / "v1_full.json").write_text(json.dumps(dump))
    return root


@pytest.fixture
def served(tmp_path: Path) -> Iterator[Served]:
    """The runtime over the 10-19 fixtures with XSS planted in Middle's bridge/light/group/rule/scene
    names (Middle's slug therefore falls back to its bridge id)."""
    yield from serve_offline(tmp_path, poison=True)


def serve_offline(tmp_path: Path, *, poison: bool) -> Iterator[Served]:
    secret = secrets.token_urlsafe(32)
    (tmp_path / "secret").write_text(secret + "\n")
    sock = tmp_path / "run" / "hue_bridge_ui.sock"
    env = {"HUE_BRIDGE_UI_SECRET_FILE": str(tmp_path / "secret"), "HUE_BRIDGE_UI_SOCKET": str(sock),
           "HUE_BRIDGE_UI_DB": str(tmp_path / "state.db")}
    settings = load({**HOUSE_ENV, **env}, offline=_offline_root(tmp_path, poison=poison))
    with Runtime(settings) as rt:
        rt.start_offline(settings.offline)  # type: ignore[arg-type]
        sock.parent.mkdir()
        server = uvicorn.Server(uvicorn.Config(build_app(rt), uds=str(sock), log_level="warning"))
        t = threading.Thread(target=server.run, daemon=True)
        t.start()
        for _ in range(200):
            if server.started:
                break
            time.sleep(0.02)
        assert server.started
        http = httpx.Client(transport=httpx.HTTPTransport(uds=str(sock)), timeout=10)
        try:
            yield Served(rt, sock, secret, http, list(server.servers))
        finally:
            http.close()
            server.should_exit = True
            t.join(5)


# ---------------------------------------------------------------- routes

@pytest.mark.parametrize("path", ROUTES)
def test_every_route_renders_on_the_socket(served: Served, path: str) -> None:
    r = served.get(path)
    assert r.status_code == 200, (path, r.text[:300])
    if r.headers["content-type"].startswith("text/html"):
        # HTML pages add exactly the sha256 of their one generated <style> block (see csp_for)
        assert re.fullmatch(re.escape(CSP).replace(re.escape("style-src 'self'"),
                                                   r"style-src 'self' 'sha256-[A-Za-z0-9+/]{43}='"),
                            r.headers["content-security-policy"]), r.headers["content-security-policy"]
    else:
        assert r.headers["content-security-policy"] == CSP
    assert r.headers["x-content-type-options"] == "nosniff"


def test_route_table_has_no_mutating_method(served: Served) -> None:
    app = build_app(served.rt)
    methods = set()
    for route in app.routes:
        ms = set(getattr(route, "methods", None) or ())
        if getattr(route, "path", "") == "/automations/{bridge}/source":
            ms -= {"POST"}  # the generic editor's compile/preview (writes nothing)
        methods |= ms
    assert methods <= {"GET", "HEAD"}, methods
    assert any(isinstance(r, APIRoute) for r in app.routes)


@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE", "PATCH"])
def test_mutating_verbs_refused(served: Served, method: str) -> None:
    r = served.http.request(method, "http://ui.example/", headers={
        "host": "ui.example", SECRET_HEADER: served.secret, PRINCIPAL_HEADER: "ace"})
    assert r.status_code == 405


def test_pages_have_content(served: Served) -> None:
    home = served.get("/?f=all").text
    assert home.count('<article class="tile') == 59  # 28 rooms + 31 zones across 4 bridges
    b = served.get("/devices?bridge=front").text
    assert b.count('class="drow') > 20
    adv = served.get("/bridge/EC5EEDFFFE1D90AC/advanced").text
    for cls in ("rules", "sensors", "schedules", "resourcelinks"):
        assert f"<h2>{cls} (" in adv
    assert "own-foreign" in adv and "own-shared_unowned" in adv  # ZLL sensors are shared_unowned
    # Back carries 16 home-assistant rules + 221 iConnectHue rules: all foreign; no receipts in the fixture
    assert "own-ours\" title" not in adv


def test_advanced_badge_matches_core_ownership(served: Served) -> None:
    from hue_bridge_ui.core.address import Class, Resource
    from hue_bridge_ui.core.ownership import OwnershipContext, ownership
    from hue_bridge_ui.web.app import _NoReceipts

    bid = "EC5EEDFFFEAF55DC"
    adv = served.get(f"/bridge/{bid}/advanced").text
    ctx = OwnershipContext(our_key_tokens=served.rt.our_key_tokens(bid), receipts=_NoReceipts(), bridge_id=bid)
    want: dict[str, int] = {}
    for cls in ("rules", "sensors", "schedules", "resourcelinks"):
        for rid, body in served.rt.items(bid, cls):
            o = ownership(Resource(Class(cls), rid, body), ctx).value
            want[o] = want.get(o, 0) + 1
    for o, n in want.items():
        assert adv.count(f'<span class="badge own-{o}" title=') == n, o


def test_capacity_offline_invents_nothing(served: Served) -> None:
    t = served.get("/capacity").text
    assert "not read" in t and t.count("? / ?") == 20  # 5 classes x 4 bridges, no number invented
    assert "reserve 5 · usable by Hue Bridge UI ?" in t  # rules reserve floor shown


def test_capacity_live_numbers_and_reserve(served: Served) -> None:
    m = served.rt.cache.meta["EC5EEDFFFE1475F8"]
    m.capabilities = {"rules": {"total": 250, "available": 13}, "scenes": {"total": 200, "available": 3}}
    t = served.get("/capacity").text
    assert "available 13 · reserve 5 · usable by Hue Bridge UI 8" in t  # the capacity line
    assert "237 / 250" in t
    assert 'class="meter under"' in t and "under the reserve floor" in t  # scenes 3 < reserve 5


def test_health_and_state_json(served: Served) -> None:
    h = served.get("/health").json()
    assert h["mode"] == "offline" and set(h["bridges"]) == set(BRIDGES)
    for b in h["bridges"].values():
        assert b["reachable"] is True and b["sse"]["state"] == "offline" and b["apiversion"] == "1.78.0"
        assert b["cache_age_s"] is not None and b["last_poll_age_s"] is not None
    s = served.get("/api/state").json()
    light = s["bridges"]["EC5EEDFFFEAF55DC"]["lights"]["8"]
    assert light["bri"] == 254 and light["via"] == "poll"


# ---------------------------------------------------------------- escaping / CSP

@pytest.mark.parametrize("path", ["/", "/?f=all", "/room/EC5EEDFFFEAF55DC/82", "/devices?bridge=EC5EEDFFFEAF55DC",
                                  "/devices/EC5EEDFFFEAF55DC/light/8", "/scenes?room=EC5EEDFFFEAF55DC/82",
                                  "/capacity", "/bridge/EC5EEDFFFEAF55DC/advanced"])
def test_bridge_names_render_inert(served: Served, path: str) -> None:
    t = served.get(path).text
    assert "<script>alert" not in t and t.count("<script") == 1  # the one static app.js only
    assert "&lt;script&gt;" in t
    assert "x-data=\"" not in t and "@click=\"" not in t  # quotes escaped: no live Alpine attribute
    assert "{{" in t and "49" not in t.split("{{", 1)[1][:12]  # Jinja did not evaluate it
    assert "hx-" not in t and "x-data" not in t.replace("x-data=&#34;", "").replace("x-data=&quot;", "")


def test_csp_allows_only_the_static_script(served: Served) -> None:
    """Hue Bridge UI ships one static /static/app.js: script-src 'self' (no inline, no eval), and
    every page carries exactly that one <script src> and no inline script body. Its URL carries the
    content hash."""
    assert "script-src 'self'" in CSP and "default-src 'none'" in CSP and "unsafe" not in CSP
    for path in ("/", "/room/EC5EEDFFFEAF55DC/82", "/scenes/new?room=EC5EEDFFFEAF55DC/82&mode=palette"):
        t = served.get(path).text
        tags = re.findall(r"<script\b[^>]*>", t)
        assert len(tags) == 1 and re.fullmatch(r'<script src="/static/app\.js\?v=[0-9a-f]{16}" defer>', tags[0]), path
        assert f"{tags[0]}</script>" in t


# ---------------------------------------------------------------- frontdoor auth

@pytest.mark.parametrize("secret", ["", "wrong-secret-wrong-secret-wrong"])
def test_missing_or_wrong_secret_is_401(served: Served, secret: str) -> None:
    for path in ("/", "/health", "/api/state"):
        r = served.get(path, secret=secret) if secret else served.http.get(
            f"http://ui.example{path}", headers={"host": "ui.example", PRINCIPAL_HEADER: "ace"})
        assert r.status_code == 401, path
        assert r.headers["content-security-policy"] == CSP


def test_principal_only_from_caddy_header(served: Served) -> None:
    # valid secret, Caddy says ace, client forges X-Principal / X-Forwarded-User: app uses Caddy's
    r = served.get("/", principal="ace", **{"X-Principal": "mallory", "X-Forwarded-User": "mallory"})
    assert r.status_code == 200
    assert "Demo house" in r.text and "mallory" not in r.text  # offline: the header says "Demo house", no principal
    # the client-supplied header alone (no Caddy header) authenticates nobody
    r2 = served.get("/", principal=None, **{"X-Principal": "ace", "X-Forwarded-User": "ace"})
    assert r2.status_code == 401
    # an unknown principal from Caddy is refused
    assert served.get("/", principal="mallory").status_code == 401


def test_host_header_allowlist(served: Served) -> None:
    assert served.get("/", host="evil.example").status_code == 400
    assert served.get("/", host="127.0.0.1").status_code == 400
    assert served.get("/", host="ui.example:443").status_code == 200


def test_unix_socket_listener_for_tests(served: Served) -> None:
    import os
    import stat
    assert stat.S_ISSOCK(os.stat(served.sock).st_mode)
    # the uvicorn server bound exactly one socket and it is AF_UNIX (HUE_BRIDGE_UI_SOCKET, tests only)
    fams = {sk.family for srv in served.servers for sk in srv.sockets}
    assert fams == {socket.AF_UNIX}, fams


# ---------------------------------------------------------------- listener

@pytest.mark.parametrize("v", ["192.0.2.18:8791", "0.0.0.0:8791", "[::]:8791", "ui.example:8791",
                               "10.0.0.1:8791", "127.0.0.1", "127.0.0.1:0x1f", "unix:"])
def test_listen_refuses_non_loopback_tcp(v: str) -> None:
    from hue_bridge_ui.config import ConfigError, parse_listen
    with pytest.raises(ConfigError):
        parse_listen(v)


def test_listen_parses_loopback_and_unix(tmp_path: Path) -> None:
    from hue_bridge_ui.config import DEFAULT_PORT, Listen, parse_listen
    assert DEFAULT_PORT == 8791
    assert parse_listen("127.0.0.1:8791") == Listen(host="127.0.0.1", port=8791)
    assert parse_listen("[::1]:8791") == Listen(host="::1", port=8791)
    assert parse_listen(f"unix:{tmp_path}/s.sock") == Listen(unix=tmp_path / "s.sock")
    # 0.0.0.0 only inside the container netns (compose publishes it on 127.0.0.1 only; test_deploy)
    assert parse_listen("0.0.0.0:8791", in_container=True) == Listen(host="0.0.0.0", port=8791)
    with pytest.raises(Exception):
        parse_listen("192.0.2.18:8791", in_container=True)


def test_load_listen_precedence(tmp_path: Path) -> None:
    from hue_bridge_ui.config import Listen
    base = {"HUE_BRIDGE_UI_DB": str(tmp_path / "d.db")}
    assert load({**base, "HUE_BRIDGE_UI_LISTEN": "127.0.0.1:8791", "HUE_BRIDGE_UI_SOCKET": "/x.sock"},
                offline=FIXTURES).listen == Listen(host="127.0.0.1", port=8791)
    assert load({**base, "HUE_BRIDGE_UI_SOCKET": str(tmp_path / "x.sock")}, offline=FIXTURES).listen == \
        Listen(unix=tmp_path / "x.sock")
    from hue_bridge_ui.config import ConfigError
    with pytest.raises(ConfigError):
        load({**base, "HUE_BRIDGE_UI_LISTEN": "0.0.0.0:8791"}, offline=FIXTURES)  # no HUE_BRIDGE_UI_CONTAINER=1


def test_tcp_listener_binds_loopback_only(tmp_path: Path) -> None:
    from hue_bridge_ui.runtime import bind_listener
    from tests.web.test_entrypoint import free_port
    settings = load({**HOUSE_ENV, "HUE_BRIDGE_UI_DB": str(tmp_path / "d.db"), "HUE_BRIDGE_UI_LISTEN": f"127.0.0.1:{free_port()}"},
                    offline=FIXTURES)
    with Runtime(settings) as rt:
        s = bind_listener(rt)
    try:
        assert s.family == socket.AF_INET and s.type == socket.SOCK_STREAM
        assert s.getsockname()[0] == "127.0.0.1"
    finally:
        s.close()


def test_runtime_refuses_without_secret(tmp_path: Path) -> None:
    from hue_bridge_ui.config import ConfigError
    settings = load({**HOUSE_ENV, "HUE_BRIDGE_UI_DB": str(tmp_path / "d.db")}, offline=FIXTURES)
    with Runtime(settings) as rt:
        rt.start_offline(FIXTURES)
        with pytest.raises(ConfigError):
            build_app(rt)


def test_offline_apiversion_mismatch_refuses(tmp_path: Path) -> None:
    from hue_bridge_ui.bridge.poll import ApiVersionError
    root = _offline_root(tmp_path, poison=False)
    p = root / "192.0.2.93" / "v1_full.json"
    d: dict[str, Any] = json.loads(p.read_text())
    d["config"]["apiversion"] = "2.0.0"  # outside the default pin (1.x at or above 1.78.0)
    p.write_text(json.dumps(d))
    with Runtime(load({**HOUSE_ENV, "HUE_BRIDGE_UI_DB": str(tmp_path / "d.db")}, offline=root)) as rt, \
            pytest.raises(ApiVersionError):
        rt.start_offline(root)


def test_offline_pages_do_not_open_the_event_stream(served: Served) -> None:
    """Offline there is no /api/events (404): the page must not advertise it, or app.js logs a
    console error on every load (found by a DOM probe)."""
    assert served.get("/api/events").status_code == 404
    for path in ("/", "/room/EC5EEDFFFEAF55DC/82"):
        t = served.get(path).text
        assert "data-events=" not in t and "data-csrf-url=" not in t, path
