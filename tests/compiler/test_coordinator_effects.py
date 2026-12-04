"""Coordinator support for effects: selections + recovery kind, clientkey staging,
the rig/production effects exclusion. Deterministic; no bridge, no live keys."""
from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any

import pytest

from tests.harness import coordinator as c

RUN = str(uuid.UUID(int=0x0A))


EFFECTS = sorted(n for n, s in c.SELECTIONS.items() if s.recovery_kind == "effects")


def test_effects_rows() -> None:
    assert EFFECTS == ["effects-bridge", "effects-bridge-b3", "effects-stream", "effects-ui", "effects-ui-preflight", "effects-ui-recover", "probes"]
    assert c.SELECTIONS["probes"].file == "tests/e2e/probes_effects.py"
    assert c.RECOVERY_KINDS == {"compiler", "effects", "p4c", "p4d"}


@pytest.mark.parametrize("name", EFFECTS)
def test_selection_named_by_its_file_only(name: str) -> None:
    sel = c.SELECTIONS[name]
    args = [sel.file, "--mode=acceptance", f"--bridge={c.BRIDGE}", "--proxy"]
    if (Path(c.__file__).resolve().parents[2] / sel.file).is_file():
        assert c.validate_selection(args).name == name
    else:  # a later build's suite: refused before ownership
        with pytest.raises(c.CoordinatorRefused, match="not in the deployed tree"):
            c.validate_selection(args)
    for bad in ([sel.file, "-k", "x"], [sel.file, sel.file], [sel.file, "tests/compiler/test_goldens.py"],
                [sel.file + "::test_x"]):
        with pytest.raises(c.CoordinatorRefused, match="exactly one row"):
            c.validate_selection(bad)


def test_effects_run_records_kind_and_selection(tmp_path: Path) -> None:
    o = c.Ownership(tmp_path, RUN, "probes")
    o.acquire()
    try:
        rec = json.loads((tmp_path / "active.json").read_text())
        assert rec["recovery_kind"] == "effects" and rec["selection"] == "probes"
    finally:
        o.close()
    with pytest.raises(KeyError):
        c.Ownership(tmp_path, str(uuid.UUID(int=0x0B)), "bogus")


def _complete(tmp_path: Path, selection: str, ids: list[str], e9: bool = True) -> bool:
    o = c.Ownership(tmp_path, RUN, selection)
    o.acquire()
    c.save(tmp_path / RUN / c.COMPLETION_RECORD, {"run": RUN, "selection": selection, "ids": ids, "e9": e9})
    try:
        return o.completed(tmp_path / RUN)
    finally:
        o.close()


def test_effects_completion_needs_every_id_and_the_no_open_op_check(tmp_path: Path) -> None:
    ids = list(c.SELECTIONS["probes"].ids)
    assert _complete(tmp_path / "a", "probes", ids)
    assert not _complete(tmp_path / "b", "probes", ids[:-1])
    assert not _complete(tmp_path / "c", "probes", ids, e9=False)
    assert not _complete(tmp_path / "d", "effects-stream", ids)


def test_effects_adoption_runs_the_effects_restore(tmp_path: Path) -> None:
    old, new = str(uuid.UUID(int=0x0C)), str(uuid.UUID(int=0x0D))
    a = c.Ownership(tmp_path, old, "probes")
    a.acquire()
    a.close()  # the old executor is gone (its flock released), no pending intent
    b = c.Ownership(tmp_path, new)
    b.adopt(old)
    try:
        assert b.kind == "effects"
        assert json.loads((tmp_path / "active.json").read_text())["recovery_kind"] == "effects"
    finally:
        b.close()
    assert "tests/e2e/test_effects_rig_restore.py" in c.EFFECTS_RESTORE_ARGS
    assert Path("tests/e2e/test_effects_rig_restore.py").is_file(), "effects adoption must have an executable restore"


@pytest.mark.parametrize("health,ok", [
    ({"ok": True, "bridges": {c.BRIDGE: {}}}, True),                                  # v0.1 image: cannot stream
    ({"ok": True, "bridges": {}, "effects_open": {c.BRIDGE: 0}}, True),
    ({"ok": True, "bridges": {}, "effects_open": {c.BRIDGE: 1}}, False),
    ({"ok": True, "bridges": {}, "effects_open": 2}, False),
    ({"ok": True, "bridges": {}, "effects_open": {c.BRIDGE: "x"}}, False),
    ({"oops": 1}, False),
    ("not json", False),
])
def test_devo9_rig_refuses_while_production_has_an_open_op(health: Any, ok: bool) -> None:
    assert (c.production_effects_clear(lambda: health) is None) is ok


def test_devo9_unreadable_production_refuses() -> None:
    def boom() -> Any:
        raise OSError("connection refused")
    assert "unreadable" in str(c.production_effects_clear(boom))


def test_executor_passes_staged_clientkeys_by_path_only() -> None:
    src = Path(c.__file__).read_text()
    assert 'f"HUE_BRIDGE_UI_CLIENTKEYFILE_{BRIDGE}": stage / "web.clientkey"' in src
    assert '"web.clientkey", "canary.clientkey"' in src  # removed on adoption like the keys


@pytest.mark.parametrize("status,out,ok", [
    (200, {"errors": [], "data": [{"rid": "0d521b23-f55a-47cd-bf66-0de09f8318fb", "rtype": "entertainment_configuration"}]},
     True),
    (400, {"errors": [{"description": "invalid body"}], "data": []}, True),     # a definite refusal acknowledges
    (409, {"errors": [{"description": "busy"}], "data": []}, True),
    (400, {"errors": [], "data": []}, False),                                  # a 4xx without an error is unknown
    (500, {"errors": [{"description": "x"}], "data": []}, False),              # a 5xx never acknowledges
    (400, "not json", False),
    (200, {"errors": [{"description": "x"}], "data": []}, False),
])
def test_v2_ack(status: int, out: Any, ok: bool) -> None:
    path = "/clip/v2/resource/entertainment_configuration"
    if ok:
        c.validate_v2_ack(status, out, "POST", path)
    else:
        with pytest.raises(RuntimeError, match="unresolved"):
            c.validate_v2_ack(status, out, "POST", path)
