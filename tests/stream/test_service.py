"""Product wiring of host effects: `/health` effects_open, shutdown stops + restores
(the SIGTERM shape), `hue_bridge_ui effects stop --all` (its exit code), startup reconcile, no clientkey = effects off."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from hue_bridge_ui.config import Settings
from hue_bridge_ui.runtime import Runtime
from hue_bridge_ui.stream.engine import StreamEngine
from hue_bridge_ui.stream.service import e9_host, open_engine
from tests._fixtures import DEV_BRIDGE
from hue_bridge_ui.writer.errors import WriteRefused
from hue_bridge_ui.writer.writer import light_signature
from tests.stream.faulty_transport import Hub
from tests.stream.test_engine import CANDLE, LIGHTS, _seed_lights
from tests.writer.conftest import WRig, wrig  # noqa: F401  (fixture)

B = DEV_BRIDGE


def _env(r: WRig, ck: Path | None) -> dict[str, str]:
    env = {f"HUE_BRIDGE_UI_KEYFILE_{B}": str(r.keyfile)}
    if ck is not None:
        env[f"HUE_BRIDGE_UI_CLIENTKEYFILE_{B}"] = str(ck)
    return env


def _patched_engine(monkeypatch: pytest.MonkeyPatch, hub: Hub) -> None:
    import hue_bridge_ui.stream.service as svc
    real = svc.StreamEngine

    def make(*a: Any, **kw: Any) -> StreamEngine:
        if kw.get("transport_factory") is not None:  # no clientkey stays no transport (recovery only)
            kw["transport_factory"] = hub.factory
        kw.update(restore_settle_s=0.0, restore_retry_s=0.0)
        return real(*a, **kw)
    monkeypatch.setattr(svc, "StreamEngine", make)


def test_no_clientkey_means_no_streaming(wrig: WRig) -> None:
    fx = open_engine(wrig.w, wrig.tmp / "fx", wrig.tmp / "fx.db", _env(wrig, None))
    assert fx is not None
    try:
        with pytest.raises(WriteRefused) as e:
            fx[1].start(CANDLE, LIGHTS, "ace")
        assert e.value.reason == "no_streaming_clientkey" and not wrig.fb.v2_writes
    finally:
        fx[0].close()


def test_runtime_close_stops_restores_and_health_counts(wrig: WRig, monkeypatch: pytest.MonkeyPatch) -> None:
    pre = _seed_lights(wrig.fb)
    hub = Hub()
    _patched_engine(monkeypatch, hub)
    ck = wrig.tmp / "web.clientkey"
    ck.write_text("00" * 16)
    rt = Runtime(Settings(db_path=wrig.tmp / "cache.db", journal_dir=wrig.tmp / "j", env=_env(wrig, ck)))
    rt.writers[B] = wrig.w
    fx = open_engine(wrig.w, wrig.tmp / "fx", wrig.tmp / "fx.db", _env(wrig, ck))
    assert fx is not None
    rt.effects[B] = fx
    v2, eng = fx
    op = eng.start(CANDLE, LIGHTS, "ace")
    for lid in LIGHTS:
        wrig.fb.dump["lights"][lid]["state"].update({"on": True, "bri": 3})  # as a stream leaves them
    assert rt.health()["effects_open"] == {B: 1}
    rt.writers.clear()  # the fixture owns the writer
    rt.close()  # SIGTERM path: serve() and close() both stop every op
    assert all(light_signature(wrig.fb.dump["lights"][x]["state"]) == pre[x] for x in LIGHTS)
    j = v2.journal  # closed with the runtime; reopen read-only via a new store would need the flock
    del j
    fx2 = open_engine(wrig.w, wrig.tmp / "fx", wrig.tmp / "fx.db", _env(wrig, ck))
    assert fx2 is not None
    doc = fx2[0].store.op(op)
    assert doc["close_reason"] == "stopped" and e9_host(fx2[1]) == []
    fx2[0].close()


def test_open_reconciles_an_op_left_open_by_a_dead_process(wrig: WRig, monkeypatch: pytest.MonkeyPatch) -> None:
    pre = _seed_lights(wrig.fb)
    hub = Hub()
    _patched_engine(monkeypatch, hub)
    ck = wrig.tmp / "web.clientkey"
    ck.write_text("00" * 16)
    v2, eng = open_engine(wrig.w, wrig.tmp / "fx", wrig.tmp / "fx.db", _env(wrig, ck))  # type: ignore[misc]
    op = eng.start(CANDLE, LIGHTS, "ace")
    eng._runs[op].stop_evt.set()
    eng._runs[op].thread.join(2)  # type: ignore[union-attr]
    eng._runs.clear()  # kill -9: nothing ran after this
    v2.close()
    v2b, eng2 = open_engine(wrig.w, wrig.tmp / "fx", wrig.tmp / "fx.db", _env(wrig, ck))  # type: ignore[misc]
    try:
        assert v2b.store.op(op)["close_reason"] == "interrupted"
        assert e9_host(eng2) == []
        assert all(light_signature(wrig.fb.dump["lights"][x]["state"]) == pre[x] for x in LIGHTS)
    finally:
        v2b.close()


def test_effects_cli_is_wired() -> None:
    import subprocess
    import sys
    out = subprocess.run([sys.executable, "-m", "hue_bridge_ui", "effects", "stop"], capture_output=True, text=True)
    assert out.returncode == 2 and "--all" in out.stderr


def test_no_clientkey_still_reconciles_an_open_op_and_refuses_new_starts(wrig: WRig,
                                                                        monkeypatch: pytest.MonkeyPatch) -> None:
    """Restoring is REST, not DTLS. A bridge in both allowlists whose clientkey went away still opens its
    journal and reconciles what a dead process left; it only refuses to start a stream."""
    pre = _seed_lights(wrig.fb)
    hub = Hub()
    _patched_engine(monkeypatch, hub)
    ck = wrig.tmp / "web.clientkey"
    ck.write_text("00" * 16)
    v2, eng = open_engine(wrig.w, wrig.tmp / "fx", wrig.tmp / "fx.db", _env(wrig, ck))  # type: ignore[misc]
    op = eng.start(CANDLE, LIGHTS, "ace")
    eng._runs[op].stop_evt.set()
    eng._runs[op].thread.join(2)  # type: ignore[union-attr]
    eng._runs.clear()
    v2.close()
    env = {k: v for k, v in _env(wrig, ck).items() if not k.startswith("HUE_BRIDGE_UI_CLIENTKEYFILE_")}
    fx = open_engine(wrig.w, wrig.tmp / "fx", wrig.tmp / "fx.db", env)
    assert fx is not None
    v2b, eng2 = fx
    try:
        assert v2b.store.op(op)["close_reason"] == "interrupted" and e9_host(eng2) == []
        assert all(light_signature(wrig.fb.dump["lights"][x]["state"]) == pre[x] for x in LIGHTS)
        with pytest.raises(WriteRefused) as e:
            eng2.start(CANDLE, LIGHTS, "ace")
        assert e.value.reason == "no_streaming_clientkey"
    finally:
        v2b.close()


def test_the_dtls_library_is_a_runtime_dependency() -> None:
    """The image runs `pip install .`; the transport imports `mbedtls`."""
    import tomllib
    from tests._fixtures import REPO
    deps = tomllib.loads((REPO / "pyproject.toml").read_text())["project"]["dependencies"]
    assert any(d.replace(" ", "").startswith("python-mbedtls==2.10.1") for d in deps)


def test_stop_all_fails_and_names_a_light_whose_restore_failed(wrig: WRig, monkeypatch: pytest.MonkeyPatch) -> None:
    """Reconciliation closes an op even when a light's restore failed; `effects stop --all` must not
    report success then: its verdict names the light."""
    from hue_bridge_ui.stream import engine as em
    from hue_bridge_ui.stream.service import stop_all_verdict
    _seed_lights(wrig.fb)
    hub = Hub()
    _patched_engine(monkeypatch, hub)
    ck = wrig.tmp / "web.clientkey"
    ck.write_text("00" * 16)
    v2, eng = open_engine(wrig.w, wrig.tmp / "fx", wrig.tmp / "fx.db", _env(wrig, ck))  # type: ignore[misc]
    op = eng.start(CANDLE, LIGHTS, "ace")
    eng._runs[op].stop_evt.set()
    eng._runs[op].thread.join(2)  # type: ignore[union-attr]
    eng._runs.clear()  # kill -9
    v2.close()
    real_mint = em.mint

    def mint(*a: Any, **k: Any) -> Any:
        h = real_mint(*a, **k)
        real_many = h.write_many

        def write_many(bodies: Any) -> Any:  # light 8's restore never lands
            out = real_many({x: b for x, b in bodies.items() if x != "8"})
            wrig.fb.dump["lights"]["8"]["state"].update({"on": True, "bri": 150, "colormode": "xy", "xy": [0.52, 0.41]})
            return out
        h.write_many = write_many  # type: ignore[method-assign]
        return h
    monkeypatch.setattr(em, "mint", mint)
    v2b, eng2 = open_engine(wrig.w, wrig.tmp / "fx", wrig.tmp / "fx.db", _env(wrig, ck))  # type: ignore[misc]
    try:
        assert v2b.store.op(op)["restore"]["8"] == "failed"
        bad = stop_all_verdict(eng2)
        assert any("8" in x and "restore" in x for x in bad), bad
    finally:
        v2b.close()


def _failed_restore_of_light_8(wrig: WRig, monkeypatch: pytest.MonkeyPatch, ck: Path) -> str:
    """An op whose reconciled restore of light 8 is journaled `failed` (the setup of the test above)."""
    from hue_bridge_ui.stream import engine as em
    _seed_lights(wrig.fb)
    hub = Hub()
    _patched_engine(monkeypatch, hub)
    v2, eng = open_engine(wrig.w, wrig.tmp / "fx", wrig.tmp / "fx.db", _env(wrig, ck))  # type: ignore[misc]
    op = eng.start(CANDLE, LIGHTS, "ace")
    eng._runs[op].stop_evt.set()
    eng._runs[op].thread.join(2)  # type: ignore[union-attr]
    eng._runs.clear()  # kill -9
    v2.close()
    real_mint = em.mint

    def mint(*a: Any, **k: Any) -> Any:
        h = real_mint(*a, **k)
        real_many = h.write_many

        def write_many(bodies: Any) -> Any:  # light 8's restore never lands
            out = real_many({x: b for x, b in bodies.items() if x != "8"})
            wrig.fb.dump["lights"]["8"]["state"].update({"on": True, "bri": 150, "colormode": "xy", "xy": [0.52, 0.41]})
            return out
        h.write_many = write_many  # type: ignore[method-assign]
        return h
    monkeypatch.setattr(em, "mint", mint)
    v2b, _ = open_engine(wrig.w, wrig.tmp / "fx", wrig.tmp / "fx.db", _env(wrig, ck))  # type: ignore[misc]
    v2b.close()
    return op  # the lamp stays unrestorable: a failed restore is retried by every reconcile


def test_ack_failed_clears_one_light_durably_and_writes_nothing(wrig: WRig, monkeypatch: pytest.MonkeyPatch) -> None:
    """`ack-failed` journals an operator_ack naming who and why; the verdict drops that light, and only that
    light, and it stays dropped after the journal is reopened. No bridge write; an ack for a light that did not fail,
    or without who/why, is refused."""
    from hue_bridge_ui.stream.journal import HostJournal, HostKind
    from hue_bridge_ui.stream.service import ACKS_FILE, ack_failed, stop_all_verdict
    ck = wrig.tmp / "web.clientkey"
    ck.write_text("00" * 16)
    op = _failed_restore_of_light_8(wrig, monkeypatch, ck)
    v2, eng = open_engine(wrig.w, wrig.tmp / "fx", wrig.tmp / "fx.db", _env(wrig, ck))  # type: ignore[misc]
    try:
        assert f"restore failed: op {op} light 8" in stop_all_verdict(eng)
        with pytest.raises(ValueError):
            ack_failed(eng, op, "23", "ace", "light 23 never failed")
        with pytest.raises(ValueError):
            ack_failed(eng, op, "8", "ace", " ")
        n_w, n_v2 = len(wrig.fb.writes), len(wrig.fb.v2_writes)
        ack_failed(eng, op, "8", "ace", "lamp unplugged; left as is")
        assert (len(wrig.fb.writes), len(wrig.fb.v2_writes)) == (n_w, n_v2)
        eng.retry_pending()  # the ack releases the outstanding cleanup obligation
        assert stop_all_verdict(eng) == []
        # The ack covers only records already present; a NEW failed restore is not silently acknowledged.
        real = list(v2.journal.records())
        from hue_bridge_ui.stream.journal import HostRecord
        later = HostRecord(real[-1].seq + 1, HostKind.effect_restore,
                           {"op_id": op, "light": "8", "result": "failed"}, real[-1].hash, "x")
        with monkeypatch.context() as mp:
            mp.setattr(v2.journal, "records", lambda: iter(real + [later]))
            assert f"restore failed: op {op} light 8" in stop_all_verdict(eng)
    finally:
        v2.close()
    v2, eng = open_engine(wrig.w, wrig.tmp / "fx", wrig.tmp / "fx.db", _env(wrig, ck))  # type: ignore[misc]
    try:
        assert stop_all_verdict(eng) == []
    finally:
        v2.close()
    j = HostJournal(wrig.tmp / "fx" / ACKS_FILE)
    try:
        (rec,) = list(j.records())
        assert rec.kind is HostKind.operator_ack
        assert {k: rec.payload[k] for k in ("op_id", "light", "by", "why")} == {
            "op_id": op, "light": "8", "by": "ace", "why": "lamp unplugged; left as is"}
    finally:
        j.close()


@pytest.mark.parametrize("result", ["ok", "skipped_stale", "preempted_not_restored"])
def test_a_later_ok_restore_clears_a_durable_failure(wrig: WRig, monkeypatch: pytest.MonkeyPatch, result: str) -> None:
    """Only verified ok clears a failed restore; stale/preempted observations preserve the obligation."""
    from hue_bridge_ui.stream.journal import HostKind, HostRecord
    from hue_bridge_ui.stream.service import durable_restore_failures
    ck = wrig.tmp / "web.clientkey"
    ck.write_text("00" * 16)
    op = _failed_restore_of_light_8(wrig, monkeypatch, ck)
    v2, eng = open_engine(wrig.w, wrig.tmp / "fx", wrig.tmp / "fx.db", _env(wrig, ck))  # type: ignore[misc]
    try:
        assert durable_restore_failures(eng) == [(op, "8")]
        real = list(eng.v2.journal.records())
        later = HostRecord(real[-1].seq + 1, HostKind.effect_restore, {"op_id": op, "light": "8", "result": result},
                           real[-1].hash, "x")
        monkeypatch.setattr(eng.v2.journal, "records", lambda: iter(real + [later]))
        assert durable_restore_failures(eng) == ([] if result == "ok" else [(op, "8")])
    finally:
        v2.close()


def test_ack_teardown_leaves_an_unrelated_crashed_op_untouched(wrig: WRig, monkeypatch: pytest.MonkeyPatch) -> None:
    from hue_bridge_ui.stream.service import ack_failed
    from hue_bridge_ui.writer.v2 import V2Writer
    from tests.stream.test_engine import _wait
    ck = wrig.tmp / "web.clientkey"
    ck.write_text("00" * 16)
    failed = _failed_restore_of_light_8(wrig, monkeypatch, ck)
    v2, eng = open_engine(wrig.w, wrig.tmp / "fx", wrig.tmp / "fx.db", _env(wrig, ck),
                          reconcile_at_open=False)  # type: ignore[misc]
    op = eng.start(CANDLE, ("23",), "ace")
    run = eng._runs[op]
    _wait(lambda: run.frames_sent > 1)
    run.stop_evt.set()
    assert run.thread is not None
    run.thread.join(2)
    eng._runs.clear()  # crashed B beside closed A's failed restore
    rt = Runtime(Settings(db_path=wrig.tmp / "ack-cache.db", env=_env(wrig, ck)))
    rt.effects[B] = (v2, eng)
    before = len(wrig.fb.writes), len(wrig.fb.v2_writes)
    stops: list[str] = []
    real_stop = eng.stop_all

    def stop_all(principal: str, **kwargs: Any) -> list[str]:
        stops.append(principal)
        return real_stop(principal, **kwargs)
    monkeypatch.setattr(eng, "stop_all", stop_all)
    ack_failed(eng, failed, "8", "ace", "keep A; B must remain untouched")
    rt.close(stop_effects=False)
    assert stops == []
    assert (len(wrig.fb.writes), len(wrig.fb.v2_writes)) == before
    again = V2Writer.open(wrig.w, wrig.tmp / "fx", wrig.tmp / "fx.db")
    try:
        assert again.store.op(op)["state"] == "running"
    finally:
        again.close()


@pytest.mark.parametrize("allow", ["effects", "writable"])
def test_stop_all_names_disabled_bridges_debt_without_writing(
        wrig: WRig, monkeypatch: pytest.MonkeyPatch, capsys: Any, allow: str) -> None:
    from hue_bridge_ui.core.bridges import BridgeSpec
    from hue_bridge_ui.stream.service import effects_main
    ck = wrig.tmp / "web.clientkey"
    ck.write_text("00" * 16)
    failed = _failed_restore_of_light_8(wrig, monkeypatch, ck)
    v2, eng = open_engine(wrig.w, wrig.tmp / "fx", wrig.tmp / "fx.db", _env(wrig, ck),
                          reconcile_at_open=False)  # type: ignore[misc]
    op = eng.start(CANDLE, ("23",), "ace")
    run = eng._runs[op]
    run.stop_evt.set()
    assert run.thread is not None
    run.thread.join(2)
    eng._runs.clear()
    v2.close()
    env = {**_env(wrig, ck), "HUE_BRIDGE_UI_WRITABLE_BRIDGES": B if allow == "effects" else "",
           "HUE_BRIDGE_UI_EFFECTS_BRIDGES": "" if allow == "effects" else B}
    # The real runtime checks configured bridge journals even when no engine was opened.
    (wrig.tmp / "disabled").mkdir()
    (wrig.tmp / "fx").rename(wrig.tmp / "disabled" / B)
    settings = Settings(db_path=wrig.tmp / "disabled-cache.db", journal_dir=wrig.tmp / "disabled", env=env,
                        bridges=(BridgeSpec(B, "127.0.0.1"),))
    monkeypatch.setattr("hue_bridge_ui.config.load", lambda: settings)
    # Writable-but-effects-disabled can open the fixture-owned writer, but must never mutate the bridge.
    monkeypatch.setattr(Runtime, "open_writers", lambda self, **kw: None)
    before = len(wrig.fb.writes), len(wrig.fb.v2_writes)
    assert effects_main(["stop", "--all"]) == 1
    err = capsys.readouterr().err
    assert B in err and op in err and failed in err and "light 8" in err
    assert (len(wrig.fb.writes), len(wrig.fb.v2_writes)) == before


def test_ack_cli_opens_without_reconciliation(wrig: WRig, monkeypatch: pytest.MonkeyPatch) -> None:
    from hue_bridge_ui.stream.service import effects_main
    seen: list[bool] = []

    class RuntimeStub:
        effects: dict[str, Any] = {}

        def __init__(self, settings: Any) -> None:
            pass

        def open_writers(self, *, reconcile_effects: bool = True) -> None:
            seen.append(reconcile_effects)

        def close(self, *, stop_effects: bool = True) -> None:
            seen.append(stop_effects)

    monkeypatch.setattr("hue_bridge_ui.runtime.Runtime", RuntimeStub)
    monkeypatch.setattr("hue_bridge_ui.config.load", lambda: object())
    assert effects_main(["ack-failed", "unknown", "8", "--by", "ace", "--why", "unplugged"]) == 2
    assert seen == [False, False]  # neither open nor teardown may reconcile or stop unrelated ops


@pytest.mark.parametrize("field", ["by", "why"])
def test_ack_failed_rejects_the_existing_journal_credential_denylist(
        wrig: WRig, monkeypatch: pytest.MonkeyPatch, field: str) -> None:
    from hue_bridge_ui.stream.journal import HostPersistRefused
    from hue_bridge_ui.stream.service import ACKS_FILE, ack_failed
    ck = wrig.tmp / "web.clientkey"
    ck.write_text("00" * 16)
    op = _failed_restore_of_light_8(wrig, monkeypatch, ck)
    v2, eng = open_engine(wrig.w, wrig.tmp / "fx", wrig.tmp / "fx.db", _env(wrig, ck))
    synthetic = "synthetic-forbidden-ack-value"
    v2.journal._forbid = frozenset({synthetic})
    try:
        args = {"by": "operator", "why": "unplugged", field: synthetic}
        with pytest.raises(HostPersistRefused):
            ack_failed(eng, op, "8", **args)
        path = wrig.tmp / "fx" / ACKS_FILE
        assert not path.exists() or synthetic not in path.read_text()
    finally:
        v2.close()


@pytest.mark.parametrize("fail_startup", [False, True])
def test_main_runs_schedules_and_effects_and_closes_both(
        wrig: WRig, monkeypatch: pytest.MonkeyPatch, fail_startup: bool) -> None:
    import threading
    import hue_bridge_ui.runtime as runtime
    from hue_bridge_ui.config import ConfigError
    from hue_bridge_ui.core.bridges import BridgeSpec
    from hue_bridge_ui.backend.hue_v1_rules import HueV1RulesBackend
    from hue_bridge_ui.writer.writer import BridgeWriter

    pre = _seed_lights(wrig.fb)
    hub = Hub()
    _patched_engine(monkeypatch, hub)
    ck = wrig.tmp / "web.clientkey"
    ck.write_text("00" * 16)
    env = {**_env(wrig, ck), "HUE_BRIDGE_UI_WRITABLE_BRIDGES": B, "HUE_BRIDGE_UI_EFFECTS_BRIDGES": B}
    settings = Settings(bridges=(BridgeSpec(B, "127.0.0.1"),), db_path=wrig.tmp / "cache.db",
                        journal_dir=wrig.tmp / "j", env=env, poll_s=0.01)
    monkeypatch.setattr(runtime, "load", lambda **kw: settings)
    monkeypatch.setattr(Runtime, "start_live", lambda self: None)
    keys = object()
    monkeypatch.setattr(runtime, "sched_keyfiles_from_env", lambda bid, env: keys)
    opened: list[Any] = []

    def writer_open(*a: Any, **kw: Any) -> Any:
        opened.append(kw["sched_keys"])
        return wrig.w

    monkeypatch.setattr(BridgeWriter, "open", writer_open)
    monkeypatch.setattr(wrig.w, "sched_token", "synthetic-schedule-token")
    writer_closed: list[bool] = []
    monkeypatch.setattr(wrig.w, "close", lambda: writer_closed.append(True))
    checked = threading.Event()
    monkeypatch.setattr(HueV1RulesBackend, "check_schedules", lambda self, bid: (checked.set() or []))
    seen: list[Any] = []

    def serve(rt: Runtime) -> None:
        assert opened == [keys]
        assert checked.wait(2), "schedule checker did not run"
        v2, eng = rt.effects[B]
        assert eng._retry_thread is not None and eng._retry_thread.is_alive()
        op = eng.start(CANDLE, LIGHTS, "ace")
        for lid in LIGHTS:
            wrig.fb.dump["lights"][lid]["state"].update({"on": True, "bri": 3})
        seen.append((rt, eng, op))
        if fail_startup:
            raise ConfigError("application startup failed after services opened")

    monkeypatch.setattr(runtime, "serve", serve)
    assert runtime.main(["serve"]) == (2 if fail_startup else 0)
    rt, eng, op = seen[0]
    assert rt._sched_stop.is_set() and not rt._sched_thread.is_alive()
    assert eng._retry_thread is None and not eng._runs
    assert writer_closed == [True]
    assert all(light_signature(wrig.fb.dump["lights"][x]["state"]) == pre[x] for x in LIGHTS)
    rt.close()
    assert writer_closed == [True]


def test_effects_ack_failed_cli_requires_who_and_why() -> None:
    import subprocess
    import sys
    out = subprocess.run([sys.executable, "-m", "hue_bridge_ui", "effects", "ack-failed", "op", "8"],
                         capture_output=True, text=True)
    assert out.returncode == 2 and "--by" in out.stderr


@pytest.mark.parametrize("key", ["missing", "malformed"])
def test_an_unusable_clientkey_still_recovers_and_refuses_starts(wrig: WRig, monkeypatch: pytest.MonkeyPatch,
                                                                 key: str) -> None:
    """The clientkey is configured but missing or malformed. Recovery needs the journal and the
    REST key, not the clientkey: open_engine still opens the journal, reconciles a dead process's op and refuses
    starts."""
    pre = _seed_lights(wrig.fb)
    hub = Hub()
    _patched_engine(monkeypatch, hub)
    ck = wrig.tmp / "web.clientkey"
    ck.write_text("00" * 16)
    v2, eng = open_engine(wrig.w, wrig.tmp / "fx", wrig.tmp / "fx.db", _env(wrig, ck))  # type: ignore[misc]
    op = eng.start(CANDLE, LIGHTS, "ace")
    eng._runs[op].stop_evt.set()
    eng._runs[op].thread.join(2)  # type: ignore[union-attr]
    eng._runs.clear()
    v2.close()
    bad = wrig.tmp / "gone.clientkey"
    if key == "malformed":
        bad.write_text("not hex")
    try:
        fx = open_engine(wrig.w, wrig.tmp / "fx", wrig.tmp / "fx.db", _env(wrig, bad))
    except Exception as e:  # noqa: BLE001  the defect: the clientkey blocks recovery
        pytest.fail(f"recovery blocked by an unusable clientkey: {e!r}")
    assert fx is not None
    v2b, eng2 = fx
    try:
        assert v2b.store.op(op)["close_reason"] == "interrupted" and e9_host(eng2) == []
        assert all(light_signature(wrig.fb.dump["lights"][x]["state"]) == pre[x] for x in LIGHTS)
        with pytest.raises(WriteRefused) as e:
            eng2.start(CANDLE, LIGHTS, "ace")
        assert e.value.reason == "no_streaming_clientkey"
    finally:
        v2b.close()


def _dialled(wrig: WRig, monkeypatch: pytest.MonkeyPatch, extra: dict[str, str]) -> tuple[str, int]:
    """Open the engine with a clientkey and build its transport once; return (host, port) `DtlsStream` got."""
    import hue_bridge_ui.stream.service as svc
    got: list[tuple[str, int]] = []
    monkeypatch.setattr(svc, "DtlsStream", lambda ip, identity, psk, port=2100: got.append((ip, port)))
    factories: list[Any] = []

    def keep(f: Any) -> Any:
        factories.append(f)
        return f
    ck = wrig.tmp / "web.clientkey"
    ck.write_text("00" * 16)
    fx = open_engine(wrig.w, wrig.tmp / "fx", wrig.tmp / "fx.db", {**_env(wrig, ck), **extra}, transport_wrap=keep)
    assert fx is not None
    try:
        factories[0]()
    finally:
        fx[0].close()
    return got[0]


def test_stream_endpoint_default_is_the_bridge_address_port_2100(wrig: WRig, monkeypatch: pytest.MonkeyPatch) -> None:
    assert _dialled(wrig, monkeypatch, {}) == (wrig.w.reader.ip, 2100)


def test_stream_endpoint_override_reaches_dtls(wrig: WRig, monkeypatch: pytest.MonkeyPatch) -> None:
    """A container deployment reaches each bridge's UDP 2100 through a host relay (`scripts/udp_session_relay.py`)."""
    env = {f"HUE_BRIDGE_UI_STREAM_ENDPOINT_{B}": "host.docker.internal:18454",
           "HUE_BRIDGE_UI_STREAM_ENDPOINT_EC5EEDFFFEB09B94": "host.docker.internal:18451"}  # another bridge's: not used
    assert _dialled(wrig, monkeypatch, env) == ("host.docker.internal", 18454)


@pytest.mark.parametrize(("key", "value"), [
    (f"HUE_BRIDGE_UI_STREAM_ENDPOINT_{B}", "host.docker.internal"), (f"HUE_BRIDGE_UI_STREAM_ENDPOINT_{B}", "h:0"),
    (f"HUE_BRIDGE_UI_STREAM_ENDPOINT_{B}", "h:65536"), (f"HUE_BRIDGE_UI_STREAM_ENDPOINT_{B}", ":18454"),
    (f"HUE_BRIDGE_UI_STREAM_ENDPOINT_{B}", "h:1:2"), (f"HUE_BRIDGE_UI_STREAM_ENDPOINT_{B}", "[::1]:2100"),
    (f"HUE_BRIDGE_UI_STREAM_ENDPOINT_{B}", ""), ("HUE_BRIDGE_UI_STREAM_ENDPOINT_MIDDLE", "h:18454"),
    ("HUE_BRIDGE_UI_STREAM_ENDPOINT_", "h:18454")])
def test_malformed_stream_endpoint_refuses_startup(wrig: WRig, key: str, value: str) -> None:
    from hue_bridge_ui.config import ConfigError
    rt = Runtime(Settings(db_path=wrig.tmp / "cache.db", journal_dir=wrig.tmp / "j", env={key: value}))
    try:
        with pytest.raises(ConfigError, match="HUE_BRIDGE_UI_STREAM_ENDPOINT_"):
            rt.open_writers()
    finally:
        rt.close()
    with pytest.raises(ValueError, match="HUE_BRIDGE_UI_STREAM_ENDPOINT_"):  # and never opens the journal
        open_engine(wrig.w, wrig.tmp / "fx", wrig.tmp / "fx.db", {**_env(wrig, None), key: value})
    assert not (wrig.tmp / "fx").exists()


def test_stop_all_fails_when_a_bridges_effects_could_not_open(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any) -> None:
    """A default-on effects bridge skipped at open (its /auth/v1 failed) may still
    run a bridge-resident sequence nobody stopped, so `stop --all` never reports success for it."""
    from hue_bridge_ui.core.bridges import BridgeSpec
    from hue_bridge_ui.stream.service import effects_main
    settings = Settings(db_path=tmp_path / "c.db", journal_dir=tmp_path / "j", env={},
                        bridges=(BridgeSpec(B, "127.0.0.1"),))
    monkeypatch.setattr("hue_bridge_ui.config.load", lambda: settings)

    def open_writers(self: Runtime, **kw: Any) -> None:
        self.effects_unavailable[B] = f"{B}: GET /auth/v1: HTTP 503"
    monkeypatch.setattr(Runtime, "open_writers", open_writers)
    assert effects_main(["stop", "--all"]) == 1
    err = capsys.readouterr().err
    assert f"{B}: effects unavailable" in err and "sequences were not stopped" in err
