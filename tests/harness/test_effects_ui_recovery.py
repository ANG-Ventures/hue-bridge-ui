"""Seen live: the UI product's effect config lives in the v2 journal (host_ops.jsonl). A run that failed before
any v1 (sequence) write has no journal.jsonl, and a journal.jsonl-only guard skipped recovery, leaving the config on
the bridge; leftovers then read clean because it only knew the probe's own configurations."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from hue_bridge_ui.core.tag import tag_for
from hue_bridge_ui.stream.journal import HostOpsStore
from hue_bridge_ui.writer.allowlist import Allowlist
from hue_bridge_ui.writer.v2 import CFG
from hue_bridge_ui.writer.writer import BridgeWriter
from tests.e2e.probes_effects import B
from tests.harness import effects_ui_recovery as ui
from tests.harness.effects_ui_recovery import ui_journal_present
from tests.stream.test_engine import CANDLE, ERig, _light8_never_restores, erig  # noqa: F401
from tests.writer.conftest import wrig  # noqa: F401

CID = "3a3b90c0-0000-4000-8000-000000000001"
TAG = tag_for("rc_a6e830adcc3f3802", 0)


def test_recovery_selection_never_runs_the_ui_gate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import json
    from tests.harness import coordinator as c, effects_ui_gate as gate, effects_ui_recover as recovery

    row = c.validate_selection(["tests/harness/effects_ui_recover.py", "--proxy"])
    assert row.name == "effects-ui-recover" and row.ids == ("ui-recover",) and row.recovery_kind == "effects"
    p, executed = _host_ops_only_run(tmp_path, monkeypatch)
    p.evidence.mkdir()
    calls: list[str] = []
    p.px.lines = []
    p.reader = SimpleNamespace(full=lambda: {"groups": {} })
    p.configs = lambda: []
    p.light = lambda lid: {"on": False, "bri": 254, "ct": 350}
    p.save = lambda name, report: calls.append(name)
    def e9(probe: Any) -> None:
        from tests.e2e.probes_effects import RESULTS
        RESULTS["e9"] = True
        (probe.evidence / "leftovers.json").write_text(json.dumps({"e9": True, "ui_configs_left": []}))
    monkeypatch.setattr(recovery, "recover_probe", e9)
    def forbidden(*args: Any, **kw: Any) -> None:
        pytest.fail("restore-only selection ran the UI gate (PUT/POST)")
    monkeypatch.setattr(gate, "test_ui", forbidden)
    monkeypatch.setenv("HUE_BRIDGE_UI_COORDINATOR_RUN", "recovery-test")
    record = tmp_path / "completed.json"
    monkeypatch.setenv("HUE_BRIDGE_UI_RIG_COMPLETION_RECORD", str(record))
    recovery.test_ui_recover(p)
    assert len(executed) == 1 and executed[0][0].ops[0].kind.value == "delete"
    assert calls == ["ui-recover"] and json.loads(record.read_text())["selection"] == row.name



@pytest.mark.parametrize("names, present", [((), False), (("journal.jsonl",), True), (("host_ops.jsonl",), True),
                                            (("host_ops.jsonl.lock", "journal.jsonl.lock"), False)])
def test_ui_recovery_runs_on_either_product_journal(tmp_path: Path, names: tuple[str, ...], present: bool) -> None:
    for name in names:
        (tmp_path / name).touch()
    assert ui_journal_present(tmp_path) is present


def _host_ops_only_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Any, list[Any]]:
    """A run dir whose ui-product holds ONLY host_ops.jsonl and one fx:cfg create; the bridge still lists it."""
    product = tmp_path / "ui-product" / B
    product.mkdir(parents=True)
    (product / "host_ops.jsonl").write_text("{}\n")
    receipt = SimpleNamespace(receipt_id="rc_a6e830adcc3f3802")
    executed: list[Any] = []
    store = SimpleNamespace(created_rows=lambda: [(B, CFG.value, CID, receipt.receipt_id)],
                            receipt=lambda rid: receipt if rid == receipt.receipt_id else None)
    v2 = SimpleNamespace(store=store, close=lambda: None,
                         execute=lambda plan, **kw: executed.append((plan, kw)))
    eng = SimpleNamespace(_configs=lambda: [{"id": CID, "status": "inactive"}], _tag_of=lambda c: TAG,
                          restoration_debts=lambda: [], stop_all=lambda principal: [])
    writer = SimpleNamespace(close=lambda: None)
    monkeypatch.setattr(BridgeWriter, "open", classmethod(lambda cls, *a, **kw: writer))
    monkeypatch.setattr(ui, "keyfile_from_env", lambda *a: Path("/nonexistent"))
    monkeypatch.setattr(Allowlist, "from_env", classmethod(lambda cls, *a: None))
    monkeypatch.setattr(ui, "open_engine", lambda *a, **kw: (v2, eng))
    monkeypatch.setattr(ui, "HueV1RulesBackend", lambda writers: SimpleNamespace(inspect=lambda b: [],
                                                                                   reap_partial=lambda b: None))
    monkeypatch.setattr(ui, "SequenceService", lambda backend, engines: SimpleNamespace(backend=backend,
                                                                                        sequences=lambda b: []))
    monkeypatch.setattr(ui, "stop_all_verdict", lambda eng: None)
    p = SimpleNamespace(evidence=tmp_path / "v02a-p0", ip="192.0.2.1",
                        w=SimpleNamespace(_session=SimpleNamespace(_base="https://127.0.0.1:4433")),
                        px=SimpleNamespace(log_path=tmp_path / "proxy.jsonl", index=SimpleNamespace(by={})),
                        save=lambda name, doc: None, engine=eng)
    return p, executed


@pytest.mark.parametrize("result", ["ok", "failed", "unsafe"])
def test_recovery_retries_closed_debt_before_gc(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                               result: str) -> None:
    p, executed = _host_ops_only_run(tmp_path, monkeypatch)
    eng = p.engine
    debt = {"op_id": "op_closed", "light": "8", "pre_image": {"on": True, "bri": 235}}
    debts = [debt]
    attempts = []
    eng.restoration_debts = lambda: list(debts)
    def restore(op_id: str, light: str, principal: str) -> dict[str, Any]:
        assert not executed  # no config GC before the guarded product retry
        attempts.append((op_id, light, principal))
        if result == "unsafe":
            from hue_bridge_ui.writer.errors import Code, WriteRefused
            raise WriteRefused(Code.SLOT_BUSY, "restore_not_safe", light)
        if result == "ok":
            debts.clear()
        return {"op_id": op_id, "light": light, "result": result, "readback": debt["pre_image"]}
    eng.restore_obligation = restore
    monkeypatch.setattr(ui, "stop_all_verdict", lambda eng: ["restore failed"] if debts else [])
    if result == "ok":
        ui.recover_ui(p)
        assert len(executed) == 1 and not debts
    else:
        with pytest.raises((AssertionError, RuntimeError), match="restore"):
            ui.recover_ui(p)
        assert debts == [debt] and not executed
    assert attempts == [("op_closed", "8", "system:stop-all")]


@pytest.mark.parametrize("unreachable", [False, True])
def test_recovery_verifies_real_closed_obligation(erig: ERig, tmp_path: Path,
                                                 monkeypatch: pytest.MonkeyPatch, unreachable: bool) -> None:
    from hue_bridge_ui.stream.service import stop_all_verdict
    from hue_bridge_ui.writer.writer import light_signature
    r = erig
    pre = r.light("8")
    op_id = r.eng.start(CANDLE, ("8",), "ace")
    with monkeypatch.context() as mp:
        _light8_never_restores(r, mp)
        assert r.eng.stop(op_id, "ace") == {"8": "failed"}
    closed = r.v2.store.op(op_id)
    assert closed is not None and closed["state"] == "closed" and r.eng.restoration_debts()
    # Physical equality is insufficient: only the product retry's verified record resolves the debt.
    r.wrig.fb.dump["lights"]["8"]["state"].update(pre)
    p, executed = _host_ops_only_run(tmp_path, monkeypatch)
    monkeypatch.setattr(ui, "open_engine", lambda *a, **kw: (r.v2, r.eng))
    monkeypatch.setattr(r.v2, "close", lambda: None)
    monkeypatch.setattr(ui, "stop_all_verdict", stop_all_verdict)
    monkeypatch.setattr(ui, "B", r.eng.bridge_id)
    (tmp_path / "ui-product" / r.eng.bridge_id).mkdir(exist_ok=True)
    (tmp_path / "ui-product" / r.eng.bridge_id / "host_ops.jsonl").touch()
    retries: list[dict[str, Any]] = []
    p.save = lambda name, doc: retries.append(doc)
    if unreachable:
        r.wrig.fb.dump["lights"]["8"]["state"]["reachable"] = False
        with pytest.raises(RuntimeError, match="debt retained"):
            ui.recover_ui(p)
        assert r.eng.restoration_debts() and stop_all_verdict(r.eng) and not executed
        assert retries[0]["result"] == "failed"
    else:
        ui.recover_ui(p)
        assert not r.eng.restoration_debts() and not stop_all_verdict(r.eng)
        assert light_signature(r.light("8")) == light_signature(pre)
        assert retries[0]["result"] == "ok"


def test_recover_ui_deletes_a_config_left_with_only_the_v2_journal(tmp_path: Path,
                                                                   monkeypatch: pytest.MonkeyPatch) -> None:
    """Mutant: recover_ui requiring journal.jsonl returns before the gc and this goes RED (no delete executed)."""
    p, executed = _host_ops_only_run(tmp_path, monkeypatch)
    ui.recover_ui(p)
    ((plan, kw),) = executed
    (op,) = plan.ops
    assert plan.automation_id == "fx:cfg:gc"  # the product v2 writer's CFG gc path, never a hand delete
    assert op.kind.value == "delete" and op.addr.id == CID and op.expect_tag == TAG
    assert kw["confirm"] == f"delete /clip/v2/resource/entertainment_configuration/{CID}"


def test_e9_is_not_clean_while_a_ui_product_config_remains(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The adopt's clean verdict rests on leftovers: a configuration the UI product created (its own host_created row)
    that the bridge still lists fails leftovers, even though the probe's ledger never knew it."""
    from tests.e2e import probes_effects as pe
    from tests.e2e.test_probes_offline import _probe2, _sig
    _sig(monkeypatch)  # type: ignore[no-untyped-call]
    product = tmp_path / "ui-product" / B
    product.mkdir(parents=True)
    store = HostOpsStore(product / "receipts.db")
    store._db.execute("INSERT INTO host_created VALUES (?,?,?,?)", (B, CFG.value, CID, "rc_x"))
    store.close()
    (tmp_path / "v02a-p0").mkdir()
    p = _probe2(tmp_path / "v02a-p0", [{"id": CID, "status": "inactive"}])  # type: ignore[no-untyped-call]
    pe._e9(p)
    (doc,) = [c[2] for c in p.calls if c[0] == "save"]
    assert doc["ui_configs_left"] == [CID] and doc["e9"] is False and pe.RESULTS["e9"] is False
    p2 = _probe2(tmp_path / "v02a-p0", [])  # type: ignore[no-untyped-call]  # gone from the bridge: the leftovers check holds
    pe._e9(p2)
    (doc,) = [c[2] for c in p2.calls if c[0] == "save"]
    assert doc["ui_configs_left"] == [] and doc["e9"] is True
