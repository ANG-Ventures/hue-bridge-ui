"""FastAPI app: server-rendered, behind Caddy on loopback TCP.

* Without a `DirectControl` (offline, or `HUE_BRIDGE_UI_WRITABLE_BRIDGES` empty) there are zero
  mutating routes: every route is GET (HEAD is implied by GET). A test walks `app.routes`.
* Every request must carry the shared secret Caddy adds (`X-Hue-Bridge-UI-Secret`,
  constant-time compare) or it gets 401. The principal is read ONLY from the
  header Caddy sets (`X-Hue-Bridge-UI-Principal`); client-supplied `X-Principal` /
  `X-Forwarded-User` are never consulted (Caddy also strips them).
* Host allowlist (400 otherwise, DNS-rebind guard), CSP + nosniff + frame deny.
* Bridge-resident names reach HTML only through Jinja autoescape, never inside
  a `<script>`, attribute-expression or Alpine/HTMX attribute. The one script is the
  static file `/static/app.js` (CSP `script-src 'self'`, no inline script).
* Writes: orbs, sliders, scene chips and the scene creator call `/api/write/*` with the
  CSRF header; the tiles re-light from `/api/events` (the bridge's own SSE, folded into the
  cache), never from the click. A bridge outside `writable_bridges` refuses inline.

`web/` imports `hue_bridge_ui.core` (ownership badges) and nothing under `bridge/`; the runtime passes a `StateView` in.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import secrets
import sqlite3
from collections.abc import Awaitable, Callable, Mapping
from collections.abc import Set as AbstractSet
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from jinja2 import Environment, FileSystemLoader, select_autoescape

from hue_bridge_ui.backend import BridgeView, CompileError
from hue_bridge_ui.backend.hue_v1_rules import forget_views, page_reads
from hue_bridge_ui.backend.hue_v1_rules.sequence import SEQUENCE_NAME_MAX
from hue_bridge_ui.capacity import RESERVE, capacity_rows
from hue_bridge_ui.core.address import Address, Class, Resource, canonical
from hue_bridge_ui.core.ownership import OwnershipContext, classify
from hue_bridge_ui.core.receipts import Receipt
from hue_bridge_ui.core.refs import RefKind, RefsError, refs
from hue_bridge_ui.model.automation import Automation, ModelError, from_json, to_json
from hue_bridge_ui.model.effects import (Effect, EffectError, Residency, Sequence, Target, effect_from_json,
                                   residency)
from hue_bridge_ui.web import effects as fx
from hue_bridge_ui.web import programs as prog
from hue_bridge_ui.web.colour import group_colour
from hue_bridge_ui.web.events import Broadcaster
from hue_bridge_ui.web.ingress import INGRESS_PATH_RE, PREFIX, SUPERVISOR, u
from hue_bridge_ui.web.model import (KINDS, PALETTE, Bridge, Device, Group, House, Paint, ago, build_house, owner_class,
                              scene_cards, scene_drafts)
from hue_bridge_ui.web.programs import describe_rule

if TYPE_CHECKING:
    from hue_bridge_ui.cleanup import Door
    from hue_bridge_ui.control import DirectControl
    from hue_bridge_ui.control.automation import ProgramControl
    from hue_bridge_ui.web.effects import EffectsEngine, ObligationControl

__all__ = ["CSP", "CSRF_HEADER", "PRINCIPAL_HEADER", "SECRET_HEADER", "StateView", "create_app", "csp_for"]

SECRET_HEADER = "x-hue-bridge-ui-secret"
PRINCIPAL_HEADER = "x-hue-bridge-ui-principal"
# form-action 'self': the Devices / Scenes search boxes are GET forms to this origin (the frontdoor
# refuses every non-GET anyway). font-src 'self': Outfit + Nunito Sans are served from /static/fonts.
# script-src 'self': the one static /static/app.js; connect-src 'self': its fetch() to
# /api/write/* and the EventSource on /api/events. No inline script, no eval.
CSP = ("default-src 'none'; style-src 'self'; img-src 'self'; font-src 'self'; script-src 'self'; "
       "connect-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'")
_FONTS = frozenset({"outfit-400.woff2", "outfit-500.woff2", "outfit-600.woff2",
                    "nunitosans-400.woff2", "nunitosans-600.woff2"})
CSRF_HEADER = "x-hue-bridge-ui-csrf"
WRITE_PREFIX = "/api/write/"
ADVANCED_CLASSES = ("rules", "sensors", "schedules", "resourcelinks")
_TEMPLATES = Path(__file__).with_name("templates")
# the generic editor's starting text: one button, one scene recall (ids are placeholders to edit)
_EXAMPLE: dict[str, Any] = {
    "version": 1, "id": "example", "name": "Example", "gated": False, "restrictions": [], "virtuals": [],
    "programs": [{"kind": "behavior", "restrictions": [],
                  "trigger": {"kind": "button", "sensor": "SENSOR_ID", "button": 1, "gesture": "short_release"},
                  "actions": [{"kind": "set_group", "group": "GROUP_ID", "on": True, "bri": 200}]}]}
_STATIC = Path(__file__).with_name("static")
# a static URL carries the sha256 of the bytes it serves (`?v=<hash>`); that exact URL is cached for
# a year, any other version answers no-store. style.css is served with its font URLs versioned the same way.
IMMUTABLE = "public, max-age=31536000, immutable"
_FONT_URL = re.compile(r"/static/fonts/([A-Za-z0-9_-]+\.woff2)")


class _Assets:
    """Static file bytes and their content hash, re-read whenever a file's (mtime, size) changes."""

    def __init__(self) -> None:
        self._memo: dict[str, tuple[tuple[tuple[int, int], ...], bytes, str]] = {}

    @staticmethod
    def _stat(rel: str) -> tuple[int, int]:
        st = (_STATIC / rel).stat()
        return st.st_mtime_ns, st.st_size

    def get(self, rel: str) -> tuple[bytes, str]:
        fonts = rel == "style.css"
        key = (self._stat(rel), *(self._stat(f"fonts/{f}") for f in sorted(_FONTS) if fonts))
        hit = self._memo.get(rel)
        if hit is not None and hit[0] == key:
            return hit[1], hit[2]
        data = (_STATIC / rel).read_bytes()
        if fonts:
            # relative to /static/style.css, so it resolves under any path prefix (add-on mode) and the cached bytes
            # never carry one request's prefix
            data = _FONT_URL.sub(lambda m: f"fonts/{m.group(1)}?v={self.get(f'fonts/{m.group(1)}')[1]}"
                                 if m.group(1) in _FONTS else m.group(0), data.decode("utf-8")).encode("utf-8")
        h = hashlib.sha256(data).hexdigest()[:16]
        self._memo[rel] = (key, data, h)
        return data, h

    def url(self, rel: str) -> str:
        return u(f"/static/{rel}?v={self.get(rel)[1]}")

    def response(self, rel: str, media_type: str, v: str) -> Response:
        data, h = self.get(rel)
        resp = Response(data, media_type=media_type)
        if v == h:
            resp.headers["Cache-Control"] = IMMUTABLE
        return resp


class StateView(Protocol):
    """What the web layer reads. Implemented by the runtime over the cache."""

    def bridge_ids(self) -> list[str]: ...

    def items(self, bridge_id: str, cls: str) -> list[tuple[str, dict[str, Any]]]: ...

    def bridge_meta(self, bridge_id: str) -> Mapping[str, Any]: ...

    def our_key_tokens(self, bridge_id: str) -> frozenset[str]: ...

    def health(self) -> dict[str, Any]: ...

    def state(self) -> dict[str, Any]: ...


class PairingControl(Protocol):
    """The add-on's pairing job (`hue_bridge_ui.pairing.PairingJob`; web/ does not import it)."""

    def start(self, typed: str) -> tuple[int, dict[str, Any]]: ...

    def status(self) -> dict[str, Any]: ...


# first run (add-on, no bridge yet): the one page and what it needs; every other GET goes to "/"
_FIRST_RUN_PATHS = frozenset({"/", "/health", "/api/pair", "/api/csrf", "/favicon.ico"})
PAIR_POST = WRITE_PREFIX + "pair"


class _NoReceipts:
    """A read-only app has no receipts; every lookup misses."""

    def lookup(self, bridge_id: str, cls: Class, id: str) -> Receipt | None:
        return None


def _badge_rows(view: StateView, bridge_id: str, cls: str) -> list[dict[str, Any]]:
    ctx = OwnershipContext(our_key_tokens=view.our_key_tokens(bridge_id), receipts=_NoReceipts(),
                           bridge_id=bridge_id)
    rows = []
    for rid, body in view.items(bridge_id, cls):
        verdict = classify(Resource(Class(cls), rid, body), ctx)
        rows.append({"id": rid, "body": body, "own": verdict.ownership.value, "why": verdict.reason})
    return rows


def _used_by(view: StateView, bridge_id: str, scene_id: str) -> list[dict[str, Any]]:
    """Rules and schedules on the scene's bridge that recall it (a `body_scene` ref), whoever
    owns them: what would break if the scene changed. A resource refs() cannot parse is listed as such."""
    names = view.bridge_meta(bridge_id).get("owner_names") or {}
    ours = view.our_key_tokens(bridge_id)
    out: list[dict[str, Any]] = []
    for cls in ("rules", "schedules"):
        for rid, body in view.items(bridge_id, cls):
            try:
                hit = any(r.kind is RefKind.body_scene and r.addr.id == scene_id
                          for r in refs(Resource(Class(cls), rid, body)))
            except RefsError:
                continue
            if hit:
                tok = str(body.get("owner") or "")
                who = "Hue Bridge UI" if tok in ours else str(names.get(tok) or "another app").split("#")[0] \
                    if tok else "no owner"
                out.append({"cls": cls[:-1], "id": rid, "name": str(body.get("name") or rid),
                            "status": str(body.get("status") or ""), "who": who})
    return sorted(out, key=lambda x: (x["cls"], x["name"].lower()))


def _refusal(status: int, code: str, reason: str, detail: str = "", **extra: Any) -> Response:
    return _secure(JSONResponse({"error": "refused", "code": code, "reason": reason, "detail": detail, **extra},
                                status_code=status))


# The one read-only sentence (a bridge outside writable_bridges): the templates get it as a global, static/app.js
# carries the same bytes as its RO_TEXT (tests/web/test_ui_shell.py compares them). It names no bridge.
RO_TEXT = "Hue Bridge UI is set to read-only for this bridge, so nothing was sent."
# The offline demo house (`setup --offline`): no bridge behind it. Every refused control and every read-only note
# answers this instead of RO_TEXT / RO_SETTINGS; static/app.js carries the same bytes as its DEMO_TEXT.
DEMO_TEXT = "Demo house: nothing is changed. Pair a bridge to control lights."
# shown beside a device setting a read-only bridge cannot take (the control is drawn disabled)
RO_SETTINGS = "Hue Bridge UI is set to read-only for this bridge, so it cannot change these settings."
SOURCE_MAX = 20000  # generic-editor source, characters
SOURCE_BODY_MAX = 8 * SOURCE_MAX  # the urlencoded POST body (a source over SOURCE_MAX still gets its own words)
_SOURCE_POST = re.compile(r"/automations/[^/]+/source")
# A bridge key inside pasted source, found by STRUCTURE, not length: an
# authenticated v1 address is `/api/<user>/<class>`. The segment after /api/ is the user unless it is `0` or our
# own `<key>` placeholder, or a class word that is NOT itself followed by `/<class word>` (`/api/config`,
# `/api/lights/1`). A class word in the user position, `/api/lights/groups/1`, is a key. ONE
# pattern, byte-identical to BRIDGE_KEY in static/app.js (a test reads it out of the JS); both guards scan the
# text after `_key_normalise`.
BRIDGE_KEY_PLACEHOLDERS = ("0", "<key>")
BRIDGE_KEY_CLASSES = ("lights", "groups", "scenes", "rules", "schedules", "sensors", "resourcelinks", "config",
                      "capabilities")
BRIDGE_KEY_ALLOW = BRIDGE_KEY_PLACEHOLDERS + BRIDGE_KEY_CLASSES
BRIDGE_KEY_RE = (r"""/api/(?!(?:0|<key>)(?:[/?#\s"'\\]|$))"""
                 r"""(?!(?:lights|groups|scenes|rules|schedules|sensors|resourcelinks|config|capabilities)(?:[?#\s"'\\]|$|/(?!(?:lights|groups|scenes|rules|schedules|sensors|resourcelinks|config|capabilities)(?:[/?#\s"'\\]|$))))[^/?#\s"'\\]+""")
BRIDGE_KEY_SUB = "/api/<key>"
_BRIDGE_KEY_PATH = re.compile(BRIDGE_KEY_RE)
# JSON-escaped and percent-encoded slashes are decoded before scanning; same list in app.js
_ESCAPED_SLASH = re.compile(r"\\/|\\u002[fF]|%2[fF]")


def _key_normalise(text: str) -> str:
    return _ESCAPED_SLASH.sub("/", text)


def _redact_keys(text: str) -> tuple[str, bool]:
    """(text with every bridge key replaced by `/api/<key>`, whether one was found). Scans the normalised raw
    text, then every decoded JSON string (keys and values), so no escape form hides one."""
    norm = _key_normalise(text)
    hit = bool(_BRIDGE_KEY_PATH.search(norm))
    if hit:
        text = _BRIDGE_KEY_PATH.sub(BRIDGE_KEY_SUB, norm)
    try:
        obj = json.loads(text)
    except ValueError:
        return text, hit
    found = False

    def walk(o: Any) -> Any:
        nonlocal found
        if isinstance(o, str):
            n = _key_normalise(o)
            if _BRIDGE_KEY_PATH.search(n):
                found = True
                return _BRIDGE_KEY_PATH.sub(BRIDGE_KEY_SUB, n)
            return o
        if isinstance(o, list):
            return [walk(x) for x in o]
        if isinstance(o, dict):
            return {walk(k): walk(v) for k, v in o.items()}
        return o

    red = walk(obj)
    return (json.dumps(red, indent=1), True) if found else (text, hit)


def create_app(view: StateView, *, secret: bytes, principals: frozenset[str],
               allowed_hosts: frozenset[str], pins: Callable[[], list[tuple[str, str]]] = list,
               pin: Callable[[str, str, bool], None] | None = None,
               control: DirectControl | None = None, events: Broadcaster | None = None,
               refresh: Callable[..., None] | None = None, programs: ProgramControl | None = None,
               effects: EffectsEngine | None = None, obligations: ObligationControl | None = None,
               cleanup: Door | None = None, offline: bool = False, ingress: str | None = None,
               pairing: PairingControl | None = None, first_run: bool = False) -> FastAPI:
    """`control=None` (read-only, offline): zero mutating routes. With a `DirectControl`, POST is
    accepted on `/api/write/*` only, behind the write guard: same-origin `Origin` header for an
    allowed host (https) AND the per-process CSRF token in `X-Hue-Bridge-UI-CSRF` (from `GET /api/csrf`).
    there is no login; these checks defend against a hostile page in the owner's own browser.

    `programs`: the switch / motion programmer's compile seam. Its install route exists
    only alongside `control` (the same write guard) and refuses while `programs.install_enabled` is
    False (the install gate).

    `effects`: the effects engine seam (`hue_bridge_ui.web.effects.EffectsEngine`). Its routes
    exist only alongside `control` (the same write guard); without it the Effects page is read-only.

    `offline`: serving a fixture dump (no bridge), the demo house: a scene card never says its colours are "not
    read yet", as nothing will read them; pages say "Demo house" once (header) instead of "read-only", and every
    refusal answers DEMO_TEXT. A real install with no writable bridge keeps the read-only words.

    `pin`: sets a Hue Bridge UI preference (`PinStore.set`), never a bridge. Its route exists only alongside
    `control` (the same write guard), and answers for any bridge, read-only ones included.

    `ingress`: add-on mode (`HUE_BRIDGE_UI_INGRESS=1`, Home Assistant ingress), the principal every admitted request is
    served as (`HUE_BRIDGE_UI_OWNER`). Set, `secret`, `principals` and `allowed_hosts` are NOT read; a request is
    admitted only when its TCP peer is the Supervisor (`SUPERVISOR`; uvicorn runs with proxy_headers=False), it
    carries Core's `X-Ingress-Path` in the expected shape and the Supervisor's `X-Remote-User-Id`. Unset, those headers
    are not read. The write guard is the same in both modes (same-origin against the request's own Host, CSRF). Every
    address the app writes gets the prefix (`ingress.u`, the `base()` template global), a same-host Location too, and
    every response allows same-origin framing only (HA shows the panel in an iframe on its own origin).

    `pairing`: add-on mode only (it needs `ingress`), the Pair page (`GET /pair`, "Pair another bridge" on Devices),
    `GET /api/pair` (the job's state) and `POST /api/write/pair` behind the same write guard, owner only. `first_run`:
    no bridge yet, so "/" is the Pair page and every other page redirects there.
    """
    if len(secret) < 16:
        raise ValueError("shared secret must be at least 16 bytes")
    if pairing is not None and ingress is None:
        raise ValueError("pairing from the page is add-on mode only")
    first_run = first_run and pairing is not None
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    csrf_token = secrets.token_urlsafe(32)
    origins = frozenset(f"https://{h}" for h in allowed_hosts)
    env = Environment(loader=FileSystemLoader(str(_TEMPLATES)),
                      autoescape=select_autoescape(default=True, default_for_string=True))
    assets = _Assets()
    env.globals.update(ago=ago, KINDS=KINDS, scene_cards=scene_cards, asset=assets.url, base=PREFIX.get,
                       RO_TEXT=DEMO_TEXT if offline else RO_TEXT, RO_SETTINGS=DEMO_TEXT if offline else RO_SETTINGS,
                       offline=offline, demo=offline, pair_on=pairing is not None)
    writable = control.writable() if control is not None else frozenset()

    @app.middleware("http")
    async def frontdoor(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        if ingress is None:
            return await door(request, call_next)
        # add-on mode: HA shows the panel in a same-origin iframe; refusals too, or the panel shows the browser's own
        # error page instead of the refusal
        resp = await door(request, call_next)
        csp = resp.headers.get("content-security-policy", "")
        resp.headers["Content-Security-Policy"] = csp.replace("frame-ancestors 'none'", "frame-ancestors 'self'")
        resp.headers["X-Frame-Options"] = "SAMEORIGIN"
        # HA is often plain http on the LAN, where Chromium sends no Sec-Fetch-Site: under no-referrer a native
        # form POST would carry `Origin: null` with nothing to vouch for it. strict-origin keeps the real Origin on
        # a same-origin POST and never puts the ingress path in a Referer
        resp.headers["Referrer-Policy"] = "strict-origin"
        return resp

    async def door(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        prefix = ""
        if ingress is None:
            host = (request.headers.get("host") or "").rsplit(":", 1)[0].lower()
            if host not in allowed_hosts:
                return _secure(JSONResponse({"error": "bad host"}, status_code=400))
            got = request.headers.get(SECRET_HEADER, "").encode()
            if not got or not hmac.compare_digest(got, secret):
                return _secure(JSONResponse({"error": "unauthenticated"}, status_code=401))
            principal = request.headers.get(PRINCIPAL_HEADER, "")
            if principal not in principals:
                return _secure(JSONResponse({"error": "unauthenticated"}, status_code=401))
            mine = frozenset({f"https://{host}"}) & origins
        else:
            # the Caddy pair's shape: one fact only the trusted proxy can establish (the TCP peer IS the Supervisor)
            # plus a principal only it sets (it drops a client's X-Remote-User-Id)
            if (request.client.host if request.client else "") != SUPERVISOR:
                return _secure(JSONResponse({"error": "not from the Home Assistant supervisor"}, status_code=403))
            prefix = request.headers.get("x-ingress-path", "")
            if not INGRESS_PATH_RE.fullmatch(prefix):  # it lands in HTML attributes and Location headers
                return _secure(JSONResponse({"error": "bad ingress path"}, status_code=400))
            if not request.headers.get("x-remote-user-id"):
                return _secure(JSONResponse({"error": "unauthenticated"}, status_code=401))
            principal = ingress
            # no Host allowlist here: Core and the Supervisor pass the browser's Host (with its port) through, and
            # HA may be served over http or https
            hp = request.headers.get("host", "")
            mine = frozenset({f"http://{hp}", f"https://{hp}"}) if hp else frozenset()
        if request.method not in ("GET", "HEAD"):
            # the one non-write POST: the generic editor's compile/preview, so pasted source travels in a
            # body, never a URL. It writes nothing; same-origin here, the form's CSRF in the route
            preview = request.method == "POST" and _SOURCE_POST.fullmatch(request.url.path) is not None
            pair = pairing is not None and request.method == "POST" and request.url.path == PAIR_POST
            if not preview and not pair and (control is None or request.method != "POST"
                                             or not request.url.path.startswith(WRITE_PREFIX)):
                return _secure(JSONResponse({"error": "read-only"}, status_code=405))
            origin = request.headers.get("origin", "")
            # Referrer-Policy no-referrer makes the browser send `Origin: null` on a native form POST, even to its
            # own origin; then only the browser-set `Sec-Fetch-Site: same-origin` vouches for it (same-site is not)
            same_null = origin == "null" and request.headers.get("sec-fetch-site", "") == "same-origin"
            if not same_null and origin not in mine:
                return _refusal(403, "OWNERSHIP", "cross_origin", origin or "<no Origin>")
            tok = request.headers.get(CSRF_HEADER, "").encode()
            if not preview and (not tok or not hmac.compare_digest(tok, csrf_token.encode())):
                return _refusal(403, "OWNERSHIP", "csrf", "missing or wrong X-Hue-Bridge-UI-CSRF")
        request.state.principal = principal
        if first_run and request.url.path not in _FIRST_RUN_PATHS and not request.url.path.startswith("/static/") \
                and request.url.path != PAIR_POST:
            return _secure(RedirectResponse(prefix + "/", status_code=303))  # no bridge yet: the Pair page only
        reset = PREFIX.set(prefix)
        try:
            resp = _secure(await call_next(request))
        finally:
            PREFIX.reset(reset)
            if request.method not in ("GET", "HEAD"):
                forget_views()  # after a write the next page reads every bridge fresh (kept page views)
        if prefix and (loc := resp.headers.get("location")):
            # a redirect not built with u(): Starlette's trailing-slash redirect is ABSOLUTE (`http://<Host>/devices`)
            # and would leave the panel; a same-host Location gets the prefix on its path
            sp = urlsplit(loc)
            if (not sp.netloc or sp.netloc == request.headers.get("host", "")) and sp.path.startswith("/") \
                    and not sp.path.startswith(prefix + "/"):
                resp.headers["location"] = urlunsplit(("", "", prefix + sp.path, sp.query, sp.fragment))
        return resp

    def page(request: Request, name: str, house: House, nav: str, **ctx: Any) -> HTMLResponse:
        paint = Paint()
        ops = _fx_ops()
        # per-response slot marker: a bridge-supplied name rendered before <style> (the <title>)
        # cannot carry it, so the CSS lands in the hashed block and nowhere else
        slot = f"/*hue_bridge_ui:paint:{secrets.token_hex(16)}*/"
        ctx.update(principal=request.state.principal, house=house, nav=nav, paint=paint,
                   rules=house.rules_used(), pinned=_pinned(house), wr=writable, live_events=events is not None,
                   wr_names=[b.cue for b in house.bridges if b.id in writable],
                   programs_gated=programs is None or not programs.install_enabled, paint_slot=slot,
                   fx_on=effects is not None and control is not None, fx_n=fx.running_count(ops),
                   fx_live=_fx_live(ops), pin_on=pin is not None and control is not None)
        html = env.get_template(name).render(**ctx)
        css = paint.css()
        html = html.replace(slot, css, 1)
        resp = HTMLResponse(html)
        resp.headers["Content-Security-Policy"] = csp_for(css)
        return resp

    def _fx_ops() -> list[dict[str, Any]]:
        return effects.ops() if effects is not None else []

    def _fx_live(ops: list[dict[str, Any]]) -> frozenset[str]:
        """`<bridge>/<light>` keys an op is driving: light and room pages ribbon them and refuse direct writes."""
        return frozenset(f"{op['bridge_id']}/{lid}" for op in ops if op.get("state") in fx.LIVE_STATES
                         for lid in op.get("lights") or ())

    def _pinned(house: House) -> list[Group]:
        out = []
        for bid, gid in pins():
            g = house.group(bid, gid)
            if g is not None:
                out.append(g)
        return out

    def bridge_or_404(house: House, ref: str) -> Bridge:
        b = house.bridge(ref)
        if b is None:
            raise HTTPException(status_code=404, detail="unknown bridge")
        return b

    def group_ref(house: House, ref: str | None) -> Group | None:
        if not ref or "/" not in ref:
            return None
        b, _, g = ref.partition("/")
        return house.group(b, g)

    # ---------------------------------------------------------------- home / rooms
    @app.get("/", response_class=HTMLResponse)
    def home(request: Request, f: str = "all") -> HTMLResponse:
        if first_run:
            return pair_page(request)
        house = build_house(view)
        flt = f if f in ("room", "zone", "all") else "all"
        groups = [g for g in house.groups if flt == "all" or g.type.lower() == flt]
        groups.sort(key=lambda g: (not g.lit, g.name.lower()))
        ambient = sorted((g.colour for g in house.groups if g.type == "Room" and g.lit),
                         key=lambda c: -c.lum)[:6]
        return page(request, "home.html", house, "home", groups=groups, flt=flt, ambient=ambient)

    @app.get("/room/{bridge}/{gid}", response_class=HTMLResponse)
    def room(request: Request, bridge: str, gid: str) -> HTMLResponse:
        house = build_house(view)
        b = bridge_or_404(house, bridge)
        g = house.group(b.slug, gid)
        if g is None:
            raise HTTPException(status_code=404, detail="unknown room or zone")
        devices = [d for d in b.devices if d.room is not None and d.room.key == g.key]
        return page(request, "room.html", house, "home", g=g, devices=devices,
                    is_pinned=any(p.key == g.key for p in _pinned(house)), ambient=[g.colour] if g.lit else [])

    def pair_page(request: Request) -> HTMLResponse:
        return page(request, "pair.html", build_house(view), "devices", first=first_run, bare=first_run)

    if pairing is not None:
        owner_principal = ingress

        @app.get("/pair", response_class=HTMLResponse)
        def pair(request: Request) -> HTMLResponse:
            return pair_page(request)

        @app.get("/api/pair")
        def pair_status() -> JSONResponse:
            return JSONResponse(pairing.status())

        @app.post(PAIR_POST)
        async def pair_start(request: Request) -> Response:
            if request.state.principal != owner_principal:
                return _refusal(403, "OWNERSHIP", "owner_only", "Only the owner pairs a bridge.")
            try:
                data = await request.json()
            except ValueError:
                data = None
            if not isinstance(data, dict) or set(data) != {"address"} or not isinstance(data["address"], str):
                return _refusal(400, "SHAPE", "body_keys", "expected {address}")
            status, out = await run_in_threadpool(pairing.start, data["address"])  # one name lookup, then 202
            return _secure(JSONResponse(out, status_code=status))

        if control is None:  # else `_write_routes` serves it (one token per process either way)
            @app.get("/api/csrf")
            def pair_csrf() -> JSONResponse:
                return JSONResponse({"csrf": csrf_token, "header": CSRF_HEADER})

    # ---------------------------------------------------------------- devices
    @app.get("/devices", response_class=HTMLResponse)
    def devices(request: Request, bridge: str = "", q: str = "") -> HTMLResponse:
        house = build_house(view)
        query = q.strip()[:80]
        words = [w for w in query.lower().split() if w]

        def hit(*parts: str) -> bool:
            hay = " ".join(parts).lower()
            return all(w in hay for w in words)

        # each bridge header opens/closes only its own section; the open set is `?open=<slug>,<slug>` (empty = all
        # closed). No `open`: under a search every matching bridge is open; else an old `?bridge=<slug>` link opens
        # that one, `bridge=none` none, else the first.
        sections: list[dict[str, Any]] = []
        for b in house.bridges:
            lights = [lt for lt in b.lights if not lt.plug
                      and hit(lt.name, lt.product, " ".join(r.name for r in lt.rooms), "light")]
            plugs = [lt for lt in b.lights if lt.plug
                     and hit(lt.name, lt.product, " ".join(r.name for r in lt.rooms), "plug")]
            accs = [d for d in b.devices if hit(d.name, d.product, d.room.name if d.room else "", d.kind)]
            total = len(lights) + len(plugs) + len(accs)
            if words and not total:
                continue
            sections.append({"b": b, "lights": lights, "plugs": plugs,
                             "switches": [d for d in accs if d.kind != "motion"],
                             "sensors": [d for d in accs if d.kind == "motion"], "total": total})
        # the bridges listed: all of them, or under a search the ones with a match
        slugs = [x["b"].slug for x in sections]
        open_arg = request.query_params.get("open")
        if open_arg is not None:
            opened = {s for s in open_arg.split(",") if s in slugs}
        elif words:
            opened = set(slugs)
        elif bridge == "none" or not house.bridges:
            opened = set()
        else:
            opened = {((house.bridge(bridge) if bridge else None) or house.bridges[0]).slug}

        def toggle(slug: str) -> str:
            # the header closes or reopens only its own section; a search stays in the URL (#92 review)
            nxt = ",".join(s for s in slugs if s in opened ^ {slug})
            return u(f"/devices?{urlencode({'q': query, 'open': nxt}) if words else 'open=' + nxt}#br-{slug}")

        for x in sections:
            x.update(open=x["b"].slug in opened, href=toggle(x["b"].slug))
        return page(request, "devices.html", house, "devices", sections=sections, q=query, counts=house.counts())

    @app.get("/devices/{bridge}/{kind}/{did}", response_class=HTMLResponse)
    def device(request: Request, bridge: str, kind: str, did: str) -> HTMLResponse:
        house = build_house(view)
        b = bridge_or_404(house, bridge)
        if kind in ("light", "plug"):
            lt = next((x for x in b.lights if x.id == did and x.plug == (kind == "plug")), None)
            if lt is None:
                raise HTTPException(status_code=404, detail="unknown light")
            in_scenes = [sc for sc in b.scenes if lt in sc.lights]
            return page(request, "light.html", house, "devices", b=b, lt=lt, in_scenes=in_scenes,
                        ambient=[group_colour([lt.state])] if lt.on else [])
        d = next((x for x in b.devices if x.id == did and x.kind == kind), None)
        if d is None:
            raise HTTPException(status_code=404, detail="unknown device")
        grid, motion = None, None
        bv = _page_view(b)
        if d.kind != "motion":
            rot = prog.entry_of(d.entries, "ZLLRelativeRotary")
            grid = prog.switch_grid(d.kind, d.inputs, d.devicemode, d.id, rot[0] if rot else None,
                                    _device_rules(b, d, bv))
        else:
            motion = _motion_page(b, d, bv)
        rules_row = next(r for r in capacity_rows(b.capabilities) if r.cls == "rules")
        return page(request, "accessory.html", house, "devices", b=b, d=d, grid=grid, motion=motion,
                    headroom=rules_row.usable)

    def _daylight_sensor(b: Bridge) -> tuple[str, Mapping[str, Any]] | None:
        """The bridge's Daylight sensor, from the snapshot; None when the bridge has none."""
        return prog.entry_of(list(view.items(b.id, "sensors")), "Daylight")

    def _motion_page(b: Bridge, d: Device, bv: BridgeView | None) -> dict[str, Any]:
        """What runs per period, the settings as read, the bridge daylight row."""
        rows = _device_rules(b, d, bv)
        periods, both = prog.motion_now(rows, d.id)
        cfg = d.primary.get("config") or {}
        dl = _daylight_sensor(b)
        dcfg = (dl[1].get("config") or {}) if dl else {}
        return {"periods": periods, "both": both, "disabled": sum(1 for r in rows if r["status"] != "enabled"),
                "sensitivity": cfg.get("sensitivity"), "sensitivitymax": cfg.get("sensitivitymax"),
                "led": cfg.get("ledindication"), "on": cfg.get("on"), "lux": prog.dark_lux(d.entries),
                "daylight": None if dl is None else {"id": dl[0], "sunrise": dcfg.get("sunriseoffset"),
                                                      "sunset": dcfg.get("sunsetoffset")}}

    # ---------------------------------------------------------------- switches / programmer (read-only shells)
    @app.get("/switches", response_class=HTMLResponse)
    def switches(request: Request, kind: str = "", bridge: str = "") -> HTMLResponse:
        house = build_house(view)
        k = kind if kind in KINDS else ""
        sel = house.bridge(bridge) if bridge else None  # a chip; no bridge = every bridge
        accs = sorted((d for d in house.devices if (not k or d.kind == k) and (sel is None or d.bid == sel.id)),
                      key=lambda d: d.name.lower())
        return page(request, "switches.html", house, "switches", accs=accs, kind=k, sel=sel, counts=house.counts())

    @app.get("/program/{bridge}/{did}", response_class=HTMLResponse)
    def program(request: Request, bridge: str, did: str) -> HTMLResponse:
        house = build_house(view)
        b, d = device_or_404(house, bridge, did)
        ctx = _program_ctx(request, b, d, _page_view(b))
        return page(request, "program.html", house, "switches", b=b, d=d, **ctx)

    @app.get("/program/{bridge}/{did}/plan", response_class=HTMLResponse)
    def program_plan(request: Request, bridge: str, did: str) -> HTMLResponse:
        house = build_house(view)
        b, d = device_or_404(house, bridge, did)
        # the plan is the preview Install compares against: ONE fresh read, never a kept view, passed down
        bv = programs.view(b.id) if programs is not None else None
        ctx = _program_ctx(request, b, d, bv)
        plan = _plan_ctx(b, ctx["source"], bv) if ctx["source"] is not None else None
        return page(request, "plan.html", house, "switches", b=b, d=d, plan=plan, csrf=csrf_token, **ctx)

    # ---------------------------------------------------------------- programs: generic editor, receipts
    @app.get("/automations", response_class=HTMLResponse)
    def automations(request: Request, bridge: str = "") -> HTMLResponse:
        house = build_house(view)
        b = (house.bridge(bridge) if bridge else None) or (house.bridges[0] if house.bridges else None)
        if b is None:
            raise HTTPException(status_code=404, detail="no bridge")
        with page_reads():
            installed = programs.installed(b.id) if programs is not None else []
        return page(request, "automations.html", house, "switches", b=b, installed=[_receipt_row(r) for r in installed],
                    writable_prog=programs is not None and b.id in programs.writable(),
                    gated=programs is None or not programs.install_enabled)

    def _source_page(request: Request, b: Bridge, house: House, text: str) -> HTMLResponse:
        error, plan, source = "", None, None
        text, keyed = _redact_keys(text)
        if keyed:
            # defence in depth only: the source arrives in a POST body, so a key never reaches a URL, history or
            # an access log; it is still never echoed into the page
            error = ("This source contained a bridge key (/api/<key>/...). It was removed and nothing was "
                     "compiled; write addresses without the /api/<key> prefix, e.g. /groups/82/action.")
        elif len(text) > SOURCE_MAX:
            # say so, keep the full text in the editor: never compile a cut-off prefix
            error = f"The source is {len(text)} characters; the limit is {SOURCE_MAX}. Nothing was compiled."
        elif text:
            try:
                source = from_json(json.loads(text))
            except (ValueError, ModelError) as e:
                error = f"Not a valid automation: {e}"
            if source is not None:
                plan = _plan_ctx(b, source)
        return page(request, "source.html", house, "switches", b=b, text=text or json.dumps(_EXAMPLE, indent=1),
                    error=error, plan=plan, source=source, csrf=csrf_token)

    @app.get("/automations/{bridge}/source", response_class=HTMLResponse)
    def source_editor(request: Request, bridge: str) -> HTMLResponse:
        """The empty editor (the example). Source is never taken from the query string."""
        house = build_house(view)
        return _source_page(request, bridge_or_404(house, bridge), house, "")

    @app.post("/automations/{bridge}/source", response_class=HTMLResponse)
    async def source_preview(request: Request, bridge: str) -> Response:
        """Compile and preview the posted source (form body: csrf, src). Writes nothing."""
        if int(request.headers.get("content-length") or 0) > SOURCE_BODY_MAX:
            return _refusal(413, "SOURCE", "too_large", f"body over {SOURCE_BODY_MAX} bytes")
        body = await request.body()
        if len(body) > SOURCE_BODY_MAX:
            return _refusal(413, "SOURCE", "too_large", f"body over {SOURCE_BODY_MAX} bytes")
        form = parse_qs(body.decode("utf-8", "replace"), keep_blank_values=True)
        tok = (form.get("csrf") or [""])[0].encode()
        if not tok or not hmac.compare_digest(tok, csrf_token.encode()):
            return _refusal(403, "OWNERSHIP", "csrf", "missing or wrong form csrf")
        house = build_house(view)
        b = bridge_or_404(house, bridge)
        return _source_page(request, b, house, (form.get("src") or [""])[0].strip())

    @app.get("/automations/{bridge}/receipt/{rid}", response_class=HTMLResponse)
    def receipt_page(request: Request, bridge: str, rid: str) -> HTMLResponse:
        house = build_house(view)
        b = bridge_or_404(house, bridge)
        r = programs.receipt(b.id, rid) if programs is not None else None
        if r is None:
            raise HTTPException(status_code=404, detail="unknown receipt")
        names = _names(b)
        rows = [{"addr": canonical(o.addr), "kind": o.kind.value, "outcome": o.outcome.value,
                 "name": str((o.post_image or o.pre_image or {}).get("name") or ""),
                 "words": describe_rule(o.post_image or o.pre_image or {}, names) if o.addr.cls is Class.rules else ""}
                for o in r.ops]
        return page(request, "receipt.html", house, "switches", b=b, r=_receipt_row(r), ops=rows)

    def device_or_404(house: House, bridge: str, did: str) -> tuple[Bridge, Device]:
        b = bridge_or_404(house, bridge)
        d = next((x for x in b.devices if x.id == did), None)
        if d is None:
            raise HTTPException(status_code=404, detail="unknown accessory")
        return b, d

    def _names(b: Bridge) -> dict[str, str]:
        out = {f"g{g.id}": g.name for g in b.groups}
        out |= {f"s{sc.id}": sc.name for sc in b.scenes}
        out |= {f"l{lt.id}": lt.name for lt in b.lights}
        return out

    def _page_view(b: Bridge) -> BridgeView | None:
        """A GET page's one view of the bridge (a kept one under `page_view_max_age()` s old may serve)."""
        if programs is None:
            return None
        with page_reads():
            return programs.view(b.id)

    def _program_ctx(request: Request, b: Bridge, d: Device, bv: BridgeView | None) -> dict[str, Any]:
        q: dict[str, list[str]] = {}
        for k, v in request.query_params.multi_items():
            q.setdefault(k, []).append(v)
        sl = prog.slots(d.kind, inputs=d.inputs, devicemode=d.devicemode)
        f = prog.form_from(q, [s.key for s in sl])
        if not f.g and d.room is not None:
            f.g = d.room.id  # the room (rule targets, else the name match) is the start; the user can change it
        target = next((g for g in b.groups if g.id == f.g), None)
        if f.g and target is None:
            f.errors.append("That room or zone is not on this bridge")
        room = target.name if target else "the room"
        scenes = [sc for sc in (target.scenes if target else []) if sc.tagged]
        foreign_scenes = [sc for sc in (target.scenes if target else []) if not sc.tagged]
        scene_name = {sc.id: sc.name for sc in b.scenes}
        tl = {lt.id for lt in target.lights} if target else set()
        prog.check_scenes(f, {sc.id: bool(tl & {lt.id for lt in sc.lights}) for sc in b.scenes if sc.lights}
                          if target else {})
        rotary = prog.entry_of(d.entries, "ZLLRelativeRotary")
        light = prog.entry_of(d.entries, "ZLLLightLevel")
        daylight = _daylight_sensor(b) if d.kind == "motion" else None
        source: Automation | None = None
        touched = any(k != "g" for k in q)
        layout = d.kind == "motion" and ("add" in q or "rm" in q)
        if layout:  # "Add a period" / "Remove": a layout step, nothing is compiled and nothing is a mistake yet
            rm = (q.get("rm") or [""])[-1]
            prog.motion_layout(f, add="add" in q, rm=int(rm) if rm.isdigit() else 0)
        if d.kind == "motion":
            summary = prog.motion_summary(f, room, scene_name, prog.dark_lux(d.entries))
            if (touched or f.g) and not layout:
                source = prog.motion_automation(b.id, d.id, d.name, d.id, light[0] if light else None, f,
                                                daylight[0] if daylight else None)
        else:
            summary = prog.switch_summary(sl, f, room, scene_name, rotary is not None)
            if touched:
                source = prog.switch_automation(b.id, d.id, d.name, d.id, rotary[0] if rotary else None, sl, f)
        if not touched or layout:
            f.errors.clear()  # a fresh page (or a period just added / removed) is not a mistake
        existing = _device_rules(b, d, bv)
        mine = [r for r in (programs.installed(b.id, bv) if programs is not None else [])
                if (r.source_snapshot.get("automation") or {}).get("id") == prog.auto_id(b.id, d.id)]
        return {"f": f, "slots": sl, "target": target, "scenes": scenes, "foreign_scenes": foreign_scenes,
                "summary": summary, "source": source, "existing": existing, "mine": [_receipt_row(r) for r in mine],
                "has_ring": rotary is not None, "has_lux": light is not None, "lux": prog.dark_lux(d.entries),
                "has_daylight": daylight is not None, "periods": prog.motion_periods(f) if d.kind == "motion" else [],
                "max_periods": prog.MAX_PERIODS,
                "actions": prog.ACTIONS, "qs": urlencode(f.query()), "ro_bridge": b.id not in writable_ids(),
                "gated": programs is None or not programs.install_enabled,
                "src_json": json.dumps(to_json(source), indent=1) if source is not None else ""}

    def writable_ids() -> frozenset[str]:
        return programs.writable() if programs is not None else frozenset()

    def _owner_label(b: Bridge, ctx: OwnershipContext, rid: str, body: Mapping[str, Any]) -> tuple[str, str]:
        """(badge class, label) for a rule already on the bridge."""
        verdict = classify(Resource(Class.rules, rid, dict(body)), ctx).ownership
        if verdict.value == "ours":
            return "own-ours", "Hue Bridge UI"
        if verdict.value == "recovered_claim":
            return "own-recovered_claim", "Hue Bridge UI · no receipt"
        names = b.meta.get("owner_names") or {}
        tok = str(body.get("owner") or "")
        app_name = str(names.get(tok, "")) if isinstance(names, Mapping) else ""
        who = owner_class(app_name, tok, ctx.our_key_tokens)
        return ("own-foreign", who if who != "Hue Bridge UI" else "Hue Bridge UI · no receipt")

    def _device_rules(b: Bridge, d: Device, bv: BridgeView | None) -> list[dict[str, Any]]:
        ctx = bv.ctx() if bv is not None else OwnershipContext(view.our_key_tokens(b.id), _NoReceipts(), b.id)
        names = _names(b)
        out = []
        for rid, body in prog.device_rules(view.items(b.id, "rules"), [i for i, _ in d.entries]):
            cls, label = _owner_label(b, ctx, rid, body)
            out.append({"id": rid, "name": str(body.get("name") or rid), "status": str(body.get("status") or ""),
                        "cls": cls, "who": label, "words": describe_rule(body, names), "body": body,
                        "ours": cls == "own-ours"})
        return out

    def _plan_ctx(b: Bridge, source: Automation, bv: BridgeView | None = None) -> dict[str, Any]:
        """Compile against the bridge as it is: the exact creates, or the refusal in plain words. With the plan, the
        conflict set: every enabled foreign rule on an input this program binds, by id."""
        out: dict[str, Any] = {"source_json": json.dumps(to_json(source), separators=(",", ":")),
                               "name": source.name, "ok": False}
        if programs is None:
            out.update(code="UNSUPPORTED", words="the programmer backend is not wired in this process", detail="")
            return out
        bv = bv if bv is not None else programs.view(b.id)  # fresh: this is the preview Install checks
        try:
            plan = programs.compile(source, bv)
        except CompileError as e:
            out.update(code=e.reason.value, words=prog.reason_words(e.reason.value), detail=e.detail)
            return out
        names = _names(b)
        roles = plan.source_snapshot.get("roles") or {}
        rules = [{"sym": o.addr.id.removeprefix("$ref:"), "name": str(o.body.get("name")),
                  "words": describe_rule(o.body, names), "role": roles.get(o.addr.id.removeprefix("$ref:"), "")}
                 for o in plan.rules]
        sensors = [{"sym": o.addr.id.removeprefix("$ref:"), "name": str(o.body.get("name")),
                    "type": str(o.body.get("type")), "role": plan.memory.get(o.addr.id.removeprefix("$ref:"), "")}
                   for o in plan.sensors]
        caps = bv.capabilities if isinstance(bv.capabilities, Mapping) else {}
        free = []
        for cls in ("rules", "sensors"):
            entry = caps.get(cls)
            avail = entry.get("available") if isinstance(entry, Mapping) else None
            n = plan.delta.get(cls, 0)
            free.append({"cls": cls, "n": n, "now": avail if isinstance(avail, int) else None,
                         "after": avail - n if isinstance(avail, int) else None, "reserve": RESERVE[cls]})
        from hue_bridge_ui.control.automation import plan_digest
        ctx = bv.ctx()
        clash = []
        for rid in programs.conflicts(source, bv):
            res = bv.resources[(Class.rules, rid)]
            _, label = _owner_label(b, ctx, rid, res.body)
            clash.append({"id": rid, "name": str(res.body.get("name") or rid), "who": label,
                          "words": describe_rule(res.body, names)})
        out.update(ok=True, rules=rules, sensors=sensors, free=free, digest=plan_digest(plan, bv),
                   ops=len(plan.ops), conflicts=clash, conflict_ids=",".join(c["id"] for c in clash))
        return out

    def _receipt_row(r: Receipt) -> dict[str, Any]:
        auto = r.source_snapshot.get("automation") or {}
        return {"id": r.receipt_id, "short": r.receipt_id[3:9] if r.receipt_id.startswith("rc_") else r.receipt_id[:6],
                "bridge": r.bridge_id, "name": str(auto.get("name") or r.automation_id), "at": r.created_at,
                "who": r.principal, "n": sum(1 for o in r.ops if o.kind.value == "create"),
                "auto": r.automation_id}

    # ---------------------------------------------------------------- scenes
    @app.get("/scenes", response_class=HTMLResponse)
    def scenes(request: Request, room: str = "", q: str = "") -> HTMLResponse:
        house = build_house(view)
        query = q.strip()[:80]
        words = [w for w in query.lower().split() if w]
        focus = group_ref(house, room)
        groups = []
        for b in house.bridges:
            for g in b.groups:
                if focus is not None and g.key != focus.key:
                    continue
                items = [sc for sc in g.scenes if all(w in f"{sc.name} {g.name}".lower() for w in words)]
                if items:
                    groups.append({"title": g.name, "g": g, "b": b, "scenes": items})
            if focus is None:
                loose = sorted((sc for sc in b.scenes if sc.home is None
                                and all(w in f"{sc.name} light scenes".lower() for w in words)),
                               key=lambda sc: sc.name.lower())
                if loose:
                    groups.append({"title": f"Light scenes · {b.name}", "g": None, "b": b, "scenes": loose})
        groups.sort(key=lambda x: (x["g"] is None, str(x["title"]).lower()))
        return page(request, "scenes.html", house, "scenes", groups=groups, q=query, focus=focus,
                    open_all=bool(words) or focus is not None)

    @app.get("/scenes/new", response_class=HTMLResponse)
    def scene_new(request: Request, room: str = "", mode: str = "current") -> HTMLResponse:
        house = build_house(view)
        g = group_ref(house, room)
        m = mode if mode in ("current", "palette", "gradient") else "current"
        lights = g.lights if g else []
        drafts, picked = scene_drafts(lights, m)
        name = "New scene" if not g else (f"{g.name} {m}" if m != "current" else f"{g.name} now")[:32]
        return page(request, "scene_edit.html", house, "scenes", g=g, sc=None, mode=m, lights=lights,
                    room_q=f"{g.bridge.slug}/{g.id}" if g else "", ours=True, used_by=[], stored_ls=None,
                    palette=PALETTE, drafts=drafts, picked=picked, default_name=name)

    @app.get("/scenes/{bridge}/{sid}/edit", response_class=HTMLResponse)
    def scene_edit(request: Request, bridge: str, sid: str) -> HTMLResponse:
        house = build_house(view)
        b = bridge_or_404(house, bridge)
        sc = next((x for x in b.scenes if x.id == sid), None)
        if sc is None:
            raise HTTPException(status_code=404, detail="unknown scene")
        g = sc.home
        stored = control.read_scene(b.id, sc.id) if control is not None and b.id in writable else None
        ours = bool(stored) and control is not None and control.owns(b.id, Class.scenes, sc.id, stored or {})
        ls = (stored or {}).get("lightstates")
        return page(request, "scene_edit.html", house, "scenes", g=g, sc=sc, mode="current", lights=sc.lights,
                    room_q=f"{b.slug}/{g.id}" if g else "", ours=ours, used_by=_used_by(view, b.id, sc.id),
                    stored_ls=ls if isinstance(ls, Mapping) else None, palette=PALETTE,
                    drafts=scene_drafts(sc.lights, "current", ls if isinstance(ls, Mapping) else None)[0],
                    picked=[], default_name=sc.name)

    # ---------------------------------------------------------------- effects
    @app.get("/effects", response_class=HTMLResponse)
    def effects_page(request: Request, tab: str = "run", room: str = "", light: str = "") -> HTMLResponse:
        house = build_house(view)
        t = tab if tab in fx.TABS else "run"
        g = group_ref(house, room)
        lt = None
        if not g and "/" in light:
            lb, _, lid = light.partition("/")
            b0 = house.bridge(lb)
            lt = next((x for x in b0.lights if x.id == lid), None) if b0 else None
        b = g.bridge if g else (house.bridge(lt.bid) if lt else None)
        picked = [x.id for x in (g.lights if g else [lt] if lt else []) if x.streamable]
        # the effect routes exist only alongside `control` (create_app): without it, or off writable_bridges, the
        # page is read-only even when the engine lists the bridge
        fx_br = effects.bridges() if effects is not None else frozenset()
        fx_wr = fx_br & writable if effects is not None and control is not None else frozenset()
        # a bridge off effects_bridges has no engine to read: the page says so instead of asking it, and
        # the write routes keep refusing it as before
        off = effects is not None and b is not None and b.id not in fx_br
        fx_off = [x.name for x in house.bridges if x.id in fx_wr] if off else None
        names = {f"{x.bid}/{x.id}": x.name for x in house.lights}
        ops = _fx_ops()
        rows = [fx.row_view(op, {k.split("/", 1)[1]: v for k, v in names.items()
                                 if k.startswith(f"{op.get('bridge_id')}/")}) for op in ops]
        live_rows, recent_rows = fx.split_rows(rows)
        # the Run tab's bar renders from the server's op: a host effect still offering Stop on these
        # lights shows running with Stop & restore after a reload, never "Start" over a live effect
        bar = next((r for r in rows if b is not None and r.bridge_id == b.id and r.residency == "host"
                    and "stop" in r.actions and set(r.lights) & set(picked)), None)
        # Stop acts on the whole op: when it drives lights this page does not show (a light page), the bar names
        # them and says how many Stop restores
        bar_who = bar_stop = ""
        if bar is not None and b is not None and not set(bar.lights) <= {x.id for x in (g.lights if g else [lt] if lt else [])}:
            n = len(bar.lights)
            bar_who = f"{n} light{'' if n == 1 else 's'}: " + ", ".join(names.get(f"{b.id}/{x}", f"light {x}") for x in bar.lights)
            bar_stop = f"Stop & restore all {n} lights"
        # only the Bridge-stored tab lists sequences (each listing is a bridge read under the writer's lock)
        with page_reads():
            seqs = [fx.sequence_view(d) for d in effects.sequences(b.id)] \
                if t == "bridge" and effects is not None and b and not off else []
        rules_free = next((r.usable for r in capacity_rows(b.capabilities) if r.cls == "rules"), None) if b else None
        q = f"room={g.bridge.slug}/{g.id}" if g else (f"light={b.slug}/{lt.id}" if lt and b else "")
        return page(request, "effects.html", house, "effects", tab=t, g=g, lt=lt, b=b, q=q, picked=picked,
                    fx_wr=fx_wr, fx_off=fx_off, rows=rows, live_rows=live_rows, recent_rows=recent_rows, bar=bar, bar_who=bar_who, bar_stop=bar_stop, seqs=seqs, rules_free=rules_free,
                    swatches=fx.swatches(PALETTE), budget=fx.BUDGET_CMDS_S, names=names, fx_badge=fx.BADGE,
                    since=fx.since, seq_name_max=SEQUENCE_NAME_MAX)

    # ---------------------------------------------------------------- capacity
    @app.get("/capacity", response_class=HTMLResponse)
    def capacity(request: Request) -> HTMLResponse:
        house = build_house(view)
        meters = [(b, b.capabilities is not None, capacity_rows(b.capabilities)) for b in house.bridges]
        return page(request, "capacity.html", house, "capacity", meters=meters)

    # ---------------------------------------------------------------- bridge overview + advanced
    @app.get("/bridge/{bridge_id}", response_class=HTMLResponse)
    def bridge(request: Request, bridge_id: str) -> Response:
        house = build_house(view)
        b = bridge_or_404(house, bridge_id)
        if bridge_id != b.slug:  # the id form (and any other spelling) lands on the slug page
            return RedirectResponse(u(f"/bridge/{b.slug}"), status_code=307)
        return page(request, "bridge.html", house, "devices", b=b, live=b.capabilities is not None,
                    rows=capacity_rows(b.capabilities), counts=House([b]).counts())

    @app.get("/bridge/{bridge_id}/advanced", response_class=HTMLResponse)
    def advanced(request: Request, bridge_id: str) -> HTMLResponse:
        house = build_house(view)
        b = bridge_or_404(house, bridge_id)
        tables = {cls: _badge_rows(view, b.id, cls) for cls in ADVANCED_CLASSES}
        return page(request, "advanced.html", house, "devices", b=b, tables=tables)

    # ---------------------------------------------------------------- json + static
    @app.get("/health")
    def health() -> JSONResponse:
        return JSONResponse(view.health())

    @app.get("/api/state")
    def state() -> JSONResponse:
        return JSONResponse(view.state())

    @app.get("/api/events")
    async def light_events() -> Response:
        """Light state as the cache has it after each bridge event (text/event-stream). Async, and the
        stream is an async generator: an open browser holds no threadpool token."""
        if events is None:
            return _secure(JSONResponse({"error": "no event stream (offline)"}, status_code=404))
        q = events.subscribe()
        return StreamingResponse(events.stream(q), media_type="text/event-stream",
                                 headers={"X-Accel-Buffering": "no"})

    @app.get("/static/app.js")
    def app_js(v: str = "") -> Response:
        return assets.response("app.js", "text/javascript", v)

    @app.get("/static/style.css")
    def style(v: str = "") -> Response:
        return assets.response("style.css", "text/css", v)

    @app.get("/static/favicon.svg")
    def favicon(v: str = "") -> Response:
        return assets.response("favicon.svg", "image/svg+xml", v)

    @app.get("/favicon.ico")
    def favicon_ico() -> RedirectResponse:
        return RedirectResponse(u("/static/favicon.svg"), status_code=308)

    @app.get("/static/fonts/{name}")
    def font(name: str, v: str = "") -> Response:
        if name not in _FONTS:
            raise HTTPException(status_code=404)
        return assets.response(f"fonts/{name}", "font/woff2", v)

    if control is not None:
        _write_routes(app, control, csrf_token, refresh)
        if programs is not None:
            _program_routes(app, programs)
        if effects is not None:
            _effects_routes(app, effects, view, control.writable())
        if obligations is not None:
            _obligation_routes(app, obligations, control.writable())

        if cleanup is not None:
            _cleanup_routes(app, cleanup)
        if pin is not None:
            _pin_routes(app, pin, view)
    return app


def csp_for(css: str) -> str:
    """CSP for an HTML page: the base policy plus the sha256 of its one generated `<style>` block
    (bridge-derived colours as classes; nothing bridge-supplied reaches it, see `paint_css`)."""
    digest = base64.b64encode(hashlib.sha256(css.encode()).digest()).decode()
    return CSP.replace("style-src 'self'", f"style-src 'self' 'sha256-{digest}'")


def _write_routes(app: FastAPI, control: DirectControl, csrf_token: str,
                  refresh: Callable[..., None] | None = None) -> None:
    from hue_bridge_ui.control import DiscardPartial, RevertFailed, TryFailed, WriteFailed, WriteRefused, receipt_to_json

    status_of = {"OWNERSHIP": 403, "CONFIRM": 428, "DIVERGED": 409, "CAPACITY": 507, "MISSING": 404,
                 "DEPENDENCY": 409}

    def run(request: Request, fn: Callable[[DirectControl], Receipt]) -> Response:
        dc = control.as_principal(request.state.principal)  # the receipt records the caller
        try:
            receipt = fn(dc)
        except DiscardPartial as e:  # Discard: the lights another app changed are left; the rest are back
            return _refusal(409, e.code.value, e.reason, e.detail, changed=e.changed, restored=e.restored)
        except WriteRefused as e:
            # a typed name that does not match is the client's input, 400; the writer's own
            # CONFIRM (no canonical confirmation at all) stays 428
            st = 400 if e.reason == "delete_needs_typed_name" else status_of.get(e.code.value, 400)
            return _refusal(st, e.code.value, e.reason, e.detail)
        except TryFailed as e:  # the accepted ops stay revertible under the partial receipt
            return _refusal(502, "BRIDGE", e.reason, e.receipt_id, failed=e.failed, unsure=e.unsure,
                            revertible=e.revertible, refused=e.refused)
        except RevertFailed as e:  # Discard: name what is not back
            return _refusal(502, "BRIDGE", e.reason, e.receipt_id, not_back=e.not_back)
        except WriteFailed as e:
            return _refusal(502, "BRIDGE", e.reason, e.receipt_id)
        if refresh is not None and any(o.kind.value != "modify" or o.addr.cls is Class.scenes
                                       or o.addr.subpath not in (("state",), ("action",)) for o in receipt.ops):
            # a created/edited/deleted scene, a renamed device: shows on the next load (a light's own settings need
            # the lights re-read too)
            refresh(receipt.bridge_id, lights=any(o.addr.cls is Class.lights and o.addr.subpath != ("state",)
                                                          for o in receipt.ops))
        return _secure(JSONResponse({"receipt": receipt_to_json(receipt)}))

    async def body(request: Request) -> dict[str, Any]:
        try:
            data = await request.json()
        except ValueError:
            raise HTTPException(status_code=400, detail="json body required") from None
        if not isinstance(data, dict):
            raise HTTPException(status_code=400, detail="json object required")
        return data

    def state_kw(b: Mapping[str, Any]) -> dict[str, Any]:
        extra = sorted(set(b) - {"on", "bri", "ct", "xy", "transitiontime"})
        if extra:  # an unknown key is a client bug, never silently dropped
            raise HTTPException(status_code=400, detail=f"unknown keys {extra}")
        return dict(b)

    @app.get("/api/csrf")
    def csrf() -> JSONResponse:
        return JSONResponse({"csrf": csrf_token, "header": CSRF_HEADER})

    @app.post("/api/write/light/{bridge_id}/{light}")
    async def w_light(request: Request, bridge_id: str, light: str) -> Response:
        b = await body(request)
        return await run_in_threadpool(run, request, lambda dc: dc.set_light(bridge_id, light, **state_kw(b)))

    @app.post("/api/write/identify/{bridge_id}/{light}")
    async def w_identify(request: Request, bridge_id: str, light: str) -> Response:
        return await run_in_threadpool(run, request, lambda dc: dc.identify(bridge_id, light))

    @app.post("/api/write/group/{bridge_id}/{group}")
    async def w_group(request: Request, bridge_id: str, group: str) -> Response:
        b = await body(request)
        return await run_in_threadpool(run, request, lambda dc: dc.set_group(bridge_id, group, **state_kw(b)))

    @app.post("/api/write/recall/{bridge_id}/{group}/{scene}")
    async def w_recall(request: Request, bridge_id: str, group: str, scene: str) -> Response:
        return await run_in_threadpool(run, request, lambda dc: dc.recall_scene(bridge_id, group, scene))

    @app.post("/api/write/scene/{bridge_id}")
    async def w_scene_create(request: Request, bridge_id: str) -> Response:
        b = await body(request)
        return await run_in_threadpool(run, request, lambda dc: dc.create_scene(bridge_id, b.get("name", ""), b.get("lights", []),
                                                        b.get("lightstates")))

    @app.post("/api/write/scene/{bridge_id}/{scene}")
    async def w_scene_edit(request: Request, bridge_id: str, scene: str) -> Response:
        b = await body(request)
        return await run_in_threadpool(run, request, lambda dc: dc.edit_scene(bridge_id, scene, name=b.get("name"), lights=b.get("lights"),
                                                      lightstates=b.get("lightstates")))

    @app.post("/api/write/scene/{bridge_id}/{scene}/delete")
    async def w_scene_delete(request: Request, bridge_id: str, scene: str) -> Response:
        """the body carries the scene's NAME, typed. The writer wants its own canonical
        confirmation, given only once the name matches; ownership and every referrer (foreign ->
        403 `reverse_ref`, ours outside the plan -> 409 `DEPENDENCY`) stay the writer's to refuse."""
        b = await body(request)
        typed = b.get("confirm")
        if not isinstance(typed, str):
            return _refusal(400, "CONFIRM", "delete_needs_typed_name", "type the scene's name to delete it")
        # the name is checked against the same read whose tag the delete pins (control.delete_scene)
        want = f"delete {canonical(Address(Class.scenes, scene))}"
        return await run_in_threadpool(run, request,
                                       lambda dc: dc.delete_scene(bridge_id, scene, confirm=want, name=typed))

    @app.post("/api/write/try/{bridge_id}")
    async def w_try(request: Request, bridge_id: str) -> Response:
        """the draft on the real lights, one plan, one receipt. Discard = the revert route."""
        b = await body(request)
        if set(b) != {"lightstates"}:
            raise HTTPException(status_code=400, detail="expected {lightstates}")
        return await run_in_threadpool(run, request, lambda dc: dc.try_lights(bridge_id, b["lightstates"]))

    @app.post("/api/write/duplicate/{bridge_id}/{scene}")
    async def w_scene_dup(request: Request, bridge_id: str, scene: str) -> Response:
        b = await body(request)
        name = b.get("name")
        return await run_in_threadpool(run, request, lambda dc: dc.duplicate_scene(bridge_id, scene, name=name))

    @app.post("/api/write/revert/{bridge_id}/{receipt_id}")
    async def w_revert(request: Request, bridge_id: str, receipt_id: str) -> Response:
        return await run_in_threadpool(run, request, lambda dc: dc.revert(bridge_id, receipt_id))

    # ---- device settings (WriteKind.device_config): one route per DirectControl method
    def only(b: Mapping[str, Any], keys: AbstractSet[str], need: AbstractSet[str] = frozenset()) -> dict[str, Any]:
        extra, missing = sorted(set(b) - keys), sorted(need - set(b))
        if extra or missing:  # an unknown or missing key is a client bug, never silently dropped
            raise HTTPException(status_code=400, detail=f"unknown keys {extra}" if extra else f"missing {missing}")
        return dict(b)

    @app.post("/api/write/config/light/{bridge_id}/{light}/name")
    async def c_light_name(request: Request, bridge_id: str, light: str) -> Response:
        b = only(await body(request), {"name"}, {"name"})
        return await run_in_threadpool(run, request, lambda dc: dc.rename_light(bridge_id, light, b["name"]))

    @app.post("/api/write/config/light/{bridge_id}/{light}/startup")
    async def c_light_startup(request: Request, bridge_id: str, light: str) -> Response:
        b = only(await body(request), {"mode", "configured", "customsettings"}, {"mode"})
        return await run_in_threadpool(run, request, lambda dc: dc.set_startup(bridge_id, light, **b))

    @app.post("/api/write/config/motion/{bridge_id}/{sensor}")
    async def c_motion(request: Request, bridge_id: str, sensor: str) -> Response:
        b = only(await body(request), {"sensitivity", "ledindication", "on"})
        return await run_in_threadpool(run, request, lambda dc: dc.set_motion_config(bridge_id, sensor, **b))

    @app.post("/api/write/config/lightlevel/{bridge_id}/{sensor}")
    async def c_lightlevel(request: Request, bridge_id: str, sensor: str) -> Response:
        b = only(await body(request), {"tholddark", "tholdoffset"})
        return await run_in_threadpool(run, request, lambda dc: dc.set_lightlevel_config(bridge_id, sensor, **b))

    @app.post("/api/write/config/wall/{bridge_id}/{sensor}")
    async def c_wall(request: Request, bridge_id: str, sensor: str) -> Response:
        b = only(await body(request), {"devicemode"}, {"devicemode"})
        return await run_in_threadpool(run, request, lambda dc: dc.set_wall_mode(bridge_id, sensor, b["devicemode"]))

    @app.post("/api/write/config/sensor/{bridge_id}/{sensor}/name")
    async def c_sensor_name(request: Request, bridge_id: str, sensor: str) -> Response:
        b = only(await body(request), {"name"}, {"name"})
        return await run_in_threadpool(run, request, lambda dc: dc.rename_sensor(bridge_id, sensor, b["name"]))


def _program_routes(app: FastAPI, programs: ProgramControl) -> None:
    """POST /api/write/program/* (inside the write guard: same-origin + CSRF). Install refuses while
    the gate is closed; uninstall is the receipt revert (the writer's flow) and stays available."""
    from hue_bridge_ui.control import WriteFailed, WriteRefused, receipt_to_json

    status_of = {"OWNERSHIP": 403, "DIVERGED": 409, "CAPACITY": 507, "MISSING": 404, "DEPENDENCY": 409, "SHAPE": 400}

    def run(fn: Callable[[], Receipt]) -> Response:
        try:
            receipt = fn()
        except WriteRefused as e:
            return _refusal(status_of.get(e.code.value, 400), e.code.value, e.reason, e.detail)
        except CompileError as e:
            return _refusal(422, e.reason.value, prog.reason_words(e.reason.value), e.detail)
        except WriteFailed as e:
            return _refusal(502, "BRIDGE", e.reason, e.receipt_id)
        return _secure(JSONResponse({"receipt": receipt_to_json(receipt)}))

    @app.post("/api/write/program/{bridge_id}/install")
    async def p_install(request: Request, bridge_id: str) -> Response:
        try:
            data = await request.json()
        except ValueError:
            return _refusal(400, "SHAPE", "json_body", "json body required")
        if not isinstance(data, dict) or set(data) - {"source", "digest", "ack_conflicts"} \
                or not isinstance(data.get("digest"), str):
            return _refusal(400, "SHAPE", "body_keys", "expected {source, digest, ack_conflicts?}")
        ack = data.get("ack_conflicts", [])
        if not isinstance(ack, list) or not all(isinstance(x, str) for x in ack) or len(ack) > 250:
            return _refusal(400, "SHAPE", "ack_conflicts", "ack_conflicts is a list of rule ids")
        if not programs.install_enabled:  # the gate answers before the body is even parsed as a program
            return _refusal(403, "OWNERSHIP", "install_gated",
                            "programmer installs are switched off until the 3a hardening lands")
        try:
            source = from_json(data.get("source"))
        except ModelError as e:
            return _refusal(400, "SHAPE", "source", str(e))
        principal = request.state.principal
        return await run_in_threadpool(run, lambda: programs.install(bridge_id, source, data["digest"], principal,
                                                                     ack_conflicts=ack))

    @app.post("/api/write/program/{bridge_id}/uninstall/{receipt_id}")
    async def p_uninstall(request: Request, bridge_id: str, receipt_id: str) -> Response:
        principal = request.state.principal
        return await run_in_threadpool(run, lambda: programs.uninstall(bridge_id, receipt_id, principal))


def _effects_routes(app: FastAPI, engine: EffectsEngine, view: StateView, writable: frozenset[str]) -> None:
    """POST /api/write/effects/* (inside the one write guard: same-origin + CSRF; routes under the write
    prefix). Every refusal answers in words (`fx.refusal_words`) and sends nothing. The principal is the one
    Caddy pinned; system-initiated actions are the engine's own (`system:<reason>`)."""
    from hue_bridge_ui.control import receipt_to_json
    from hue_bridge_ui.writer.errors import WriteFailed, WriteRefused, WriteUnverified

    status_of = {"OWNERSHIP": 403, "CAPACITY": 507, "MISSING": 404, "DEPENDENCY": 409, "SHAPE": 400, "CONFIRM": 409}

    def refuse(st: int, code: str, reason: str, detail: str = "") -> Response:
        return _refusal(st, code, reason, detail, words=fx.refusal_words(reason, detail))

    def off_bridge(bridge_id: str) -> Response | None:
        # the same set the page uses (`fx_wr`): the engine's bridges AND the write guard's writable_bridges; a
        # bridge the page shows read-only refuses here too
        if bridge_id in engine.bridges() & writable:
            return None
        if bridge_id not in writable:
            return refuse(403, "OWNERSHIP", "bridge_not_writable", bridge_id)
        return refuse(403, "OWNERSHIP", "bridge_not_effects", bridge_id)

    def off_op(op_id: str) -> Response | None:
        # fail closed: an op the listing does not show (unknown, or dismissed) has no bridge to authorise against,
        # so nothing reaches the engine
        op = next((o for o in engine.ops() if str(o.get("op_id")) == op_id), None)
        if op is None:
            return refuse(404, "MISSING", "unknown_op", op_id)
        return off_bridge(str(op.get("bridge_id") or ""))

    def row_json(op: Mapping[str, Any]) -> dict[str, Any]:
        """The op and its Running row as the page shows it (the page updates the row from this, no reload)."""
        hb = build_house(view).bridge(str(op.get("bridge_id") or ""))
        rv = fx.row_view(op, {lt.id: lt.name for lt in hb.lights} if hb is not None else None)
        return {"op": dict(op), "row": rv.state, "tone": rv.tone, "actions": list(rv.actions), "recent": rv.recent}

    def running_n() -> int:
        """The live count the header pill, the Running tab and its heading show: every answer
        carries it, so the page's counters follow each Start and Stop in place, from the same ops as the rows."""
        return fx.running_count(engine.ops())

    def run(fn: Callable[[], Any], **extra: Any) -> Response:
        try:
            out = fn()
        except WriteRefused as e:
            return refuse(status_of.get(e.code.value, 409), e.code.value, e.reason, e.detail)
        except CompileError as e:  # a sequence the bridge cannot hold: refused before any write
            return _refusal(422, e.reason.value, e.reason.value, e.detail,
                            words=f"Not stored: {prog.reason_words(e.reason.value)}. Nothing was sent.")
        except WriteFailed as e:
            return _refusal(502, "BRIDGE", e.reason, e.receipt_id, words=f"The bridge rejected it ({e.reason}).")
        if isinstance(out, Receipt):
            return _secure(JSONResponse({"receipt": receipt_to_json(out), **extra, "fx_n": running_n()}))
        if isinstance(out, Mapping):
            return _secure(JSONResponse({**row_json(out), "fx_n": running_n()}))
        return _secure(JSONResponse({"ok": True, "fx_n": running_n()}))

    async def body(request: Request) -> dict[str, Any] | Response:
        try:
            data = await request.json()
        except ValueError:
            return refuse(400, "SHAPE", "effect_spec", "json body required")
        return data if isinstance(data, dict) else refuse(400, "SHAPE", "effect_spec", "json object required")

    def parse(data: dict[str, Any], want: Residency) -> tuple[Target, Effect] | Response:
        if set(data) - {"bridge_id", "lights", "spec", "name"} or not isinstance(data.get("lights", []), list):
            return refuse(400, "SHAPE", "effect_spec", "expected {bridge_id, lights, spec}")
        try:
            target = Target(str(data.get("bridge_id")), tuple(str(x) for x in data.get("lights", [])))
            spec = effect_from_json(data.get("spec"))
            if residency(spec) is not want:
                raise EffectError(f"{want.value} effects only here")
            target.check(want)
        except EffectError as e:
            if "1..10" in str(e):
                return refuse(400, "SHAPE", "too_many_lights")
            return refuse(400, "SHAPE", "effect_spec", str(e))
        return target, spec

    @app.post("/api/write/effects/run")
    async def fx_run(request: Request) -> Response:
        data = await body(request)
        if isinstance(data, Response):
            return data
        parsed = parse(data, Residency.host)
        if isinstance(parsed, Response):
            return parsed
        target, spec = parsed
        if (no := off_bridge(target.bridge_id)) is not None:
            return no
        # the page disables them; a hand-made POST naming a plug or a non-streaming light is still refused here
        hb = build_house(view).bridge(target.bridge_id)
        bl = {lt.id: lt for lt in (hb.lights if hb is not None else [])}
        bad = [bl[x].name if x in bl else f"light {x}" for x in target.lights if x not in bl or not bl[x].streamable]
        if bad:
            return refuse(400, "SHAPE", "not_streamable", ", ".join(bad))
        principal = request.state.principal
        return await run_in_threadpool(run, lambda: engine.start(target.bridge_id, target.lights, spec, principal))

    @app.post("/api/write/effects/{op_id}/stop")
    async def fx_stop(request: Request, op_id: str) -> Response:
        if (no := off_op(op_id)) is not None:
            return no
        principal = request.state.principal
        return await run_in_threadpool(run, lambda: engine.stop(op_id, principal))

    @app.post("/api/write/effects/{op_id}/restore")
    async def fx_restore(request: Request, op_id: str) -> Response:
        if (no := off_op(op_id)) is not None:
            return no
        principal = request.state.principal
        return await run_in_threadpool(run, lambda: engine.restore(op_id, principal))

    @app.post("/api/write/effects/{op_id}/dismiss")
    async def fx_dismiss(request: Request, op_id: str) -> Response:
        if (no := off_op(op_id)) is not None:
            return no
        principal = request.state.principal
        return await run_in_threadpool(run, lambda: engine.dismiss(op_id, principal))

    @app.post("/api/write/effects/clear")
    async def fx_clear(request: Request) -> Response:
        """Clear all: dismiss every clean stop ("stopped, lights restored") on a bridge this page writes.
        A dismiss removes Hue Bridge UI's record of the row only; it sends nothing to a bridge. Rows that still need a
        decision are never touched."""
        principal = request.state.principal
        allowed = engine.bridges() & writable

        done: list[str] = []

        def clear() -> None:
            for op in engine.ops():
                if str(op.get("bridge_id") or "") in allowed and fx.row_view(op).recent:
                    engine.dismiss(str(op.get("op_id")), principal)
                    done.append(str(op.get("op_id")))

        try:
            await run_in_threadpool(clear)
        except WriteRefused as e:  # the rows dismissed before the refusal are gone: say which
            return _refusal(status_of.get(e.code.value, 409), e.code.value, e.reason, e.detail,
                            words=fx.refusal_words(e.reason, e.detail), cleared=done, fx_n=running_n())
        # the same errors `run` answers; the answer still names the rows cleared, each worded for
        # what it is: unverified is not a rejection, and a local failure says only what was cleared
        # (a timeout after a request left may have reached a bridge)
        except WriteUnverified as e:
            return _refusal(502, "BRIDGE", e.reason, e.receipt_id,
                            words=f"The bridge did not confirm it ({e.reason}).", cleared=done, fx_n=running_n())
        except WriteFailed as e:
            return _refusal(502, "BRIDGE", e.reason, e.receipt_id, words=f"The bridge rejected it ({e.reason}).",
                            cleared=done, fx_n=running_n())
        except (OSError, sqlite3.Error) as e:
            return _refusal(500, "LOCAL", "local_write", type(e).__name__,
                            words=f"Hue Bridge UI could not finish clearing ({type(e).__name__}). "
                                  f"Cleared: {', '.join(done) or 'none'}.", cleared=done, fx_n=running_n())
        return _secure(JSONResponse({"cleared": done, "fx_n": running_n()}))

    @app.post("/api/write/effects/sequence/install")
    async def fx_seq_install(request: Request) -> Response:
        data = await body(request)
        if isinstance(data, Response):
            return data
        parsed = parse(data, Residency.bridge)
        if isinstance(parsed, Response):
            return parsed
        target, spec = parsed
        if (no := off_bridge(target.bridge_id)) is not None:
            return no
        name = str(data.get("name") or "Sequence")[:SEQUENCE_NAME_MAX].rstrip() or "Sequence"
        principal = request.state.principal
        assert isinstance(spec, Sequence)
        # the answer names the sequence as stored ("Sequence" when the field was empty)
        return await run_in_threadpool(run, lambda: engine.install_sequence(target.bridge_id, name, spec, principal),
                                       name=name)

    @app.post("/api/write/effects/sequence/{bridge_id}/{receipt_id}/start")
    async def fx_seq_start(request: Request, bridge_id: str, receipt_id: str) -> Response:
        if (no := off_bridge(bridge_id)) is not None:
            return no
        principal = request.state.principal
        return await run_in_threadpool(run, lambda: engine.start_sequence(bridge_id, receipt_id, principal))

    @app.get("/api/effects/sequences/{bridge_id}")
    def fx_seq_list(bridge_id: str) -> Response:
        """Read only: each installed sequence's running mark as the Bridge-stored tab renders it. The open tab asks
        after a sequence that does not loop has had time to finish on its own, so its row gets Start back in place.
        Sends nothing to a bridge."""
        if bridge_id not in engine.bridges() & writable:
            return refuse(404, "MISSING", "bridge_not_effects", bridge_id)
        with page_reads():
            seqs = [fx.sequence_view(d) for d in engine.sequences(bridge_id)]
        return _secure(JSONResponse({"sequences": [{"receipt_id": q.receipt_id, "running": q.running, "op_id": q.op_id}
                                                   for q in seqs], "fx_n": running_n()}))

    @app.post("/api/write/effects/sequence/{bridge_id}/{receipt_id}/uninstall")
    async def fx_seq_uninstall(request: Request, bridge_id: str, receipt_id: str) -> Response:
        if (no := off_bridge(bridge_id)) is not None:
            return no
        principal = request.state.principal
        return await run_in_threadpool(run, lambda: engine.uninstall_sequence(bridge_id, receipt_id, principal))


def _obligation_routes(app: FastAPI, obl: ObligationControl, writable: frozenset[str]) -> None:
    """POST /api/write/effects/obligations/<id>/{restore,ack}: retry or acknowledge ONE open restore
    obligation of a closed effect, in-server (same write guard: same-origin + CSRF; the principal Caddy pinned is who).
    `ack` takes `{"why": "..."}` and writes nothing to the bridge; both are journaled."""
    from hue_bridge_ui.writer.errors import WriteFailed, WriteRefused

    def refuse(st: int, code: str, reason: str, detail: str = "") -> Response:
        return _refusal(st, code, reason, detail, words=fx.refusal_words(reason, detail))

    def gate(oid: str) -> Response | None:
        bid = obl.bridge_of(oid)
        if bid is None:  # fail closed: unknown, already restored or acked
            return refuse(404, "MISSING", "not_restorable", oid)
        return None if bid in writable else refuse(403, "OWNERSHIP", "bridge_not_writable", bid)

    def run(fn: Callable[[], Any]) -> Response:
        try:
            out = fn()
        except KeyError as e:
            return refuse(404, "MISSING", "not_restorable", str(e.args[0]) if e.args else "")
        except WriteRefused as e:
            return refuse(409, e.code.value, e.reason, e.detail)
        except WriteFailed as e:
            return _refusal(502, "BRIDGE", e.reason, e.receipt_id, words=f"The bridge rejected it ({e.reason}).")
        return _secure(JSONResponse(out if isinstance(out, Mapping) else {"ok": True}))

    @app.post("/api/write/effects/obligations/{oid}/restore")
    async def obl_restore(request: Request, oid: str) -> Response:
        if (no := gate(oid)) is not None:
            return no
        principal = request.state.principal
        return await run_in_threadpool(run, lambda: obl.restore(oid, principal))

    @app.post("/api/write/effects/obligations/{oid}/ack")
    async def obl_ack(request: Request, oid: str) -> Response:
        if (no := gate(oid)) is not None:
            return no
        try:
            data = await request.json()
        except ValueError:
            data = None
        why = data.get("why") if isinstance(data, dict) else None
        if not isinstance(why, str) or not why.strip():
            return refuse(400, "SHAPE", "ack_needs_why")
        principal = request.state.principal
        return await run_in_threadpool(run, lambda: obl.ack(oid, principal, why))


def _pin_routes(app: FastAPI, pin: Callable[[str, str, bool], None], view: StateView) -> None:
    """POST /api/write/pin/<bridge>/<group> `{"pinned": bool}`, inside the one write guard (same-origin +
    CSRF). A pin is a Hue Bridge UI preference: this writes the pins table only and sends nothing to a bridge, so a
    read-only bridge's rooms pin like any other."""

    @app.post("/api/write/pin/{bridge}/{gid}")
    async def w_pin(request: Request, bridge: str, gid: str) -> Response:
        try:
            data = await request.json()
        except ValueError:
            data = None
        if not isinstance(data, dict) or set(data) != {"pinned"} or not isinstance(data["pinned"], bool):
            return _refusal(400, "SHAPE", "body_keys", 'expected {"pinned": true|false}')
        house = build_house(view)
        b = house.bridge(bridge)
        g = house.group(b.slug, gid) if b is not None else None
        if b is None or g is None:
            return _refusal(404, "MISSING", "unknown_group", f"{bridge}/{gid}")
        await run_in_threadpool(pin, b.id, g.id, data["pinned"])
        return _secure(JSONResponse({"pinned": data["pinned"], "bridge": b.slug, "group": g.id, "name": g.name}))


def _cleanup_routes(app: FastAPI, door: Door) -> None:
    """the foreign-delete door's routes, inside the write guard. Dry run is read-only
    and open to every principal (it stores the list server-side, recording who ran it); execute is the
    owner's only (`HUE_BRIDGE_UI_OWNER`; anyone else -> 403) and names a stored list, the ticked row keys, the digest
    and the typed text."""
    from hue_bridge_ui.writer.errors import WriteFailed, WriteRefused
    from hue_bridge_ui.writer.journal import receipt_to_json

    status_of = {"OWNERSHIP": 403, "CONFIRM": 428, "DIVERGED": 409, "MISSING": 404, "DEPENDENCY": 409,
                 "SHAPE": 400}

    def run(fn: Callable[[], Any]) -> Response:
        try:
            out = fn()
        except WriteRefused as e:
            return _refusal(status_of.get(e.code.value, 400), e.code.value, e.reason, e.detail)
        except WriteFailed as e:
            return _refusal(502, "BRIDGE", e.reason, e.receipt_id)
        if isinstance(out, Receipt):
            return _secure(JSONResponse({"receipt": receipt_to_json(out)}))
        return _secure(JSONResponse(out.as_json()))

    @app.post("/api/write/cleanup/{bridge_id}/dryrun")
    async def c_dryrun(request: Request, bridge_id: str) -> Response:
        principal = request.state.principal
        return await run_in_threadpool(run, lambda: door.dry_run(bridge_id, principal))

    @app.get("/api/cleanup/list/{list_id}")
    async def c_list(list_id: str) -> Response:
        return await run_in_threadpool(run, lambda: door.load(list_id))

    @app.post("/api/write/cleanup/execute")
    async def c_execute(request: Request) -> Response:
        try:
            data = await request.json()
        except ValueError:
            return _refusal(400, "SHAPE", "json_body", "json body required")
        if not isinstance(data, dict) or set(data) != {"list_id", "ticked", "digest", "confirm"} \
                or not all(isinstance(data[k], str) for k in ("list_id", "digest", "confirm")) \
                or not isinstance(data["ticked"], list) or not all(isinstance(x, str) for x in data["ticked"]):
            return _refusal(400, "SHAPE", "body_keys", "expected {list_id, ticked: [cls/id], digest, confirm}")
        principal = request.state.principal
        return await run_in_threadpool(run, lambda: door.execute(data["list_id"], data["ticked"], data["digest"],
                                                                 data["confirm"], principal))


def _secure(resp: Response) -> Response:
    if "content-security-policy" not in resp.headers:
        resp.headers["Content-Security-Policy"] = CSP
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["Referrer-Policy"] = "no-referrer"
    if resp.headers.get("Cache-Control") != IMMUTABLE:  # only a versioned static URL is cacheable
        resp.headers["Cache-Control"] = "no-store"
    return resp
