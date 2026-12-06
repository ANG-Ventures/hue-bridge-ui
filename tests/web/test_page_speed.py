"""Hue Bridge UI page speed, offline over the 10-19 fixtures.

* static URLs carry a content hash and are cached immutable; HTML stays no-store; a changed file gets a new URL
* bridge reads per GET, counted on a fake writer behind the real ProgramControl + HueV1RulesBackend +
      SequenceService: at most one per request, none while a kept view is under 5 s old, a write forgets it, and
      the kill switch (HUE_BRIDGE_UI_PAGE_VIEW_MAX_AGE_S=0) reads fresh every time; the plan page is always fresh
* the per-bridge rule index gives every device the same room as the full walk
* `_all_bands` once per scene per request on /scenes; Home's limited cards equal the full list's first six
* a relay address (host.docker.internal, loopback) is never printed as the bridge's address
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import shutil
import threading
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

import hue_bridge_ui.backend.hue_v1_rules as hv1
import hue_bridge_ui.web.app as appmod
from hue_bridge_ui.backend.hue_v1_rules import HueV1RulesBackend
from hue_bridge_ui.backend.hue_v1_rules.compiler import compile_automation
from hue_bridge_ui.config import load
from hue_bridge_ui.control.automation import ProgramControl
from hue_bridge_ui.control.sequence import SequenceService
from hue_bridge_ui.core.receipts import Receipt
from hue_bridge_ui.runtime import Runtime
from hue_bridge_ui.web import model
from hue_bridge_ui.web.app import IMMUTABLE, PRINCIPAL_HEADER, SECRET_HEADER, create_app
from hue_bridge_ui.writer.errors import Code, WriteRefused
from tests._fixtures import FIXTURES, HOUSE_ENV
from tests.web.test_web import _offline_root

MIDDLE = "EC5EEDFFFEAF55DC"  # Middle, slug `middle`
DIMMER, MOTION = "60", "3"
SECRET = "s" * 32
H = {"host": "ui.example", SECRET_HEADER: SECRET, PRINCIPAL_HEADER: "ace"}
W = {**H, "origin": "https://ui.example"}


class _Reader:
    def __init__(self, dump: dict[str, Any]) -> None:
        self.dump, self.reads, self.our_token = dump, 0, "tok-hue_bridge_ui"

    def full(self) -> dict[str, Any]:
        self.reads += 1
        return self.dump

    def capabilities(self) -> dict[str, Any]:
        return {}


class _Store:
    def created_rows(self) -> list[tuple[str, str, str, str]]:
        return []

    def all_rows(self) -> list[tuple[str, str, str]]:
        return []

    def get(self, rid: str) -> Receipt | None:
        return None

    def adoption(self, *a: Any) -> None:
        return None


class _Allow:
    def check_effects(self, bridge_id: str) -> None:
        return None


class FakeWriter:
    """What the backend's read path and the sequence listing touch; `reader.reads` counts full bridge reads."""

    def __init__(self, dump: dict[str, Any]) -> None:
        self.bridge_id, self.sched_token = MIDDLE, ""
        self.reader, self.store, self.allowlist = _Reader(dump), _Store(), _Allow()
        self.lock = threading.RLock()

    def revert(self, receipt_id: str, principal: str) -> Receipt:
        raise WriteRefused(Code.MISSING, "fake", receipt_id)


class _Ops:
    def open_ops(self, bridge_id: str) -> list[dict[str, Any]]:
        return []


class FakeStream:
    def __init__(self, w: FakeWriter) -> None:
        self.w, self.v2, self.bridge_id = w, type("V2", (), {"store": _Ops()})(), MIDDLE
        self._lock = threading.RLock()


class Effects:
    """The EffectsEngine seam over the real SequenceService (its own backend instance, as the runtime wires it)."""

    def __init__(self, svc: SequenceService) -> None:
        self.svc = svc

    def bridges(self) -> frozenset[str]:
        return frozenset({MIDDLE})

    def ops(self) -> list[dict[str, Any]]:
        return []

    def sequences(self, bridge_id: str) -> list[dict[str, Any]]:
        return self.svc.sequences(bridge_id)


class Control:
    def writable(self) -> frozenset[str]:
        return frozenset({MIDDLE})


@dataclass
class Rig:
    c: TestClient
    w: FakeWriter
    rt: Runtime
    backend: HueV1RulesBackend
    now: list[float]

    def reads(self, path: str) -> int:
        before = self.w.reader.reads
        r = self.c.get(path, headers=H)
        assert r.status_code == 200, (path, r.text[:300])
        return self.w.reader.reads - before


def _runtime(tmp: Path, root: Path) -> Iterator[Runtime]:
    (tmp / "secret").write_text(SECRET + "\n")
    settings = load({**HOUSE_ENV, "HUE_BRIDGE_UI_SECRET_FILE": str(tmp / "secret"), "HUE_BRIDGE_UI_SOCKET": str(tmp / "s.sock"),
                     "HUE_BRIDGE_UI_DB": str(tmp / "state.db")}, offline=root)
    with Runtime(settings) as rt:
        rt.start_offline(settings.offline)  # type: ignore[arg-type]
        yield rt


@pytest.fixture
def rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Rig]:
    monkeypatch.delenv(hv1.PAGE_VIEW_ENV, raising=False)
    now = [1000.0]
    monkeypatch.setattr(hv1, "_clock", lambda: now[0])
    hv1.forget_views()
    for rt in _runtime(tmp_path, _offline_root(tmp_path, poison=False)):
        dump = json.loads((FIXTURES / "192.0.2.201" / "v1_full.json").read_text())
        w = FakeWriter(dump)
        backend = HueV1RulesBackend({MIDDLE: w})  # type: ignore[dict-item]
        pc = ProgramControl(rt, compile_fn=compile_automation, backend=backend, writable=frozenset({MIDDLE}))
        svc = SequenceService(HueV1RulesBackend({MIDDLE: w}), {MIDDLE: FakeStream(w)})  # type: ignore[dict-item]
        app = create_app(rt, secret=SECRET.encode(), principals=frozenset({"ace"}),
                         allowed_hosts=frozenset({"ui.example"}), control=Control(),  # type: ignore[arg-type]
                         programs=pc, effects=Effects(svc))  # type: ignore[arg-type]
        yield Rig(TestClient(app), w, rt, backend, now)
    hv1.forget_views()


# the pages of the audit's slow group, on the writable bridge
KEPT = {"accessory": f"/devices/middle/dimmer/{DIMMER}", "motion": f"/devices/middle/motion/{MOTION}",
        "programmer": f"/program/middle/{DIMMER}", "programs": "/automations?bridge=middle",
        "effects_bridge": "/effects?tab=bridge&room=middle/81"}
PLAN = f"/program/middle/{DIMMER}/plan?g=82&b1_short_release=toggle"
RUN = "/effects?tab=run&room=middle/81"


# ---------------------------------------------------------------- bridge reads per GET

@pytest.mark.parametrize("name", sorted(KEPT))
def test_one_read_per_page_then_none_while_the_view_is_under_5s(rig: Rig, name: str) -> None:
    path = KEPT[name]
    assert rig.reads(path) == 1  # nothing kept yet: one read for the whole page (was 1 to 3)
    rig.now[0] += 4.9
    assert rig.reads(path) == 0  # the view read 4.9 s ago serves
    rig.now[0] += 0.2
    assert rig.reads(path) == 1  # 5.1 s: read fresh again


def test_pages_share_one_kept_view_across_backends(rig: Rig) -> None:
    """The programmer's backend and the sequence service's backend share the writer's kept view."""
    assert rig.reads(KEPT["programmer"]) == 1
    assert rig.reads(KEPT["effects_bridge"]) == 0
    assert rig.reads(KEPT["programs"]) == 0
    assert rig.reads(KEPT["accessory"]) == 0


def test_effects_run_tab_never_reads_the_bridge(rig: Rig) -> None:
    hv1.forget_views()
    assert rig.reads(RUN) == 0
    assert rig.reads("/effects?tab=running") == 0


def test_the_plan_page_is_always_one_fresh_read(rig: Rig) -> None:
    """The plan is the preview Install compares against: one read, never a kept view, and it keeps nothing."""
    assert rig.reads(KEPT["programmer"]) == 1
    assert rig.reads(PLAN) == 1
    assert rig.reads(PLAN) == 1
    hv1.forget_views()
    assert rig.reads(PLAN) == 1
    assert rig.reads(KEPT["programmer"]) == 1  # the plan's fresh read was not kept for pages


def test_a_write_request_forgets_the_kept_view(rig: Rig) -> None:
    assert rig.reads(KEPT["accessory"]) == 1
    assert rig.reads(KEPT["accessory"]) == 0
    tok = rig.c.get("/api/csrf", headers=H).json()["csrf"]
    c = rig.c
    url = f"/api/write/effects/{'op-x'}/dismiss"
    r = c.post(url, headers={**W, "x-hue-bridge-ui-csrf": tok})  # refused: unknown op
    assert r.status_code == 404
    assert rig.reads(KEPT["accessory"]) == 1  # the page right after a write reads the bridge


def test_a_backend_write_forgets_the_kept_view_even_when_it_raises(rig: Rig) -> None:
    assert rig.reads(KEPT["accessory"]) == 1
    rc = Receipt("rc_x", MIDDLE, "auto:x", "2026-12-01T00:00:00", "ace", ())
    with pytest.raises(WriteRefused):
        rig.backend.uninstall(rc)
    assert rig.reads(KEPT["accessory"]) == 1


def test_backend_writes_take_their_arguments_by_keyword_and_still_forget(rig: Rig) -> None:
    """The `_forgets` wrapper passes arguments through unchanged: install(plan=...) / uninstall(receipt=...) reach the
    write's body (no TypeError from the wrapper) and the bridge's kept view is still dropped."""
    class _Plan:
        bridge_id = MIDDLE

        @property
        def ops(self) -> Any:
            raise LookupError("install body reached")

    assert rig.reads(KEPT["accessory"]) == 1
    with pytest.raises(LookupError, match="install body reached"):
        rig.backend.install(plan=_Plan())  # type: ignore[arg-type]
    assert rig.reads(KEPT["accessory"]) == 1
    rc = Receipt("rc_x", MIDDLE, "auto:x", "2026-12-01T00:00:00", "ace", ())
    with pytest.raises(WriteRefused):
        rig.backend.uninstall(receipt=rc)
    assert rig.reads(KEPT["accessory"]) == 1


def test_a_read_that_started_before_a_forget_is_not_kept(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    orig = rig.w.reader.full

    def racing() -> dict[str, Any]:
        hv1.forget_views()  # a write lands while the page's read is in flight
        return orig()
    monkeypatch.setattr(rig.w.reader, "full", racing)
    assert rig.reads(KEPT["accessory"]) == 1
    monkeypatch.setattr(rig.w.reader, "full", orig)
    assert rig.reads(KEPT["accessory"]) == 1  # the in-flight read was not kept


def test_writes_never_use_a_kept_view(rig: Rig) -> None:
    """Outside `page_reads()` (install, preview, budget, uninstall) every view is a fresh read."""
    assert rig.reads(KEPT["accessory"]) == 1
    before = rig.w.reader.reads
    rig.backend.view(MIDDLE)
    rig.backend.inspect(MIDDLE)
    assert rig.w.reader.reads - before == 2


@pytest.mark.parametrize("value", ["0", "-3", "junk"])
def test_kill_switch_reads_fresh_every_time(rig: Rig, monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv(hv1.PAGE_VIEW_ENV, value)
    for path in KEPT.values():
        assert rig.reads(path) == 1, path
        assert rig.reads(path) == 1, path  # still one per request: the view is passed down, not re-read
    assert rig.reads(RUN) == 0


def test_page_view_age_is_capped_at_5s(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(hv1.PAGE_VIEW_ENV, "60")
    assert hv1.page_view_max_age() == 5.0
    monkeypatch.setenv(hv1.PAGE_VIEW_ENV, "2.5")
    assert hv1.page_view_max_age() == 2.5
    monkeypatch.delenv(hv1.PAGE_VIEW_ENV)
    assert hv1.page_view_max_age() == 5.0


# ---------------------------------------------------------------- static caching

def _assets(html: str) -> list[str]:
    return re.findall(r'(?:href|src)="(/static/[^"]+)"', html)


def _v_is_the_body_hash(url: str, body: bytes) -> bool:
    return url.split("?v=", 1)[1] == hashlib.sha256(body).hexdigest()[:16]


def test_static_urls_carry_a_hash_and_are_immutable_html_is_no_store(rig: Rig) -> None:
    page = rig.c.get("/", headers=H)
    assert page.headers["cache-control"] == "no-store"
    urls = _assets(page.text)
    assert sorted(u.split("?")[0] for u in urls) == ["/static/app.js", "/static/favicon.svg", "/static/style.css"]
    for u in urls:
        assert re.fullmatch(r"/static/[a-z.]+\?v=[0-9a-f]{16}", u), u
        r = rig.c.get(u, headers=H)
        assert r.status_code == 200 and r.headers["cache-control"] == IMMUTABLE, u
        assert _v_is_the_body_hash(u, r.content), u
        assert r.headers["x-content-type-options"] == "nosniff"
        bare = rig.c.get(u.split("?")[0], headers=H)  # no version, or a stale one: never cached
        assert bare.headers["cache-control"] == "no-store" and bare.content == r.content
        assert rig.c.get(u.split("?")[0] + "?v=0000000000000000", headers=H).headers["cache-control"] == "no-store"
    css = rig.c.get(next(u for u in urls if "style.css" in u), headers=H).text
    # relative to /static/style.css, so they resolve under an add-on path prefix too
    fonts = ["/static/" + f for f in re.findall(r"url\(([^)]+)\)", css)]
    assert len(fonts) == 5 and all(re.fullmatch(r"/static/fonts/[a-z0-9-]+\.woff2\?v=[0-9a-f]{16}", f) for f in fonts)
    for f in fonts:
        fr = rig.c.get(f, headers=H)
        assert fr.headers["cache-control"] == IMMUTABLE and _v_is_the_body_hash(f, fr.content), f
    assert rig.c.get("/health", headers=H).headers["cache-control"] == "no-store"


def test_a_changed_static_file_gets_a_new_url(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    static = tmp_path / "static"
    shutil.copytree(appmod._STATIC, static)
    monkeypatch.setattr(appmod, "_STATIC", static)
    for rt in _runtime(tmp_path, _offline_root(tmp_path, poison=False)):
        c = TestClient(create_app(rt, secret=SECRET.encode(), principals=frozenset({"ace"}),
                                  allowed_hosts=frozenset({"ui.example"})))
        before = _assets(c.get("/capacity", headers=H).text)
        (static / "app.js").write_bytes((static / "app.js").read_bytes() + b"\n// changed\n")
        font = static / "fonts" / "outfit-400.woff2"
        font.write_bytes(font.read_bytes() + b"\0")
        after = _assets(c.get("/capacity", headers=H).text)
        js0, js1 = (next(u for u in x if "app.js" in u) for x in (before, after))
        css0, css1 = (next(u for u in x if "style.css" in u) for x in (before, after))
        assert js0 != js1 and css0 != css1  # a font change re-versions the stylesheet that names it
        assert next(u for u in after if "favicon" in u) == next(u for u in before if "favicon" in u)
        r = c.get(js1, headers=H)
        assert r.content.endswith(b"// changed\n") and r.headers["cache-control"] == IMMUTABLE
        assert c.get(js0, headers=H).headers["cache-control"] == "no-store"  # the old URL is not cached again


# ---------------------------------------------------------------- house and scene builds

def test_rule_index_gives_every_device_the_same_room(tmp_path: Path) -> None:
    for rt in _runtime(tmp_path, _offline_root(tmp_path, poison=False)):
        n = 0
        for b in model.build_house(rt).bridges:
            rules = rt.items(b.id, "rules")
            idx = model.rules_by_sensor(rules)
            for d in b.devices:
                ids = [i for i, _ in d.entries]
                full = model.room_from_rules(d.name, ids, rules, b.groups)
                assert model.room_from_rules(d.name, ids, rules, b.groups, idx) == full == (d.room, d.room_by_name)
                n += 1
        assert n > 50


def test_rule_index_matches_the_full_walk_on_awkward_rules() -> None:
    """A rule naming two devices' sensors counts for both; `/sensors/50/` is not sensor 5; a bare `/sensors/5`
    (no field) and a disabled rule count for none; a rule naming two of ONE device's sensors counts once."""
    b = model.Bridge(id="X", name="X", slug="x", ip="", apiversion="", reachable=True, capabilities=None, meta={})
    groups = [model.Group(bid="X", id=g, name=n, type="Room", klass="", lights=[], bridge=b)
              for g, n in (("1", "Kitchen"), ("2", "Pantry"), ("3", "Hall"))]

    def rule(rid: str, sensors: list[str], group: str, status: str = "enabled") -> tuple[str, dict[str, Any]]:
        return rid, {"status": status, "conditions": [{"address": a} for a in sensors] + ["junk"],
                     "actions": [{"address": f"/groups/{group}/action"}]}
    rules = [rule("a", ["/sensors/5/state/x", "/sensors/7/state/x"], "1"), rule("b", ["/sensors/7/state/y"], "2"),
             rule("c", ["/sensors/50/state/x"], "3"), rule("d", ["/sensors/50/state/x"], "3"),
             rule("e", ["/sensors/5"], "3"), rule("f", ["/sensors/5/state/x"], "3", status="disabled"),
             rule("g", ["/sensors/8/state/x", "/sensors/9/state/x"], "2"), rule("h", ["/sensors/8/state/z"], "1")]
    idx = model.rules_by_sensor(rules)
    for ids in (["5"], ["7"], ["50"], ["5", "7"], ["8", "9"], ["9"], ["6"]):
        assert model.room_from_rules("Dimmer", ids, rules, groups, idx) == \
               model.room_from_rules("Dimmer", ids, rules, groups), ids
    assert model.room_from_rules("Dimmer", ["8", "9"], rules, groups, idx) == (None, True)  # g once, h once: a tie


def test_all_bands_runs_once_per_scene_per_request(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: Counter[int] = Counter()
    orig = model.Scene._all_bands

    def counted(self: model.Scene) -> list[model.Band] | None:
        seen[id(self)] += 1
        return orig(self)
    monkeypatch.setattr(model.Scene, "_all_bands", counted)
    assert rig.c.get("/scenes", headers=H).status_code == 200
    assert seen and max(seen.values()) == 1, seen.most_common(3)


def test_home_cards_limited_to_the_chips_shown_match_the_full_list(tmp_path: Path) -> None:
    for rt in _runtime(tmp_path, _offline_root(tmp_path, poison=False)):
        n = 0
        for g in model.build_house(rt).groups:
            full = model.scene_cards(g.scenes)
            for limit in (6, 1):
                short = model.scene_cards(g.scenes, limit)
                assert len(short) == len(full)
                assert [(c.sc.id, c.copies, c.cue, c.chip_cue, [s.id for s in c.steps]) for c in short[:limit]] == \
                       [(c.sc.id, c.copies, c.cue, c.chip_cue, [s.id for s in c.steps]) for c in full[:limit]]
            n += len(full)
        assert n > 100


# ---------------------------------------------------------------- bridge address

@pytest.mark.parametrize("ip,shown", [("192.0.2.201", "192.0.2.201"), ("host.docker.internal", ""),
                                      ("127.0.0.1", ""), ("::1", ""), ("", ""), ("::ffff:127.0.0.1", ""),
                                      ("::ffff:169.254.10.1", ""), ("::ffff:0.0.0.0", ""),
                                      ("::ffff:192.0.2.201", "::ffff:192.0.2.201")])
def test_own_address_leaves_a_relay_out(ip: str, shown: str) -> None:
    assert model.own_address({"ip": ip}) == shown


def test_pages_never_print_the_relay_address(rig: Rig) -> None:
    for m in rig.rt.cache.meta.values():
        m.ip = "host.docker.internal"
    for path in ("/bridge/middle", "/devices", f"/devices/middle/dimmer/{DIMMER}", "/devices/middle/light/8"):
        t = rig.c.get(path, headers=H).text
        assert "host.docker.internal" not in t and "no ip" not in t, path
