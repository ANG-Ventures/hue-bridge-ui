"""Add-on mode (`HUE_BRIDGE_UI_INGRESS=1`, Home Assistant ingress) on the demo house.

HA serves the panel under `/api/hassio_ingress/<token>/`; the Supervisor strips that prefix before proxying, sends
it in `X-Ingress-Path` and signs the user in with `X-Remote-User-Id`. So the app's routes stay at `/`, and every
address it WRITES (HTML attributes, CSS urls, redirects) must carry the prefix, or the browser leaves the panel.

The crawl plays the Supervisor (TCP peer 172.30.32.2) and walks every link of the demo house; any root-anchored
address in HTML, CSS or a Location fails it. The refusal tests are REPORT.md section 2 of the spike (PR 142), one
test per row. The cross-door tests pin that neither door's credentials work under the other.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from html import unescape
from pathlib import Path
from urllib.parse import urlencode

import pytest
from fastapi import Request
from fastapi.testclient import TestClient

from hue_bridge_ui.config import load
from hue_bridge_ui.runtime import Runtime, build_app
from hue_bridge_ui.web.app import PRINCIPAL_HEADER, SECRET_HEADER
from hue_bridge_ui.web.ingress import SUPERVISOR
from tests._fixtures import HOUSE_ENV
from tests.web.test_web import _offline_root

PREFIX = "/api/hassio_ingress/AbCdEf0123456789xyz"
HOST = "ha.test:8123"
INGRESS = {"X-Ingress-Path": PREFIX, "X-Remote-User-Id": "u1", "X-Remote-User-Name": "ace", "Host": HOST}
SECRET = "s" * 32
CADDY = {SECRET_HEADER: SECRET, PRINCIPAL_HEADER: "ace", "Host": "ui.example"}  # HOUSE_ENV: owner ace
# root-anchored attribute values; a prefixed one starts with the prefix, so it is told apart below
ATTR = re.compile(r'\b(href|src|action|formaction|data-[a-z-]+)="(/[^"]*)"')
CSSURL = re.compile(r"url\(([^)]+)\)")
START = ["/", "/devices", "/switches", "/scenes", "/effects", "/capacity", "/automations"]
EMPTY_SOURCE = ('{"version": 1, "id": "x", "name": "X", "gated": false, "restrictions": [], "virtuals": [], '
                '"programs": []}')


def _runtime(tmp_path: Path, **env: str) -> Iterator[Runtime]:
    tmp_path = tmp_path / ("addon" if env.get("HUE_BRIDGE_UI_INGRESS") else "caddy")  # both doors in one test
    tmp_path.mkdir()
    settings = load({**HOUSE_ENV, "HUE_BRIDGE_UI_DB": str(tmp_path / "state.db"), **env},
                    offline=_offline_root(tmp_path, poison=False))
    with Runtime(settings) as rt:
        rt.start_offline(settings.offline)  # type: ignore[arg-type]
        yield rt


def _client(rt: Runtime, peer: str = SUPERVISOR) -> TestClient:
    app = build_app(rt)
    return TestClient(app, base_url=f"http://{HOST}", client=(peer, 50000), follow_redirects=False)


@pytest.fixture
def addon_rt(tmp_path: Path) -> Iterator[Runtime]:
    # no HUE_BRIDGE_UI_SECRET_FILE: add-on mode never reads it (build_app would raise ConfigError if it did).
    # HUE_BRIDGE_UI_HOME (the add-on's data folder): pairing from the page is routed, so the crawl walks /pair too
    yield from _runtime(tmp_path, HUE_BRIDGE_UI_INGRESS="1", HUE_BRIDGE_UI_HOME=str(tmp_path / "addon"))


@pytest.fixture
def addon(addon_rt: Runtime) -> TestClient:
    return _client(addon_rt)


@pytest.fixture
def caddy_rt(tmp_path: Path) -> Iterator[Runtime]:
    (tmp_path / "secret").write_text(SECRET + "\n")  # outside _runtime's subdir
    yield from _runtime(tmp_path, HUE_BRIDGE_UI_SECRET_FILE=str(tmp_path / "secret"),
                        HUE_BRIDGE_UI_ALLOWED_HOSTS="ui.example")


def _framed_same_origin(r) -> bool:  # type: ignore[no-untyped-def]
    csp = r.headers["content-security-policy"]
    return r.headers["x-frame-options"] == "SAMEORIGIN" and "frame-ancestors 'self'" in csp \
        and "frame-ancestors 'none'" not in csp


# ---------------------------------------------------------------- the crawl


def test_every_demo_page_under_a_prefix_writes_no_root_anchored_address(addon: TestClient) -> None:
    bad: list[str] = []
    seen: set[str] = set()
    queue = list(START)
    pages = css = fonts = redirects = 0
    while queue:
        path = queue.pop(0)
        if path in seen:
            continue
        seen.add(path)
        r = addon.get(path, headers=INGRESS)
        if r.is_redirect:
            redirects += 1
            loc = r.headers["location"]
            if not loc.startswith(PREFIX + "/"):
                bad.append(f"{path}: Location {loc!r} not under the prefix")
            else:
                queue.append(loc[len(PREFIX):])
            continue
        if r.status_code != 200:
            bad.append(f"{path}: HTTP {r.status_code}")
            continue
        if not _framed_same_origin(r):
            bad.append(f"{path}: framing headers {r.headers['x-frame-options']!r}")
        ctype = r.headers.get("content-type", "")
        if ctype.startswith("text/html"):
            pages += 1
            for attr, url in ATTR.findall(r.text):
                url = unescape(url)
                if not (url == PREFIX or url.startswith(PREFIX + "/") or url.startswith(PREFIX + "?")):
                    bad.append(f"{path}: {attr}={url!r} is root-anchored")
                    continue
                inner = url[len(PREFIX):].split("#", 1)[0] or "/"
                if attr in ("href", "src", "action", "formaction") and inner not in seen:
                    queue.append(inner)
        elif ctype.startswith("text/css"):
            css += 1
            for raw in CSSURL.findall(r.text):
                raw = raw.strip("'\"")
                if raw.startswith("/"):
                    bad.append(f"{path}: url({raw}) is root-anchored")
                    continue
                # relative to /static/style.css: the browser asks <prefix>/static/<raw>, the Supervisor strips it
                f = addon.get("/static/" + raw, headers=INGRESS)
                fonts += 1
                if f.status_code != 200 or not f.headers["content-type"].startswith("font/"):
                    bad.append(f"{path}: url({raw}) -> HTTP {f.status_code} {f.headers.get('content-type')}")
    print(f"crawl: {pages} HTML pages, {css} css, {fonts} fonts, {redirects} redirects, {len(seen)} URLs, "
          f"{len(bad)} defects")
    assert not bad, bad[:40]
    assert pages > 100 and css == 1 and fonts == 5  # the walk really went through the house and its stylesheet
    assert "/pair" in seen  # the Pair page (Devices: Pair another bridge) was crawled too


def test_page_carries_the_prefix_for_app_js(addon: TestClient) -> None:
    r = addon.get("/", headers=INGRESS)
    assert f'<body data-base="{PREFIX}"' in r.text
    assert f'src="{PREFIX}/static/app.js?v=' in r.text


def test_redirects_get_the_prefix(addon: TestClient) -> None:
    # Starlette's trailing-slash redirect is ABSOLUTE and built without the prefix: the door fixes it
    r = addon.get("/devices/", headers=INGRESS)
    assert r.is_redirect and r.headers["location"] == f"{PREFIX}/devices", r.headers.get("location")
    r = addon.get("/favicon.ico", headers=INGRESS)
    assert r.is_redirect and r.headers["location"] == f"{PREFIX}/static/favicon.svg"
    r = addon.get("/bridge/EC5EEDFFFEAF55DC", headers=INGRESS)
    assert r.is_redirect and r.headers["location"] == f"{PREFIX}/bridge/middle"
    r = addon.get("/devices/?q=a", headers=INGRESS)  # the query survives
    assert r.headers["location"] == f"{PREFIX}/devices?q=a", r.headers["location"]


def test_a_request_is_served_as_the_owner(tmp_path: Path) -> None:
    for rt in _runtime(tmp_path, HUE_BRIDGE_UI_INGRESS="1", HUE_BRIDGE_UI_OWNER="house-owner"):
        app = build_app(rt)
        seen: list[str] = []

        @app.get("/_whoami")
        def whoami(request: Request) -> dict[str, str]:
            seen.append(request.state.principal)
            return {}

        r = TestClient(app, base_url=f"http://{HOST}", client=(SUPERVISOR, 1)).get("/_whoami", headers=INGRESS)
        assert r.status_code == 200 and seen == ["house-owner"]


# ---------------------------------------------------------------- refusals (REPORT.md section 2, one per row)


@pytest.mark.parametrize("peer", ["172.30.33.9",  # another hassio-network address with the full header set
                                  "172.30.32.1",  # the HA host / Core netns, forged headers
                                  "172.30.32.5"])  # the hassio_cli container, forged headers
def test_refused_when_the_peer_is_not_the_supervisor(addon_rt: Runtime, peer: str) -> None:
    r = _client(addon_rt, peer).get("/", headers=INGRESS)
    assert r.status_code == 403 and r.json() == {"error": "not from the Home Assistant supervisor"}
    assert _framed_same_origin(r)  # a refusal shows in the panel, not as the browser's framing error


def test_refused_without_a_remote_user_id(addon: TestClient) -> None:
    r = addon.get("/", headers={k: v for k, v in INGRESS.items() if k != "X-Remote-User-Id"})
    assert r.status_code == 401 and r.json() == {"error": "unauthenticated"} and _framed_same_origin(r)


@pytest.mark.parametrize("path", ['/evil"><x', "", "/api/hassio_ingress/short", "/api/hassio_ingress/" + "a" * 129,
                                  PREFIX + "/extra", "//evil.test/api/hassio_ingress/AbCdEf0123456789"])
def test_refused_with_a_malformed_ingress_path(addon: TestClient, path: str) -> None:
    r = addon.get("/", headers={**INGRESS, "X-Ingress-Path": path})
    assert r.status_code == 400 and r.json() == {"error": "bad ingress path"} and _framed_same_origin(r)


def _source_form(addon: TestClient) -> tuple[str, str]:
    html = addon.get("/automations/middle/source", headers=INGRESS).text
    action = re.search(r'<form[^>]*method="post"[^>]*action="([^"]+)"', html)
    csrf = re.search(r'name="csrf" value="([^"]+)"', html)
    assert action and csrf and action[1].startswith(PREFIX + "/"), html[:400]
    return action[1][len(PREFIX):], csrf[1]


def _post(c: TestClient, url: str, csrf: str, **headers: str):  # type: ignore[no-untyped-def]
    body = urlencode({"csrf": csrf, "src": EMPTY_SOURCE})  # the generic editor's preview: it writes nothing
    return c.post(url, content=body, headers={**INGRESS, "Content-Type": "application/x-www-form-urlencoded", **headers})


def test_refused_a_post_from_another_site(addon: TestClient) -> None:
    path, csrf = _source_form(addon)
    r = _post(addon, path, csrf, Origin="http://evil.test")
    assert r.status_code == 403 and r.json()["reason"] == "cross_origin" and _framed_same_origin(r)
    for origin in (f"http://{HOST}.evil.test", "http://ha.test", ""):  # no port, a suffix, no Origin at all
        assert _post(addon, path, csrf, Origin=origin).status_code == 403, origin
    # main's one Origin: null rule (PR 143) is the same rule here: only with Sec-Fetch-Site same-origin
    assert _post(addon, path, csrf, Origin="null", **{"Sec-Fetch-Site": "same-site"}).status_code == 403


def test_a_same_origin_post_is_served(addon: TestClient) -> None:
    path, csrf = _source_form(addon)
    for origin in (f"http://{HOST}", f"https://{HOST}"):
        assert _post(addon, path, csrf, Origin=origin).status_code == 200, origin
    r = _post(addon, path, csrf, Origin="null", **{"Sec-Fetch-Site": "same-origin"})  # a native form POST in the panel
    assert r.status_code == 200 and _framed_same_origin(r)


def test_pages_keep_their_origin_on_a_plain_http_lan(addon: TestClient) -> None:
    # over plain http Chromium sends no Sec-Fetch-Site, so a form POST works only if the page's Referrer-Policy
    # leaves the browser's real Origin on it (no-referrer makes it `null`); refusals carry the same policy
    page = addon.get("/automations/middle/source", headers=INGRESS)
    refused = addon.get("/", headers={**INGRESS, "X-Ingress-Path": "/bad"})
    assert refused.status_code == 400
    for r in (page, refused):
        assert r.headers["referrer-policy"] == "strict-origin", r.headers["referrer-policy"]
    path, csrf = _source_form(addon)
    assert _post(addon, path, csrf, Origin=f"http://{HOST}").status_code == 200  # what that browser sends


def test_demo_house_has_no_write_routes_under_the_door(addon: TestClient) -> None:
    c, bridge = addon, "middle"
    url = f"/api/write/light/{bridge}/8"
    r = c.post(url, json={}, headers={**INGRESS, "Origin": f"http://{HOST}"})
    assert r.status_code == 405 and r.json() == {"error": "read-only"}


# ---------------------------------------------------------------- neither door's credentials work under the other


def test_ingress_headers_do_nothing_with_the_flag_off(caddy_rt: Runtime) -> None:
    c = _client(caddy_rt)  # even from the Supervisor's address
    r = c.get("/", headers={**INGRESS, "Host": "ui.example"})
    assert r.status_code == 401  # no Caddy secret: the ingress headers admit nothing
    r = c.get("/", headers={**INGRESS, **CADDY})
    assert r.status_code == 200
    assert "hassio_ingress" not in r.text and "data-base" not in r.text and 'href="/devices"' in r.text
    assert r.headers["x-frame-options"] == "DENY" and "frame-ancestors 'none'" in r.headers["content-security-policy"]
    assert r.headers["referrer-policy"] == "no-referrer"
    r = c.get("/devices/", headers={**INGRESS, **CADDY})
    assert r.is_redirect and "hassio_ingress" not in r.headers["location"]
    r = c.get("/", headers={**INGRESS, "Host": HOST, SECRET_HEADER: SECRET, PRINCIPAL_HEADER: "ace"})
    assert r.status_code == 400  # the Host allowlist still holds


def test_the_caddy_secret_does_nothing_with_the_flag_on(addon_rt: Runtime) -> None:
    r = _client(addon_rt, "172.30.33.9").get("/", headers={**CADDY, **INGRESS})
    assert r.status_code == 403  # the right secret and principal from any other peer: refused
    r = _client(addon_rt).get("/", headers=CADDY)
    assert r.status_code == 400  # from the Supervisor's address but without HA's headers: refused
    r = _client(addon_rt).get("/", headers={**CADDY, "X-Ingress-Path": PREFIX})
    assert r.status_code == 401  # the principal header is not a signed-in HA user


def test_the_flag_off_app_is_unchanged_by_a_prefix_left_in_context(caddy_rt: Runtime, addon: TestClient) -> None:
    # the prefix lives in a per-request contextvar: one add-on request leaves nothing behind for another app
    assert addon.get("/", headers=INGRESS).status_code == 200
    r = _client(caddy_rt, "127.0.0.1").get("/", headers=CADDY)
    assert r.status_code == 200 and "hassio_ingress" not in r.text
