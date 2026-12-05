"""Shared fixtures: a fake bridge on TLS serving the invented fixture house (tests/fixtures/house-a), two raw keys."""

from __future__ import annotations

import gc
import json
import os
import sys
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from tests.harness.rig_target import fixture_stands_in

fixture_stands_in(os.environ, sys.argv)  # before any harness/_fixtures import: offline = the fixture's Middle
from tests._fixtures import HOUSE_ENV, load_v1  # noqa: E402
from tests.fakebridge import PKI, FakeBridge, make_pki, serve, synthetic_key  # noqa: E402

# the suite runs as the fixture house's deployment: its tests act as `ace` and `apollo` on `Hue Bridge UI`
for _k, _v in HOUSE_ENV.items():
    os.environ.setdefault(_k, _v)


@dataclass
class Live:
    fb: FakeBridge
    port: int
    pki: PKI
    keyfile: Path
    ours: str
    foreign: str
    bridge_id: str
    foreign_owner_token: str


def raw_dump(ip: str, ours: str, foreign: str) -> tuple[dict[str, Any], str]:
    """A fixture dump re-keyed the way the live bridge carries it: raw usernames, not tokens."""
    dump = json.loads(json.dumps(load_v1(ip)))
    wl = dump["config"]["whitelist"]
    owner = max({r["owner"] for r in dump["rules"].values()},
                key=lambda o: sum(r["owner"] == o for r in dump["rules"].values()))
    assert owner in wl
    dump = json.loads(json.dumps(dump).replace(owner, foreign))
    dump["config"]["whitelist"][ours] = {"name": "hue_bridge_ui#web"}
    dump["_capabilities"] = {"rules": {"total": 250, "available": 122},
                             "scenes": {"total": 200, "available": 4},
                             "resourcelinks": {"total": 64, "available": 50},
                             "notes": f"/api/{foreign}/x"}
    return dump, owner


@pytest.fixture(scope="session")
def pki_dir(tmp_path_factory: pytest.TempPathFactory) -> PKI:
    return make_pki(tmp_path_factory.mktemp("pki"), "EC5EEDFFFEAF55DC")


# ---------------------------------------------------------------- fd guard
# Web fixtures that built a `Runtime` and never closed it leaked ~4 SQLite fds per test; the full
# suite then hit EMFILE under `ulimit -n 1024`. Every fixture building one closes it (`with Runtime`),
# and these two guards keep it that way. The module guard covers EVERY test module: an
# allowlist only ever named the modules that had already leaked.
FD_SESSION_BUDGET = 50
FD_MODULE_BUDGET = 20
_FD_DIR = "/proc/self/fd" if os.path.isdir("/proc/self/fd") else "/dev/fd"


def open_fds() -> int:
    gc.collect()
    return len(os.listdir(_FD_DIR))


@pytest.fixture(scope="session", autouse=True)
def _fd_session_guard(request: pytest.FixtureRequest) -> Iterator[None]:
    start = open_fds()
    yield
    grown = open_fds() - start
    rep = request.config.pluginmanager.get_plugin("terminalreporter")
    if rep is not None:
        rep.write_line(f"fd guard: test session grew {grown} fds (budget {FD_SESSION_BUDGET})")
    assert grown <= FD_SESSION_BUDGET, f"test session leaked {grown} fds (budget {FD_SESSION_BUDGET})"


@pytest.fixture(scope="module", autouse=True)
def _fd_module_guard(request: pytest.FixtureRequest) -> Iterator[None]:
    rel = os.path.relpath(str(request.path), str(request.config.rootpath))
    start = open_fds()
    yield
    grown = open_fds() - start
    assert grown <= FD_MODULE_BUDGET, f"{rel} leaked {grown} fds (budget {FD_MODULE_BUDGET})"


@pytest.fixture
def live(tmp_path: Path, pki_dir: PKI) -> Iterator[Live]:
    ours, foreign = synthetic_key(), synthetic_key()
    dump, owner = raw_dump("192.0.2.201", ours, foreign)
    fb = FakeBridge(dump, ours)
    kf = tmp_path / "web.key"
    kf.write_text(ours + "\n")
    with serve(fb, pki_dir.leaf_cert, pki_dir.leaf_key) as port:
        yield Live(fb, port, pki_dir, kf, ours, foreign, "EC5EEDFFFEAF55DC", owner)


# ---------------------------------------------------------------- e2e options

def pytest_addoption(parser: pytest.Parser) -> None:
    g = parser.getgroup("hue_bridge_ui")
    g.addoption("--bridge", default=None, help="live bridge id for tests/e2e (must be in test_destructive_bridges)")
    g.addoption("--mode", default="dev", choices=("dev", "acceptance"),
                help="acceptance: a missing flag, a skipped test or the offline tier is a failure")
    g.addoption("--proxy", action="store_true", help="route every Hue Bridge UI write through the recording proxy")


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    if session.config.getoption("--mode") != "acceptance":
        return
    rep = session.config.pluginmanager.get_plugin("terminalreporter")
    skipped = len(rep.stats.get("skipped", [])) if rep is not None else 0
    if skipped:
        if rep is not None:
            rep.write_line(f"--mode acceptance: {skipped} skipped test(s) count as failures")
        session.exitstatus = pytest.ExitCode.TESTS_FAILED


# ---------------------------------------------------------------- browser tests must run in CI
# The `*_browser.py` files skip where Playwright or its Chromium is missing. CI sets
# HUE_BRIDGE_UI_REQUIRE_BROWSER=1, and there such a skip is a failure: a runner without a browser goes red,
# never green with the browser tests quietly not run. Other skips in those files are left alone.

def _no_browser_skip(nodeid: str, rep: pytest.TestReport | pytest.CollectReport) -> bool:
    if os.environ.get("HUE_BRIDGE_UI_REQUIRE_BROWSER") != "1" or not rep.skipped or hasattr(rep, "wasxfail"):
        return False
    if not nodeid.split("::")[0].endswith("_browser.py"):
        return False
    reason = str(rep.longrepr[2] if isinstance(rep.longrepr, tuple) else rep.longrepr).lower()
    return "playwright" in reason or "chromium" in reason


def _fail_it(rep: pytest.TestReport | pytest.CollectReport) -> None:
    reason = rep.longrepr[2] if isinstance(rep.longrepr, tuple) else rep.longrepr
    rep.outcome = "failed"
    rep.longrepr = f"HUE_BRIDGE_UI_REQUIRE_BROWSER=1: a browser test may not skip here ({reason})"


@pytest.hookimpl(hookwrapper=True)
def pytest_make_collect_report(collector: pytest.Collector) -> Iterator[None]:
    rep = (yield).get_result()
    if _no_browser_skip(rep.nodeid, rep):
        _fail_it(rep)


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item: pytest.Item, call: pytest.CallInfo[None]) -> Iterator[None]:
    rep = (yield).get_result()
    if _no_browser_skip(item.nodeid, rep):
        _fail_it(rep)


def live_tag(fb: Any, cls: Any, rid: str) -> str | None:
    """The ownership tag the fake bridge's resource carries now: the `expect_tag` a test passes when it
    writes one of OUR resources (`Op.expect_tag` is required on modify/delete)."""
    from hue_bridge_ui.core.address import Resource
    from hue_bridge_ui.core.tag import tag_of
    return tag_of(Resource(cls, rid, fb.dump[cls.value][rid]))
