"""Writer e2e rig: the writer under the recording proxy, on the dev bridge or on the
writable fake bridge (offline tier). The summary line is printed at the end of the session:

    0 unexplained; canaries 5/5 RED; injected foreign state write RED; tier=live

Live (`--bridge <id>`): `HUE_BRIDGE_UI_BRIDGES=<id>@<ip>`, `HUE_BRIDGE_UI_KEYFILE_<id>` (hue_bridge_ui#web),
`HUE_BRIDGE_UI_CANARY_KEYFILE_<id>` (hue_bridge_ui#canary), `HUE_BRIDGE_UI_WRITABLE_BRIDGES` and
`HUE_BRIDGE_UI_TEST_DESTRUCTIVE_BRIDGES` must both name the bridge (fail closed), and
`HUE_BRIDGE_UI_TOKEN_SALT_FILE` optionally. `--mode acceptance` additionally requires `--proxy` and
`--bridge`, and turns any skip into a failure.
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from hue_bridge_ui.bridge.client import DEFAULT_CA
from hue_bridge_ui.core.address import Address, Class, Resource
from hue_bridge_ui.core.receipts import OpKind, OpOutcome
from hue_bridge_ui.writer.allowlist import Allowlist
from tests._fixtures import DEV_BRIDGE
from hue_bridge_ui.writer.errors import WriteRefused
from hue_bridge_ui.writer.writer import BridgeWriter, Op, Plan, light_signature, restore_state
from tests.conftest import raw_dump
from tests.fakebridge import PKI, FakeBridge, make_pki, serve, synthetic_key
from tests.harness.recording_proxy import RecordingProxy, make_reader, serve_proxy
from tests.harness.snapshot import paced as _paced, read_retry, snapshot

from tests.e2e.rig import RESULTS  # one module object shared with the test file

TEST_LIGHT = "8"  # Sam's Closet Light on the dev bridge
_CLASSES = (Class.lights, Class.groups, Class.scenes, Class.rules, Class.schedules, Class.sensors,
            Class.resourcelinks)


@dataclass
class LiveRig:
    tier: str
    bridge_id: str
    ip: str
    port: int
    ca: Path
    web_key: Path
    canary_key: Path
    proxy: RecordingProxy | None
    proxy_port: int
    proxy_ca: Path
    w: BridgeWriter
    tmp: Path
    fb: FakeBridge | None = None
    injected_ts: set[float] = field(default_factory=set)

    def snapshot(self, *, lightstates: bool = False) -> dict[tuple[Class, str], Resource]:
        """One full read; `lightstates=True` adds a per-scene read (the full read omits them)."""
        full = snapshot(self.w.reader, lightstates=lightstates)
        return {(c, str(i)): Resource(c, str(i), b) for c in _CLASSES for i, b in (full.get(c.value) or {}).items()}

    def light(self, lid: str) -> dict[str, Any]:
        body = self.w.reader.get_class(f"lights/{lid}")
        return dict(body["state"])

    def writer(self, allowlist: Allowlist, store: str) -> BridgeWriter:
        """A second, independent writer (own journal + db) with a different allowlist (negatives)."""
        return BridgeWriter.open(self.ip, self.bridge_id, self.web_key, journal=self.tmp / f"journal-{store}" / "j.jsonl",
                                 db=self.tmp / f"state-{store}.db", allowlist=allowlist, ca_path=self.ca, port=self.port,
                                 write_via=("127.0.0.1", self.proxy_port, self.proxy_ca) if self.proxy else None)


def _need(name: str) -> str:
    v = os.environ.get(name)
    if not v:
        pytest.fail(f"--bridge live tier needs env {name}", pytrace=False)
    return str(v)


@pytest.fixture(scope="session")
def p2(request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory, pki_dir: PKI) -> Iterator[LiveRig]:
    cfg = request.config
    bridge = cfg.getoption("--bridge")
    use_proxy = cfg.getoption("--proxy")
    mode = cfg.getoption("--mode")
    if mode == "acceptance" and (not bridge or not use_proxy):
        pytest.fail("--mode acceptance needs --bridge <id> and --proxy", pytrace=False)
    tmp = tmp_path_factory.mktemp("p2")
    if bridge and any("test_c6_device_config.py" in str(a) for a in cfg.args):
        from tests.harness.coordinator import BRIDGE_HOST, require_owner
        directory = require_owner(BRIDGE_HOST, bridge)  # the rig target's host (tests/harness/rig_target.py)
        assert directory is not None
        tmp = directory / "device-config"
        tmp.mkdir(mode=0o700)
    if bridge:
        bid = bridge.upper()
        # under the coordinator the rig's journal, receipt db and test-light pre-state live in the RUN dir
        # (durable, retained with active.json when the executor dies), never in pytest's tmp
        tmp = e2e_state_dir(bid) or tmp
        allow = Allowlist.from_env()
        allow.check_test_destructive(bid)  # fail closed: the e2e creates/deletes only where allowed
        allow.check_writable(bid)
        spec = dict(x.split("@", 1) for x in _need("HUE_BRIDGE_UI_BRIDGES").split(",") if "@" in x)
        ip = spec.get(bid) or pytest.fail(f"HUE_BRIDGE_UI_BRIDGES has no entry for {bid}", pytrace=False)
        web, canary = Path(_need(f"HUE_BRIDGE_UI_KEYFILE_{bid}")), Path(_need(f"HUE_BRIDGE_UI_CANARY_KEYFILE_{bid}"))
        salt = Path(os.environ["HUE_BRIDGE_UI_TOKEN_SALT_FILE"]).read_bytes().strip() \
            if os.environ.get("HUE_BRIDGE_UI_TOKEN_SALT_FILE") else b""
        yield from _rig("live", bid, ip, 443, DEFAULT_CA, web, canary, salt, use_proxy, tmp, allow, None)
        return
    ours, canary_raw, foreign = synthetic_key(), synthetic_key(), synthetic_key()
    dump, _ = raw_dump("192.0.2.201", ours, foreign)
    dump["_capabilities"] = {c: {"total": t, "available": 0} for c, t in FakeBridge._TOTALS.items()}
    dump["config"]["whitelist"][canary_raw] = {"name": "hue_bridge_ui#canary"}
    fb = FakeBridge(dump, ours, writable=True, extra_keys={canary_raw: "canary"})
    (tmp / "web.key").write_text(ours + "\n")
    (tmp / "canary.key").write_text(canary_raw + "\n")
    allow = Allowlist(frozenset({DEV_BRIDGE}), frozenset({DEV_BRIDGE}))
    with serve(fb, pki_dir.leaf_cert, pki_dir.leaf_key) as port:
        yield from _rig("offline", DEV_BRIDGE, "127.0.0.1", port, pki_dir.ca, tmp / "web.key", tmp / "canary.key",
                        b"", use_proxy, tmp, allow, fb)


def _rig(tier: str, bid: str, ip: str, port: int, ca: Path, web: Path, canary: Path, salt: bytes, use_proxy: bool,
         tmp: Path, allow: Allowlist, fb: FakeBridge | None) -> Iterator[LiveRig]:
    from tests.harness.coordinator import require_owner
    require_owner(ip, bid)
    from tests.harness.coordinator import loopback
    if not loopback(ip) and not use_proxy:
        raise RuntimeError("live coordinator rig requires the recording proxy for durable mutation admission")
    proxy_pki = make_pki(tmp / "proxy-pki", bid)
    keys = {web.read_text().strip(): "web", canary.read_text().strip(): "canary"}
    if not use_proxy:
        w = BridgeWriter.open(ip, bid, web, journal=tmp / "journal" / "j.jsonl", db=tmp / "state.db",
                              allowlist=allow, ca_path=ca, port=port, salt=salt)
        rig = LiveRig(tier, bid, ip, port, ca, web, canary, None, 0, proxy_pki.ca, w, tmp, fb)
        yield from _with_cleanup(rig)  # same exit path as the proxy tier
        return
    px = RecordingProxy(bid, ip, port, ca, make_reader(ip, bid, web, ca=ca, port=port, salt=salt), keys,
                        tmp / "proxy.jsonl")
    with serve_proxy(px, proxy_pki.leaf_cert, proxy_pki.leaf_key) as pport:
        w = BridgeWriter.open(ip, bid, web, journal=tmp / "journal" / "j.jsonl", db=tmp / "state.db",
                              allowlist=allow, ca_path=ca, port=port, salt=salt,
                              write_via=("127.0.0.1", pport, proxy_pki.ca))
        rig = LiveRig(tier, bid, ip, port, ca, web, canary, px, pport, proxy_pki.ca, w, tmp, fb)
        RESULTS["tier"] = tier
        RESULTS["proxy_log"] = str(tmp / "proxy.jsonl")
        yield from _with_cleanup(rig)


def e2e_state_dir(bridge: str) -> Path | None:
    """`<coordinator run dir>/e2e` for a live run under the rig coordinator (None anywhere else: the
    offline tier, a loopback rig). Created 0700 and fresh: a run dir is unique per run UUID."""
    if not os.environ.get("HUE_BRIDGE_UI_COORDINATOR_RUN"):
        return None
    from tests.harness.coordinator import BRIDGE_HOST, require_owner
    directory = require_owner(BRIDGE_HOST, bridge)
    if directory is None:
        return None
    out = directory / "e2e"
    out.mkdir(mode=0o700)
    return out


PRE_STATE = "light-pre.json"  # the test light's state before the run's first write (operator restore input)


def _with_cleanup(rig: LiveRig) -> Iterator[LiveRig]:
    """Yield the rig; on EVERY exit of a live run (a red test included) revert what this run's
    store still holds and put the test light back, then close the writer. The pre-state is persisted
    (fsynced, in the rig's state dir) BEFORE the first test writes anything."""
    pre_light = rig.light(TEST_LIGHT) if rig.tier == "live" else None
    if pre_light is not None:
        from tests.harness.coordinator import save
        save(rig.tmp / PRE_STATE, {"light": TEST_LIGHT, "state": pre_light})
    try:
        yield rig
    finally:
        try:
            if pre_light is not None:
                # the persisted file, not the setup read: an adopting run (P4D recovery) rewrites it with the
                # ADOPTED run's pre-state, so this exit never puts back the crashed run's light
                saved = json.loads((rig.tmp / PRE_STATE).read_text()) if (rig.tmp / PRE_STATE).is_file() else None
                RESULTS["cleanup"] = restore_on_exit(rig.w, saved["state"] if saved else pre_light)
        finally:
            rig.w.close()


def restore_on_exit(w: BridgeWriter, pre_light: Mapping[str, Any]) -> list[str]:
    """The live rig's exit path (any outcome, including a red test that aborted before its own
    revert-all): every receipt in this run's store that is neither a revert nor reverted is
    force-reverted newest first, then the test light gets `restore_state(pre)` if its signature
    still differs. A failing run still fails; it just does not leave the bridge dirty (round 3,
    run 5 at c33d4c4 left light 8 on and one tagged scene). Returns what it did, for the report."""
    did: list[str] = []
    recs = [r for r in (w.store.get(rid) for rid, _, _ in w.store.all_rows()) if r is not None]
    done = {str(r.source_snapshot.get("reverts")) for r in recs if r.source_snapshot.get("reverts")}
    for r in sorted(recs, key=lambda r: r.created_at, reverse=True):
        if r.source_snapshot.get("reverts") or r.receipt_id in done:
            continue
        if not any(o.outcome is not OpOutcome.lost_race and o.kind is not OpKind.delete for o in r.ops):
            continue
        try:
            w.revert(r.receipt_id, principal="ace", force=True, confirm=f"force {r.receipt_id}")
            did.append(f"reverted {r.receipt_id} {r.automation_id}")
        except WriteRefused as e:
            did.append(f"skip {r.receipt_id} {r.automation_id}: {e.code}:{e.reason}")
    # a read-only pre-check, not a write verification: retried on a transport stall; the PUT below is not
    live = read_retry(f"lights/{TEST_LIGHT}", lambda: w.reader.get_class(f"lights/{TEST_LIGHT}"))["state"]
    if light_signature(live) != light_signature(pre_light):
        w.execute(Plan(w.bridge_id, "e2e:restore", (Op(OpKind.modify, Address(Class.lights, TEST_LIGHT, ("state",)),
                                                      restore_state(pre_light), expect_tag=None),)), principal="ace")
        did.append(f"restore_state lights/{TEST_LIGHT}")
    return did


def summary_line() -> str:
    can = RESULTS.get("canaries", {})
    red = sum(1 for v in can.values() if v)
    inj = RESULTS.get("injected")
    unexpl = RESULTS.get("unexplained")
    return (f"{'?' if unexpl is None else len(unexpl)} unexplained; canaries {red}/{len(can) or '?'} RED; "
            f"injected foreign state write {'RED' if inj else 'MISSED' if inj is False else '?'}; "
            f"tier={RESULTS.get('tier', '?')}")


def summary_green() -> bool:
    can = RESULTS.get("canaries", {})
    return (RESULTS.get("unexplained") == [] and len(can) == 5 and all(can.values())
            and RESULTS.get("injected") is True)


def pytest_terminal_summary(terminalreporter: Any, exitstatus: int, config: pytest.Config) -> None:
    if not RESULTS:
        return
    terminalreporter.write_sep("=", "writer proxy gate")
    for k in ("advisory_diff", "closet_light", "throwaways_left", "cleanup"):
        if k in RESULTS:
            terminalreporter.write_line(f"{k}: {json.dumps(RESULTS[k])[:2000]}")
    terminalreporter.write_line(summary_line())


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    # keyed on what the session COLLECTED, never argv: the light-depth grade applies when light-depth ran,
    # and the writer proxy gate still applies to every other e2e test in the same session
    names = {Path(str(item.fspath)).name for item in getattr(session, "items", [])}
    if names == {"test_p4c_rig_restore.py"}:
        return  # coordinator requires this adoption's RESTORE_RECORD, not the writer gate's canary probes
    acceptance = session.config.getoption("--mode") == "acceptance"
    if "test_c6_device_config.py" in names and not session.config.getoption("collectonly", False):
        from tests.e2e.test_c6_device_config import finish_device_config  # the `device_config` row grades on this
        if not finish_device_config(session, exitstatus):
            session.exitstatus = pytest.ExitCode.TESTS_FAILED
        if not names - {"test_c6_device_config.py"}:
            return
    if "test_c4_scenes.py" in names:
        from tests.e2e import test_c4_scenes as c4  # the coordinator's `c4_scenes` row grades on this
        picked = {item.name for item in getattr(session, "items", []) if Path(str(item.fspath)).name == "test_c4_scenes.py"}
        # graded only when every scenes-depth case was selected: a `-k` subset passes or fails on its own tests and writes no
        # completion record
        if picked >= c4.TEST_NAMES and not c4.finish_c4_scenes(exitstatus):
            session.exitstatus = pytest.ExitCode.TESTS_FAILED
        if not names - {"test_c4_scenes.py"}:
            return
    if "test_p4c_foreign_delete.py" in names:  # graded by its own completion record (coordinator p4c row)
        from tests.e2e.test_p4c_foreign_delete import finish_record
        if acceptance and not finish_record()["green"]:
            session.exitstatus = pytest.ExitCode.TESTS_FAILED
        if not names - {"test_p4c_foreign_delete.py"}:
            return
    if "test_c1_light.py" in names:
        from tests.e2e.test_c1_light import finish_c1  # the coordinator's `c1_light` row grades on this
        if not finish_c1(session, exitstatus) and acceptance:
            session.exitstatus = pytest.ExitCode.TESTS_FAILED
        if not names - {"test_c1_light.py"}:
            return
    if names and names <= {"test_p4d_import.py", "test_p4d_rig_restore.py"}:
        # P4D writes its own completion / restoration record only after normalized bridge equality and recorder
        # inspection. It does not run the unrelated phase-2 canary matrix in summary_green(). Pytest failures and
        # fixture cleanup failures still retain their nonzero exit status; coordinator validates the record too.
        return
    if acceptance and RESULTS and not summary_green():
        session.exitstatus = pytest.ExitCode.TESTS_FAILED
    _p4_sessionfinish(session, exitstatus)
    import sys
    probes = sys.modules.get("tests.e2e.probes_effects") or sys.modules.get("probes_effects")
    if probes is not None and session.config.getoption("--mode") == "acceptance" and session.exitstatus == 0:
        probes.pytest_sessionfinish_record()  # probes: the coordinator's completion record (every probe + the leftovers check)
    _p4a_sessionfinish(session, exitstatus)


def _p4a_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    """schedule live (`test_p4a_schedules.py`): run the rig's exit path, grade, print the summary line,
    and write the coordinator's completion record only when every `P4A_CHECKS` entry passed and nothing was left."""
    from tests.compiler.conftest import teardown_dirt
    from tests.compiler.harness import RESULTS as CRESULTS
    from tests.e2e.rig import P4A_CHECKS
    if "p4a" not in CRESULTS:
        return
    ep = CRESULTS.get("_exit_path")
    if ep is not None:
        ep()
    if session.config.getoption("--mode") != "acceptance" or CRESULTS.get("tier") != "live":
        return
    checks: dict[str, bool] = CRESULTS["p4a"]["checks"]
    dirt = teardown_dirt(CRESULTS)
    passed = sorted(k for k, v in checks.items() if v)
    ok = {k: checks.get(k) is True for k in P4A_CHECKS}
    green = (exitstatus == 0 and not dirt and CRESULTS.get("unexplained") == [] and not CRESULTS.get("signal")
             and passed == sorted(P4A_CHECKS))
    rep = session.config.pluginmanager.get_plugin("terminalreporter")
    if rep is not None:
        for ln in CRESULTS["p4a"]["lines"]:
            rep.write_line(ln)
        forms = all(ok[k] for k in ("F1", "F1_excluded", "F2", "F3", "F4", "F5"))
        rep.write_line(f"{'F1..F5 3/3 within tolerance' if forms else 'F1..F5 NOT all 3/3'}; "
                       f"{'jitter spread ok, control flat' if ok['F5'] and ok['F5_control'] else 'jitter/control NOT met'}; "
                       f"{'rotation ok' if ok['rotation'] else 'rotation NOT met'}; "
                       f"{len(CRESULTS.get('unexplained') or [])} non-permitted; "
                       f"{'byte-equal' if ok['byte_equal'] and not dirt else f'NOT byte-equal (dirt={dirt})'}")
    if not green:
        session.exitstatus = pytest.ExitCode.TESTS_FAILED
        return
    record = os.environ.get("HUE_BRIDGE_UI_RIG_COMPLETION_RECORD")
    if record and os.environ.get("HUE_BRIDGE_UI_RIG_RESTORE_ONLY") != "1":
        Path(record).write_text(json.dumps({"run": os.environ.get("HUE_BRIDGE_UI_COORDINATOR_RUN"), "tier": "live",
                                            "suite": "p4a", "checks": sorted(P4A_CHECKS), "passed": passed}))
        os.chmod(record, 0o600)


def _p4_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    """The bridge probes (`test_p4_probes.py`, the compiler rig `crig`): run the rig's exit path, then grade the
    session. The coordinator's completion record is written only when every probe in `P4_PROBES` wrote its
    evidence, the exit path left nothing (`teardown_dirt`), the proxy saw 0 non-permitted lines, no signal."""
    from tests.compiler.conftest import teardown_dirt
    from tests.compiler.harness import RESULTS as CRESULTS
    from tests.e2e.rig import P4_PROBES
    if "p4" not in CRESULTS:
        return
    ep = CRESULTS.get("_exit_path")
    if ep is not None:
        ep()  # idempotent; on an interrupt this hook runs before the session fixture's teardown
    if session.config.getoption("--mode") != "acceptance" or CRESULTS.get("tier") != "live":
        return
    probes: dict[str, bool] = CRESULTS["p4"]
    dirt = teardown_dirt(CRESULTS)
    passed = sorted(k for k, v in probes.items() if v)
    green = (exitstatus == 0 and not dirt and CRESULTS.get("unexplained") == [] and not CRESULTS.get("signal")
             and passed == sorted(P4_PROBES))
    rep = session.config.pluginmanager.get_plugin("terminalreporter")
    if rep is not None:
        rep.write_line(f"p4 probes: {len(passed)}/{len(P4_PROBES)} written; dirt={dirt}; "
                       f"unexplained={len(CRESULTS.get('unexplained') or [])}; byte-equal={'yes' if green else 'NO'}")
    if not green:
        session.exitstatus = pytest.ExitCode.TESTS_FAILED
        return
    record = os.environ.get("HUE_BRIDGE_UI_RIG_COMPLETION_RECORD")
    if record and os.environ.get("HUE_BRIDGE_UI_RIG_RESTORE_ONLY") != "1":
        Path(record).write_text(json.dumps({"run": os.environ.get("HUE_BRIDGE_UI_COORDINATOR_RUN"), "tier": "live",
                                            "suite": "p4_probes", "probes": sorted(P4_PROBES), "passed": passed}))
        os.chmod(record, 0o600)
