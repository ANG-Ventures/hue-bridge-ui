"""No page a person sees shows the product's old name, read from the RENDERED pages.

Every page template is rendered against the fixture house through the routes the web tests already drive (the
offline runtime for every read page; the writable rig's install flow for the receipt page), and a template that no
route here renders fails the test, so a new page cannot slip past. Each response is reduced to what a person can
read: its text with the markup removed (so a name split by a tag is joined again) plus the text of the title,
aria-label, alt and placeholder attributes. Script and style bodies are left out. Each spelling is matched with
case ignored, on that text as rendered and with its whitespace removed.

The spellings come from the old-name section of the cut's deny list (`$PUBLIC_CUT_DENY`, which the cut's clean
gate sets, else the list in this checkout), where that list exists; elsewhere from the four plain spellings below,
built from parts so this file never carries them.
"""

from __future__ import annotations

import os
import re
from contextlib import contextmanager
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import jinja2
import pytest

from tests._fixtures import DEV_BRIDGE
from tests.compiler.test_install import R, r  # noqa: F401  (the RuleBridge + writer fixture)
from tests.web.test_addon_mode import INGRESS as ADDON_INGRESS
from tests.web.test_addon_mode import _client, _runtime
from tests.web.test_programmer import DIMMER_FULL, FORMS, _plan_form
from tests.web.test_programmer import _pc, _web  # noqa: F401  (the writable rig, as test_pins uses it)
from tests.web.test_ui_shell import DESIGN_ROUTES
from tests.web.test_web import ROUTES, serve_offline

REPO = Path(__file__).resolve().parents[2]
TEMPLATES = REPO / "hue_bridge_ui" / "web" / "templates"
DENY = Path(os.environ.get("PUBLIC_CUT_DENY") or REPO / "tools" / "public_cut" / "deny.txt")
OLD_SECTION = "# --- the product's old name"
_STEM, _TAIL = "hue", "ace"
FALLBACK = tuple(re.escape(_STEM + sep + _TAIL) for sep in ("", ".", "-", "_"))
ATTRS = frozenset({"title", "aria-label", "alt", "placeholder"})


def old_names() -> list[re.Pattern[str]]:
    """The old-name section of the deny list (plain = fixed string, `cs:` fixed, `re:` regex), case ignored."""
    if not DENY.is_file():
        return [re.compile(p, re.IGNORECASE) for p in FALLBACK]
    out, inside = [], False
    for raw in DENY.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if line.startswith("# ---"):
            inside = line.startswith(OLD_SECTION)
            continue
        if not inside or not line or line.startswith("#"):
            continue
        if line.startswith("re:"):
            pat = line[3:]
        elif line.startswith("cs:"):
            pat = re.escape(line[3:])
        else:
            pat = re.escape(line)
        out.append(re.compile(pat, re.IGNORECASE))
    assert out, "the deny list has no old-name section"
    return out


class _Readable(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.text: list[str] = []
        self.attrs: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in ("script", "style"):
            self._skip += 1
        self.attrs += [v for k, v in attrs if k in ATTRS and v]

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.attrs += [v for k, v in attrs if k in ATTRS and v]

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style") and self._skip:
            self._skip -= 1

    def handle_data(self, data: str) -> None:
        if not self._skip:
            self.text.append(data)


def readable(html: str) -> list[str]:
    """The page's text (text nodes joined as rendered, markup removed) and each listed attribute's text."""
    p = _Readable()
    p.feed(html)
    p.close()
    return ["".join(p.text), *p.attrs]


def old_name_hits(html: str, names: list[re.Pattern[str]]) -> list[str]:
    """`deny#<n>` for every old-name spelling a person could read on the page (never the matched text)."""
    found = set()
    for chunk in readable(html):
        for form in (chunk, re.sub(r"\s+", "", chunk)):
            found |= {f"deny#{i}" for i, rx in enumerate(names) if rx.search(form)}
    return sorted(found)


def page_templates() -> set[str]:
    return {p.name for p in TEMPLATES.glob("*.html") if not p.name.startswith("_") and p.name != "base.html"}


def _html_paths() -> list[str]:
    qs = {name: "&".join(f"{k}={v}" for k, vs in q.items() for v in (vs if isinstance(vs, list) else [vs]))
          for name, (_, q) in FORMS.items()}
    forms = [p for name, (path, _) in FORMS.items() for p in (path, f"{path}?{qs[name]}", f"{path}/plan?{qs[name]}")]
    extra = ["/bridge/front", "/bridge/middle", "/automations", "/automations?bridge=middle",
             "/automations/middle/source"]
    paths = [*ROUTES, *DESIGN_ROUTES, *forms, *extra]
    return list(dict.fromkeys(p for p in paths if not p.startswith(("/static/", "/api/", "/health"))))


# ---------------------------------------------------------------- the reduction itself

@pytest.mark.parametrize("planted", [
    "<h1>" + _STEM + "<small>." + _TAIL + "</small></h1>",
    "<p>" + _STEM.upper() + "<b>-</b>" + _TAIL.upper() + "</p>",
    '<a href="/" aria-label="' + _STEM + "_" + _TAIL + ' home">x</a>',
    '<img src="x.png" alt="' + _STEM + _TAIL + '"/>',
    '<input placeholder="' + _STEM.title() + "." + _TAIL + '">',
    "<span>" + _STEM + "</span>\n  <span>." + _TAIL + "</span>",
])
def test_a_planted_old_name_is_found_through_markup(planted: str) -> None:
    assert old_name_hits(f"<html><body>{planted}</body></html>", old_names())


@pytest.mark.parametrize("clean", [
    '<h1>Hue Bridge UI</h1><a aria-label="Hue Bridge UI, home" href="/">x</a>',
    "<script>var x = '" + _STEM + "." + _TAIL + "';</script><style>/* " + _STEM + _TAIL + " */</style><p>ok</p>",
    '<a href="https://' + _STEM + "." + _TAIL + '/">a link target is not shown</a>',
])
def test_text_a_person_cannot_read_passes(clean: str) -> None:
    assert old_name_hits(clean, old_names()) == []


# ---------------------------------------------------------------- every page template, rendered

def test_every_page_template_renders_without_the_old_name(tmp_path: Path, r: R,  # noqa: F811
                                                         monkeypatch: pytest.MonkeyPatch) -> None:
    names = old_names()
    rendered: dict[str, set[str]] = {}
    current: list[str] = [""]
    real = jinja2.Environment.get_template

    def recording(self: jinja2.Environment, name: Any, *a: Any, **kw: Any) -> jinja2.Template:
        rendered.setdefault(str(name), set()).add(current[0])
        return real(self, name, *a, **kw)

    monkeypatch.setattr(jinja2.Environment, "get_template", recording)
    bad: list[str] = []

    # its files and the rig's do not overlap (a short socket path)
    with contextmanager(serve_offline)(tmp_path, poison=False) as served:
        for path in _html_paths():
            current[0] = path
            resp = served.get(path)
            assert resp.status_code == 200, (path, resp.status_code, resp.text[:300])
            if resp.headers["content-type"].startswith("text/html"):
                bad += [f"{path}: {h}" for h in old_name_hits(resp.text, names)]

    # the receipt page needs an installed program: the writable rig's install flow, as the programmer tests run it
    c, h = _web(r)
    current[0] = "install"
    plan, src, digest = _plan_form(c, h, DIMMER_FULL)
    ack = re.search(r'name="ack" value="([0-9,]+)"', plan)
    body: dict[str, Any] = {"source": src, "digest": digest}
    if ack:
        body["ack_conflicts"] = ack.group(1).split(",")
    url = f"/api/write/program/{DEV_BRIDGE}/install"
    resp = c.post(url, json=body, headers=h)
    assert resp.status_code == 200, resp.text
    rid = resp.json()["receipt"]["receipt_id"]
    for path in (f"/automations/middle/receipt/{rid}", "/automations?bridge=middle", "/program/middle/60"):
        current[0] = path
        resp = c.get(path, headers=h)
        assert resp.status_code == 200, (path, resp.text[:300])
        bad += [f"{path}: {hit}" for hit in old_name_hits(resp.text, names)]

    # the Pair page is add-on mode only (HUE_BRIDGE_UI_HOME): the demo house under ingress, as the add-on crawl runs it
    with contextmanager(_runtime)(tmp_path, HUE_BRIDGE_UI_INGRESS="1", HUE_BRIDGE_UI_HOME=str(tmp_path / "addon")) as rt:
        current[0] = "/pair"
        resp = _client(rt).get("/pair", headers=ADDON_INGRESS)
        assert resp.status_code == 200, resp.text[:300]
        bad += [f"/pair: {hit}" for hit in old_name_hits(resp.text, names)]

    missing = page_templates() - set(rendered)
    assert not missing, f"page templates no route here renders: {sorted(missing)}"
    assert not bad, f"{len(bad)} pages show an old-name spelling (path: deny entry):\n" + "\n".join(bad[:60])
