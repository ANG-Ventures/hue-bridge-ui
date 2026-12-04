"""Effects page tidy in a real browser: Bridge-stored's Install is on screen at every size and
a new sequence shows under Installed in place; Running rows follow each answer in place and clean stops move
under Recent, which Clear all empties; the picked room is one line with Change room; swatch names and
the skip link. Fixture house + FakeEngine (tests/web/test_effects_bar_browser.py): nothing reaches a bridge.
Skipped where Playwright or its Chromium is not installed.
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from typing import Any

import pytest

pw = pytest.importorskip("playwright.sync_api")

from tests.web.test_effects_bar_browser import Site, site  # noqa: E402,F401  (the fixture-house server)
from tests.web.test_effects_ui import CANDLE, MIDDLE  # noqa: E402

SIZES = [(390, 844), (820, 1180), (1280, 800)]
BRIDGE_TAB = "/effects?tab=bridge&room=middle/82"


@pytest.fixture
def browser(site: Site) -> Iterator[Any]:  # noqa: F811
    with pw.sync_playwright() as p:
        try:
            br = p.chromium.launch()
        except Exception as e:  # noqa: BLE001
            pytest.skip(f"no Chromium for Playwright: {str(e).splitlines()[0]}")
        pages: list[Any] = []

        def open_page(path: str, w: int = 390, h: int = 844) -> Any:
            pg = br.new_page(viewport={"width": w, "height": h})
            pg.errors, pg.navs = [], []
            pg.on("pageerror", lambda e: pg.errors.append(str(e)))
            pg.on("framenavigated", lambda f: pg.navs.append(f.url) if f == pg.main_frame else None)
            pg.goto(site.url + path)
            pg.wait_for_function("window.__hue_bridge_ui && window.__hue_bridge_ui.ready")
            pages.append(pg)
            return pg

        yield open_page
        for pg in pages:
            assert pg.errors == []
        br.close()


def _op(op_id: str, **over: Any) -> dict[str, Any]:
    return {"op_id": op_id, "residency": "host", "bridge_id": MIDDLE, "lights": ["8"], "spec": CANDLE,
            "started_at": time.time() - 120, "reconnects": 0, "restore": {}, "close_reason": None, **over}


def _quiet(pg: Any, ms: int = 3000) -> None:
    url, n = pg.url, len(pg.navs)
    pg.wait_for_timeout(ms)
    assert pg.url == url and len(pg.navs) == n, pg.navs


@pytest.mark.parametrize(("w", "h"), SIZES)
def test_install_is_on_screen_without_scrolling(browser: Any, w: int, h: int) -> None:
    pg = browser(BRIDGE_TAB, w, h)
    assert pg.evaluate("scrollY") == 0
    bb = pg.locator("#fxseqbar button[type=submit]").bounding_box()
    assert bb is not None and 0 <= bb["y"] and bb["y"] + bb["height"] <= h, (w, h, bb)
    assert pg.evaluate("document.documentElement.scrollWidth") == w


def test_installed_sequence_shows_in_place_with_receipt_link_and_undo(site: Site, browser: Any) -> None:  # noqa: F811
    pg = browser(BRIDGE_TAB)
    for i in (0, 3):
        pg.locator("#fxseq .fxpal .pal").nth(i).click()
    pg.click("#fxseqbar button[type=submit]")
    pg.wait_for_selector(".fxseqs > .fxrow[data-rid]")
    _quiet(pg)
    note = pg.locator("#fxseqbar .wnote")
    assert note.inner_text().startswith("Installed ") and note.locator("a").inner_text() == "See the receipt"
    assert pg.inner_text("#toast .msg") == "Installed sequence" and pg.locator("#toast .undo").is_visible()
    row = pg.locator(".fxseqs > .fxrow").first
    assert "2 steps" in row.inner_text() and row.locator("[data-fx=seqstart]").is_visible()
    assert pg.locator("[data-f=noseq]").is_hidden()
    assert pg.locator("#fxseq .fxsteps li").count() == 0  # the draft empties for the next sequence
    row.locator("[data-fx=seqstart]").click()  # the new row works without a reload
    pg.wait_for_selector(".fxseqs > .fxrow [data-fx=stop]")
    assert row.locator(".fxstate").inner_text() == "running"
    assert [c[0] for c in site.engine.calls] == ["install", "seqstart"]
    pg.click("#toast .undo")  # the start's Undo: stop & restore, the row goes back to Start
    pg.wait_for_selector(".fxseqs > .fxrow [data-fx=seqstart]")


def test_install_undo_removes_the_row(site: Site, browser: Any) -> None:  # noqa: F811
    pg = browser(BRIDGE_TAB)
    for i in (1, 2):
        pg.locator("#fxseq .fxpal .pal").nth(i).click()
    pg.click("#fxseqbar button[type=submit]")
    pg.wait_for_selector(".fxseqs > .fxrow[data-rid]")
    pg.click("#toast .undo")
    pg.wait_for_function("() => !document.querySelector('.fxseqs > .fxrow')")
    assert pg.locator("[data-f=noseq]").is_visible()
    assert [c[0] for c in site.engine.calls] == ["install", "uninstall"]


def test_running_rows_update_in_place_and_clear_all_empties_recent(site: Site, browser: Any) -> None:  # noqa: F811
    site.engine.op_list += [_op("op-live", state="running"),
                            _op("op-clean", state="closed", close_reason="stopped", restore={"8": "ok"}),
                            _op("op-failed", state="closed", close_reason="stopped", restore={"8": "failed"})]
    pg = browser("/effects?tab=running")
    assert pg.locator("details.fxrecent").evaluate("d => !d.open && !d.hidden")
    pg.click("[data-list=main] [data-op=op-live] [data-fx=stop]")
    pg.wait_for_selector("[data-list=recent] [data-op=op-live]", state="attached")
    _quiet(pg)
    assert pg.inner_text("#toast .msg") == "Restored 1 light" and pg.inner_text("#toast .undo") == "Run again"
    assert pg.locator("[data-f=nrecent]").inner_text() == "2 stopped, lights restored"
    assert pg.locator("[data-f=none]").is_hidden()  # the restore-failed row still needs a decision
    assert pg.locator("[data-list=main] [data-op=op-failed] [data-fx=restore]").count() == 1
    pg.click("details.fxrecent > summary")
    pg.click("[data-list=recent] [data-op=op-live] [data-fx=again]")  # Run again: back under Running
    pg.wait_for_selector("[data-list=main] .fxrow [data-fx=stop]")
    assert pg.locator("[data-f=nrecent]").inner_text() == "1 stopped, lights restored"
    pg.click("[data-fx-clear]")
    pg.wait_for_function("() => document.querySelector('details.fxrecent').hidden")
    _quiet(pg, 500)
    assert pg.locator("[data-list=main] [data-op=op-failed]").count() == 1
    # the stopped run that Run again replaced on the page is still a clean stop in Hue Bridge UI's record: cleared too;
    # the new run is live and the restore-failed row needs a decision, so neither is touched
    assert sorted(c[1][0] for c in site.engine.calls if c[0] == "dismiss") == ["op-clean", "op-live"]


def test_sequence_with_an_empty_name_shows_the_stored_name(site: Site, browser: Any) -> None:  # noqa: F811
    """The server stores an empty name as "Sequence"; the row, the result line and
    the Undo message use that name, never the empty field."""
    pg = browser(BRIDGE_TAB)
    for i in (0, 3):
        pg.locator("#fxseq .fxpal .pal").nth(i).click()
    pg.fill("#fxseq [name=name]", "")
    pg.click("#fxseqbar button[type=submit]")
    pg.wait_for_selector(".fxseqs > .fxrow[data-rid]")
    assert pg.locator(".fxseqs > .fxrow .nm").first.inner_text() == "Sequence"
    assert pg.locator("#fxseqbar .wnote").inner_text().startswith("Installed Sequence.")
    pg.click("#toast .undo")
    pg.wait_for_function("() => !document.querySelector('.fxseqs > .fxrow')")
    assert pg.locator("#fxseqbar .wnote").inner_text() == "Undone: Sequence was uninstalled."


def test_clear_all_refused_part_way_removes_exactly_the_cleared_rows(site: Site, browser: Any) -> None:  # noqa: F811
    """The refusal answer names the rows cleared before it; the page drops exactly
    those and shows the refusal."""
    from hue_bridge_ui.writer.errors import Code, WriteRefused

    site.engine.op_list += [_op(f"op-{k}", state="closed", close_reason="stopped", restore={"8": "ok"}) for k in "abc"]
    real = site.engine.dismiss
    order: list[str] = []

    def dismiss(op_id: str, principal: str) -> None:
        order.append(op_id)
        if len(order) == 2:
            raise WriteRefused(Code.MISSING, "no_such_op", op_id)
        real(op_id, principal)

    site.engine.dismiss = dismiss  # type: ignore[method-assign]
    pg = browser("/effects?tab=running")
    pg.click("details.fxrecent > summary")
    pg.click("[data-fx-clear]")
    pg.wait_for_function("() => { const n = document.querySelector('details.fxrecent .wnote'); return n && !n.hidden; }")
    left = pg.eval_on_selector_all("[data-list=recent] > .fxrow", "rs => rs.map(r => r.dataset.op)")
    assert sorted(left) == sorted(order[1:] + [k for k in ("op-a", "op-b", "op-c") if k not in order])
    assert order[0] not in left and len(left) == 2
    assert pg.locator("details.fxrecent .wnote.bad").inner_text() == "Refused (no_such_op). Nothing was sent."
    assert pg.locator("[data-f=nrecent]").inner_text() == "2 stopped, lights restored"


def test_change_room_reveals_the_chips(browser: Any) -> None:
    pg = browser("/effects?tab=run&room=middle/82")
    assert pg.locator(".fxroompick .fxrooms").is_hidden()
    top = pg.locator("#fxrun .lightpick").bounding_box()
    assert top is not None and top["y"] < 400  # the light picker is no longer under 25 chips on a phone
    pg.click(".fxroompick > summary")
    assert pg.locator(".fxroompick .fxrooms").is_visible()


def test_picked_swatch_names_print_under_the_row(browser: Any) -> None:
    pg = browser("/effects?tab=run&room=middle/82")
    names = pg.locator("[data-for=candle] .palname")
    assert names.inner_text() == "Candle"
    pg.locator("[data-for=candle] .pal").nth(0).click()
    first = pg.locator("[data-for=candle] .pal").nth(0).get_attribute("aria-label")
    assert names.inner_text() == first


def test_skip_link_is_the_first_tab_stop(browser: Any) -> None:
    pg = browser("/room/middle/89")
    pg.keyboard.press("Tab")
    assert pg.evaluate("document.activeElement.textContent") == "Skip to content"
    assert pg.locator("a.skip").bounding_box()["y"] >= 0  # visible while focused
    pg.keyboard.press("Enter")
    assert pg.evaluate("document.activeElement.id") == "main"


def test_running_counters_follow_start_and_stop_in_place(site: Site, browser: Any) -> None:  # noqa: F811
    # the heading, the Running tab badge and the header pill follow the rows, no reload
    site.engine.op_list.append(_op("op-one", state="running"))
    pg = browser("/effects?tab=running")
    assert pg.inner_text("[data-f=fxrun]") == "1 driving lights now" and pg.inner_text("[data-f=fxtab]") == "1"
    pg.click("[data-list=main] [data-op=op-one] [data-fx=stop]")
    pg.wait_for_selector("[data-list=recent] [data-op=op-one]", state="attached")
    _quiet(pg, 500)
    assert pg.inner_text("[data-f=fxrun]") == "0 driving lights now"
    assert pg.locator("[data-f=fxtab]").is_hidden() and pg.locator("[data-f=none]").is_visible()
    pill = pg.locator(".fx-pill")
    assert pill.locator("[data-f=fxn]").inner_text() == "0" and "live" not in (pill.get_attribute("class") or "")
    assert pill.is_hidden()  # no "0 effects running" chip
    pg.click("details.fxrecent > summary")
    pg.click("[data-list=recent] [data-op=op-one] [data-fx=again]")
    pg.wait_for_selector("[data-list=main] .fxrow [data-fx=stop]")
    assert pg.inner_text("[data-f=fxrun]") == "1 driving lights now" and pg.inner_text("[data-f=fxtab]") == "1"
    assert pill.locator("[data-f=fxn]").inner_text() == "1" and "live" in (pill.get_attribute("class") or "")
    assert pill.is_visible()


def test_a_sequence_that_finishes_on_its_own_gets_start_back(site: Site, browser: Any) -> None:  # noqa: F811
    # a sequence that does not loop disarms itself; the open row follows without navigating
    spec = {"kind": "sequence", "steps": [{"xy": [0.6, 0.38], "bri": 254}, {"xy": [0.2, 0.3], "bri": 254}],
            "dwell_s": 2, "fade_s": 0, "order": "sequence", "loop": False, "target_group": "82"}
    site.engine.seqs.append({"bridge_id": MIDDLE, "receipt_id": "rc-once", "name": "Once", "spec": spec,
                             "running": False})
    pg = browser(BRIDGE_TAB)
    row = pg.locator(".fxseqs > .fxrow[data-rid=rc-once]")
    row.locator("[data-fx=seqstart]").click()
    row.locator("[data-fx=stop]").wait_for()
    url, n = pg.url, len(pg.navs)
    seq = next(s for s in site.engine.seqs if s["receipt_id"] == "rc-once")
    seq["running"] = False  # the bridge disarms the helper after its last step; the op stays open until reconcile
    # the server refuses Start while the op is open, so the row keeps Stop past an ask
    pg.wait_for_timeout(6000)
    assert row.locator("[data-fx=stop]").count() == 1 and row.locator("[data-fx=seqstart]").count() == 0
    _close_seq(site, seq)
    row.locator("[data-fx=seqstart]").wait_for(timeout=15000)
    assert row.locator(".fxstate").count() == 0 and row.locator(".wnote").inner_text() == "Finished on its own."
    assert pg.url == url and len(pg.navs) == n
    assert [c[0] for c in site.engine.calls] == ["seqstart"]  # asking sent nothing


def _close_seq(site: Site, seq: dict[str, Any]) -> None:
    # reconcile closes the op of a sequence the bridge disarmed
    for op in site.engine.op_list:
        if op["op_id"] == seq.get("op_id"):
            op.update(state="closed", close_reason="finished")
    seq.pop("op_id", None)


def test_a_sequence_already_running_when_the_tab_opens_gets_start_back(site: Site, browser: Any) -> None:  # noqa: F811
    # a row the page opened as running is watched too, not only one started from this tab
    spec = {"kind": "sequence", "steps": [{"xy": [0.6, 0.38], "bri": 254}, {"xy": [0.2, 0.3], "bri": 254}],
            "dwell_s": 1, "fade_s": 0, "order": "sequence", "loop": False, "target_group": "82"}
    site.engine.seqs.append({"bridge_id": MIDDLE, "receipt_id": "rc-once", "name": "Once", "spec": spec,
                             "running": False})
    site.engine.start_sequence(MIDDLE, "rc-once", "ace")  # started elsewhere (another tab, the CLI)
    pg = browser(BRIDGE_TAB)
    row = pg.locator(".fxseqs > .fxrow[data-rid=rc-once]")
    assert row.locator("[data-fx=stop]").count() == 1
    url, n = pg.url, len(pg.navs)
    seq = next(s for s in site.engine.seqs if s["receipt_id"] == "rc-once")
    seq["running"] = False
    _close_seq(site, seq)
    row.locator("[data-fx=seqstart]").wait_for(timeout=15000)
    assert row.locator(".fxstate").count() == 0 and row.locator(".wnote").inner_text() == "Finished on its own."
    assert pg.url == url and len(pg.navs) == n
    assert [c[0] for c in site.engine.calls] == ["seqstart"]  # only the setup's start; the tab sent nothing


def test_a_looping_sequence_running_when_the_tab_opens_is_not_watched(site: Site, browser: Any) -> None:  # noqa: F811
    spec = {"kind": "sequence", "steps": [{"xy": [0.6, 0.38], "bri": 254}, {"xy": [0.2, 0.3], "bri": 254}],
            "dwell_s": 1, "fade_s": 0, "order": "sequence", "loop": True, "target_group": "82"}
    site.engine.seqs.append({"bridge_id": MIDDLE, "receipt_id": "rc-loop", "name": "Loop", "spec": spec,
                             "running": False})
    site.engine.start_sequence(MIDDLE, "rc-loop", "ace")
    pg = browser(BRIDGE_TAB)
    assert pg.locator(".fxseqs > .fxrow[data-rid=rc-loop]").get_attribute("data-once") is None
