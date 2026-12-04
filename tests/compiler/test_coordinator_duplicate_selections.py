"""Duplicate golden selections must not counterfeit live-suite completion. No live keys or writes."""
from __future__ import annotations

import json
import signal
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.compiler import conftest as conf
from tests.compiler.harness import GOLDEN_COUNT, Result, load_goldens
from tests.harness import coordinator as c

IDS = [g["_file"].removesuffix(".json") for g in load_goldens()]
NODE = f"tests/compiler/test_goldens.py::test_golden[{IDS[0]}]"
GOLDENS_FILE = "tests/compiler/test_goldens.py"


@pytest.mark.parametrize("selection", [[NODE] * GOLDEN_COUNT, [NODE, NODE],
                                       ["tests/compiler/test_goldens.py", "tests/compiler/test_goldens.py"]])
def test_duplicate_selections_are_refused(selection: list[str]) -> None:
    with pytest.raises(c.CoordinatorRefused, match="unsupported"):
        c.validate_selection(selection)


@pytest.mark.parametrize("ids", [[IDS[0]] * GOLDEN_COUNT, IDS[:-1] + ["99_unknown"], IDS])
def test_hook_requires_the_full_distinct_golden_set(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                   ids: list[str]) -> None:
    record = tmp_path / "completed.json"
    monkeypatch.delenv("HUE_BRIDGE_UI_RIG_RESTORE_ONLY", raising=False)
    monkeypatch.setenv("HUE_BRIDGE_UI_RIG_COMPLETION_RECORD", str(record))
    monkeypatch.setenv("HUE_BRIDGE_UI_COORDINATOR_RUN", "aaa")
    monkeypatch.setattr(conf, "RESULTS", {"tier": "live", "goldens": [Result(i, True) for i in ids]})
    session = SimpleNamespace(config=SimpleNamespace(getoption=lambda key: "acceptance"), exitstatus=0)
    conf.pytest_sessionfinish(session, 0)
    if ids == IDS:
        assert session.exitstatus == 0
        assert json.loads(record.read_text())["golden_ids"] == sorted(IDS)
    else:
        assert session.exitstatus == pytest.ExitCode.TESTS_FAILED
        assert not record.exists()


@pytest.mark.parametrize("ids", [None, [IDS[0]] * GOLDEN_COUNT, IDS[:-1] + ["99_unknown"], IDS])
def test_finish_requires_the_full_distinct_golden_set(tmp_path: Path, ids: list[str] | None) -> None:
    owner = c.Ownership(tmp_path, "aaa")
    owner.acquire()
    record = {"run": "aaa", "tier": "live", "goldens": GOLDEN_COUNT, "passed": GOLDEN_COUNT}
    if ids is not None:
        record["golden_ids"] = ids
    c.save(tmp_path / "aaa" / c.COMPLETION_RECORD, record)
    try:
        owner.finish(0)
    finally:
        owner.close()
    clean = json.loads((tmp_path / "aaa" / "result.json").read_text())["clean"]
    assert clean == (ids == IDS)
    assert (tmp_path / "active.json").exists() != clean


# ---------------------------------------------------------------- the selections table

LIGHT_E2E = "tests/e2e/test_c1_light.py"
DEVICE_E2E = "tests/e2e/test_c6_device_config.py"
FLAGS = ["-q", "-s", "--proxy", "--mode=acceptance", f"--bridge={c.BRIDGE}"]


def test_each_row_is_one_selection() -> None:
    assert set(c.SELECTIONS) == {"goldens", "c1_light", "device_config", "c2_switch_conflict", "c3_motion_periods",
                                 "c4_scenes", "p4_probes", "probes", "effects-stream", "effects-bridge", "effects-bridge-b3", "effects-ui", "effects-ui-preflight", "effects-ui-recover",
                                 "p4a_schedules", "p4b_bundles", "p4c_foreign_delete", "p4c_recovery", "p4d_import"}
    assert c.validate_selection(["tests/e2e/test_p4d_import.py", *FLAGS]).name == "p4d_import"
    assert c.validate_selection(["tests/e2e/test_p4c_rig_restore.py::test_recovery_roundtrip", *FLAGS]).name == "p4c_recovery"
    assert c.validate_selection(["tests/e2e/test_p4b_bundles.py", *FLAGS]).name == "p4b_bundles"
    assert c.validate_selection(["tests/e2e/test_c4_scenes.py", *FLAGS]).name == "c4_scenes"
    assert c.validate_selection(["tests/compiler/test_c2_switch_conflict.py", *FLAGS]).name == "c2_switch_conflict"
    assert c.validate_selection([GOLDENS_FILE, *FLAGS]).name == "goldens"
    assert c.validate_selection([NODE, *FLAGS]).name == "goldens"
    assert c.validate_selection([LIGHT_E2E, *FLAGS]).name == "c1_light"
    assert c.validate_selection(["tests/e2e/test_p4_probes.py", *FLAGS]).name == "p4_probes"
    assert c.validate_selection(["tests/e2e/test_p4a_schedules.py", *FLAGS]).name == "p4a_schedules"
    assert c.validate_selection([DEVICE_E2E, *FLAGS]).name == "device_config"


def test_a_row_whose_suite_is_missing_refuses_before_ownership(monkeypatch: pytest.MonkeyPatch) -> None:
    """A deploy of a tree without the row's file is refused at validation, before
    `acquire`, never by a run that collects nothing."""
    row = c.SELECTIONS["c1_light"]
    monkeypatch.setitem(c.SELECTIONS, "c1_light", c.Selection(row.name, "tests/e2e/test_absent.py", row.record,
                                                              row.require, row.recovery_kind))
    with pytest.raises(c.CoordinatorRefused, match="not in the deployed tree"):
        c.validate_selection(["tests/e2e/test_absent.py", *FLAGS])


@pytest.mark.parametrize("selection", [
    [LIGHT_E2E, GOLDENS_FILE], [LIGHT_E2E, DEVICE_E2E], [LIGHT_E2E, LIGHT_E2E],
    [LIGHT_E2E + "::test_c1_identify_and_ct_set_readback_undo"],
    ["tests/e2e/test_phase2.py"], ["tests/compiler/test_rig_restore.py"], [LIGHT_E2E, "-k", "x"], [],
])
def test_a_start_runs_exactly_one_row(selection: list[str]) -> None:
    with pytest.raises(c.CoordinatorRefused, match="exactly one row"):
        c.validate_selection(selection)


def _finish(tmp_path: Path, selection: str, record_name: str, record: dict[str, object] | None) -> bool:
    owner = c.Ownership(tmp_path, "aaa", selection)
    owner.acquire()
    assert json.loads((tmp_path / "active.json").read_text())["selection"] == selection
    if record is not None:
        c.save(tmp_path / "aaa" / record_name, {"run": "aaa", **record})
    try:
        owner.finish(0)
    finally:
        owner.close()
    clean = bool(json.loads((tmp_path / "aaa" / "result.json").read_text())["clean"])
    assert (tmp_path / "active.json").exists() != clean
    return clean


C1_OK = {"tier": "live", "selection": "c1_light", "passed": True, "restored": True}


def test_light_e2e_row_is_clean_only_on_its_own_record(tmp_path: Path) -> None:
    assert _finish(tmp_path / "ok", "c1_light", c.COMPLETION_RECORD, C1_OK)
    assert not _finish(tmp_path / "none", "c1_light", c.COMPLETION_RECORD, None)
    assert not _finish(tmp_path / "dirty", "c1_light", c.COMPLETION_RECORD, {**C1_OK, "restored": False})
    assert not _finish(tmp_path / "offline", "c1_light", c.COMPLETION_RECORD, {**C1_OK, "tier": "offline"})
    # a goldens record never completes a c1 run (and the reverse)
    golden = {"tier": "live", "goldens": GOLDEN_COUNT, "passed": GOLDEN_COUNT, "golden_ids": IDS}
    assert not _finish(tmp_path / "cross", "c1_light", c.COMPLETION_RECORD, golden)
    assert _finish(tmp_path / "g", "goldens", c.COMPLETION_RECORD, golden)
    assert not _finish(tmp_path / "g2", "goldens", c.COMPLETION_RECORD, C1_OK)


def test_bundle_row_is_clean_only_on_an_exact_bundle_record(tmp_path: Path) -> None:
    ok = {"tier": "live", "selection": "p4b_bundles", "passed": True, "restored": True, "bundles": 31, "goldens": 31}
    assert _finish(tmp_path / "ok", "p4b_bundles", c.COMPLETION_RECORD, ok)
    assert not _finish(tmp_path / "short", "p4b_bundles", c.COMPLETION_RECORD, {**ok, "bundles": 30})
    assert not _finish(tmp_path / "dirty", "p4b_bundles", c.COMPLETION_RECORD, {**ok, "restored": False})
    assert not _finish(tmp_path / "c1", "p4b_bundles", c.COMPLETION_RECORD, C1_OK)


def test_device_config_row_reads_its_own_record(tmp_path: Path) -> None:
    ok = {"tier": "live", "passed": 4, "restored": True}
    assert _finish(tmp_path / "ok", "device_config", "device-config-completed.json", ok)
    assert not _finish(tmp_path / "wrong-file", "device_config", c.COMPLETION_RECORD, ok)
    assert not _finish(tmp_path / "two", "device_config", "device-config-completed.json", {**ok, "passed": 3})


def test_bounded_row_interrupts_then_kills(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[object] = []

    class Child:
        def __init__(self, args: list[str], env: dict[str, str], **kw: object) -> None:
            seen.append(env["HUE_BRIDGE_UI_RIG_COMPLETION_RECORD"])

        def wait(self, timeout: float | None = None) -> int:
            seen.append(("wait", timeout))
            if timeout is not None:
                raise subprocess.TimeoutExpired("pytest", timeout)
            return -9

        def send_signal(self, sig: int) -> None:
            seen.append(("signal", sig))

        def kill(self) -> None:
            seen.append("kill")
    monkeypatch.setattr(subprocess, "Popen", Child)
    owner = c.Ownership(tmp_path, "aaa", "c1_light")
    owner.acquire()
    try:
        assert c.run_owned(owner, [LIGHT_E2E], {}, tmp_path / "o.log") == 124
    finally:
        owner.close()
    assert seen == [str(tmp_path / "aaa" / c.COMPLETION_RECORD), ("wait", 180), ("signal", signal.SIGINT),
                    ("wait", 60), "kill", ("wait", None)]
    assert not json.loads((tmp_path / "aaa" / "result.json").read_text())["clean"]


def test_live_e2e_state_lives_in_the_run_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A coordinator e2e run (c1_light) keeps its journal, receipt db and the test light's
    pre-state in `<run dir>/e2e`, written before the first live write, so a killed executor leaves its restore
    input with the retained active.json, never in pytest's tmp."""
    from tests.e2e import conftest as e2e
    run = tmp_path / "aaa"
    run.mkdir()
    monkeypatch.setattr(c, "require_owner", lambda host, bridge: run)
    monkeypatch.delenv("HUE_BRIDGE_UI_COORDINATOR_RUN", raising=False)
    assert e2e.e2e_state_dir(c.BRIDGE) is None  # not under the coordinator: pytest's tmp as before
    monkeypatch.setenv("HUE_BRIDGE_UI_COORDINATOR_RUN", "aaa")
    out = e2e.e2e_state_dir(c.BRIDGE)
    assert out == run / "e2e" and out.stat().st_mode & 0o077 == 0
    rig = SimpleNamespace(tier="live", tmp=out, light=lambda lid: {"on": False, "bri": 253, "ct": 350},
                          w=SimpleNamespace(close=lambda: None))
    gen = e2e._with_cleanup(rig)  # type: ignore[arg-type]
    next(gen)  # the rig is handed to the tests only after the pre-state is on disk
    assert json.loads((out / e2e.PRE_STATE).read_text()) == {"light": "8", "state": {"on": False, "bri": 253, "ct": 350}}


@pytest.mark.parametrize("files, want", [
    (["tests/e2e/test_c1_light.py"], 0),                                    # the light e2e alone, green: its own grade
    (["tests/e2e/test_c1_light.py", "tests/e2e/test_phase2.py"], 1),        # mixed: the e2e gate still runs
    (["tests/e2e/test_phase2.py"], 1),                                      # the e2e suite alone: unchanged
])
def test_light_e2e_grade_never_bypasses_the_e2e_gate(monkeypatch: pytest.MonkeyPatch, files: list[str], want: int) -> None:
    """The e2e session hook chooses its gates from the COLLECTED items. A session that runs
    The light e2e next to another e2e test gets both gates; argv naming it never skips the e2e one."""
    from tests.e2e import conftest as e2e
    from tests.e2e import rig
    c1_green = {"before": {"x": 1}, "after": {"x": 1}, "passed": True}
    monkeypatch.setattr(rig, "RESULTS", {"tier": "live", "c1": c1_green, "canaries": {}})  # e2e gate not green
    monkeypatch.setattr(e2e, "RESULTS", rig.RESULTS)
    import tests.e2e.test_c1_light as c1mod
    monkeypatch.setattr(c1mod, "RESULTS", rig.RESULTS)
    monkeypatch.delenv("HUE_BRIDGE_UI_RIG_COMPLETION_RECORD", raising=False)
    items = [SimpleNamespace(fspath=f"/repo/{f}") for f in files]
    session = SimpleNamespace(items=items, exitstatus=0,
                              config=SimpleNamespace(args=["tests/e2e/test_c1_light.py"],
                                                     getoption=lambda key: "acceptance"))
    e2e.pytest_sessionfinish(session, 0)  # type: ignore[arg-type]
    assert int(session.exitstatus) == want
