"""Exercise the actual B-gate subprocess and SIGTERM/restart before using the live rig."""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time

import pytest

from tests.compiler.test_install import R, r  # noqa: F401
from tests.e2e.test_effects_bridge import SPEC
from tests.harness.sequence_recovery import recover_sequences
from hue_bridge_ui.writer.allowlist import Allowlist
from hue_bridge_ui.writer.writer import light_signature
from tests._fixtures import HOUSE_ENV


def _wait(proc: subprocess.Popen[str], timeout: float = 25) -> int:
    """`proc.wait`, but a product still running at the deadline is made to dump every thread's stack (faulthandler on
    SIGUSR1, `tests/e2e/sequence_product.py`) and the dump is the failure message: a hang shows where it is."""
    try:
        return proc.wait(timeout)
    except subprocess.TimeoutExpired:
        proc.send_signal(signal.SIGUSR1)
        time.sleep(2)
        proc.kill()
        _, err = proc.communicate(timeout=10)
        raise AssertionError(f"product pid {proc.pid} still running {timeout} s after the signal; its stacks:\n"
                             f"{err[-12000:]}") from None


def test_sequence_product_outage_and_adoption(r: R, monkeypatch: pytest.MonkeyPatch) -> None:
    bid = r.w.bridge_id
    r.w.allowlist = Allowlist(r.w.allowlist.writable, r.w.allowlist.test_destructive, frozenset({bid}))
    state = r.tmp / "sequence-0"
    state.mkdir()
    env = {**{k: v for k, v in os.environ.items() if not k.startswith(("HUE_BRIDGE_UI_", "PYTEST"))}, **HOUSE_ENV}
    env.update(HUE_BRIDGE_UI_BRIDGES=f"{bid}@127.0.0.1:{r.port}", HUE_BRIDGE_UI_CA=str(r.pki.ca),
               HUE_BRIDGE_UI_WRITABLE_BRIDGES=bid, HUE_BRIDGE_UI_EFFECTS_BRIDGES=bid,
               HUE_BRIDGE_UI_FX_WRITE_VIA=f"127.0.0.1:{r.pport}:{r.pca}")
    env[f"HUE_BRIDGE_UI_KEYFILE_{bid}"] = str(r.keyfile)
    (state / "recovery-wiring.json").write_text(json.dumps({"ip": "127.0.0.1", "port": r.port,
        "keyfile": str(r.keyfile), "ca": str(r.pki.ca), "app_id": "test"}))
    pre = light_signature(r.rb.dump["lights"]["8"]["state"])

    def start():
        p = subprocess.Popen([sys.executable, "-m", "tests.e2e.sequence_product", str(state)], env=env,
                             text=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        hello = p.stdout.readline()
        assert hello and json.loads(hello)["ready"], p.stderr.read()
        return p

    def do(p, cmd, **kw):
        p.stdin.write(json.dumps({"cmd": cmd, **kw}) + "\n")
        p.stdin.flush()
        answer = json.loads(p.stdout.readline())
        assert "error" not in answer, answer
        return answer

    p = start()
    try:
        installed = do(p, "install", spec={**SPEC, "target_group": "82"}, name="Outage")
        op = do(p, "start", receipt=installed["receipt"])["op"]
        p.send_signal(signal.SIGTERM)
        assert _wait(p) == 0
        at = len(r.rb.writes)
        r.rb.advance(6)
        p = start()
        assert do(p, "op", op=op["op_id"])["op"]["state"] == "running"
        assert len(r.rb.writes) == at  # real restart is zero-write while helper runs
        p.send_signal(signal.SIGTERM)
        assert _wait(p) == 0
        # Adoption runs under a NEW coordinator run: the dead run's staged key dir is gone (measured live).
        # Recovery must use the adopter's own HUE_BRIDGE_UI_KEYFILE_<BID>, never the wiring's recorded path.
        wiring = json.loads((state / "recovery-wiring.json").read_text())
        (state / "recovery-wiring.json").write_text(json.dumps({**wiring, "keyfile": str(r.tmp / "gone" / "web.key")}))
        monkeypatch.setenv(f"HUE_BRIDGE_UI_KEYFILE_{bid}", str(r.keyfile))
        assert recover_sequences(r.w, r.tmp, via=("127.0.0.1", r.pport, r.pca), proxy=r.px)
        assert light_signature(r.rb.dump["lights"]["8"]["state"]) == pre
        assert recover_sequences(r.w, r.tmp, via=("127.0.0.1", r.pport, r.pca), proxy=r.px) == []
    finally:
        if p.poll() is None:
            p.send_signal(signal.SIGTERM)
            _wait(p)


@pytest.mark.parametrize("mode", ["timeout", "eof"])
def test_product_read_failure_records_cause_and_exit_before_cleanup(tmp_path, mode) -> None:
    from tests.e2e.test_effects_stream import Product
    p = Product.__new__(Product)
    p.err_path = tmp_path / "stderr.log"
    p.err_path.write_text("")
    script = "import time; time.sleep(30)" if mode == "timeout" else "raise SystemExit(7)"
    p.proc = subprocess.Popen([sys.executable, "-c", script], text=True, stdout=subprocess.PIPE,
                              stdin=subprocess.PIPE)
    try:
        result = p._line(0.1 if mode == "timeout" else 5)
        assert result["cause"] == mode
        assert result["pid"] == p.proc.pid
        assert result["rc"] == (-signal.SIGTERM if mode == "timeout" else 7)
        assert result["rc_before_cleanup"] is None if mode == "timeout" else result["rc_before_cleanup"] == 7
        record = json.loads(p.err_path.read_text().splitlines()[-1])
        assert record == {"product_read_failure": result}
    finally:
        if p.proc.poll() is None:
            p.proc.kill()
        p.proc.wait(5)


def test_sequence_diagnostics_capture_exact_safe_reads_and_restore_arguments(monkeypatch, capsys) -> None:
    from types import SimpleNamespace
    from hue_bridge_ui.core.address import Address, Class
    from tests.e2e.sequence_product import install_diagnostics
    import hue_bridge_ui.control.sequence as module
    light = {"state": {"on": True, "bri": 148, "xy": [0.2941, 0.2708], "reachable": True},
             "capabilities": {"control": {"colorgamut": [[0.1, 0.2]]}}, "secret": "do-not-copy"}
    rule = {"name": "sequence ha:ABC123", "timestriggered": 43, "lasttriggered": "2026-11-08T03:30:13",
            "actions": [{"address": "/groups/90/action", "method": "PUT", "body": {"bri": 180, "transitiontime": 10}}],
            "owner": "do-not-copy"}
    bodies = {"/lights/23": light, "/rules/130": rule}
    from hue_bridge_ui.core.address import canonical
    writer = SimpleNamespace(_read=lambda addr: bodies[canonical(addr)])
    calls = []
    monkeypatch.setattr(module, "restore_is_safe", lambda *args: calls.append(args) or False)
    # Restore the process-global seam after this test, as a real product has its own interpreter.
    original = module.restore_is_safe
    try:
        install_diagnostics(writer)
        assert writer._read(Address(Class.lights, "23")) is light
        assert writer._read(Address(Class.rules, "130")) is rule
        expected = {"on": True, "bri": 180, "xy": [0.5, 0.4]}
        gamut = [[0.1, 0.2]]
        assert module.restore_is_safe(light["state"], expected, 100, 105, gamut) is False
        assert calls == [(light["state"], expected, 100, 105, gamut)]
        rows = [json.loads(s) for s in capsys.readouterr().err.splitlines()]
        assert rows[0]["sequence_read"]["body"]["state"] == light["state"]
        assert rows[1]["sequence_read"]["body"]["actions"] == rule["actions"]
        safety = rows[2]["sequence_restore_safety"]
        assert safety == {"readback": light["state"], "last_commanded": expected,
                          "closed_at": 100, "now": 105, "gamut": gamut, "safe": False}
        assert "do-not-copy" not in json.dumps(rows)
    finally:
        module.restore_is_safe = original


def test_sequence_switch_stop_diagnostic_selection_is_bounded_and_requires_its_own_record(tmp_path) -> None:
    from tests.harness import coordinator as c
    row = c.validate_selection(["tests/harness/sequence_b3_gate.py", "--proxy"])
    assert row.name == "effects-bridge-b3" and row.recovery_kind == "effects"
    assert row.ids == ("seq-switch-stop",) and row.bound_s == 240
    with pytest.raises(c.CoordinatorRefused):
        c.validate_selection([row.file, "-k", "anything"])
    run = "00000000-0000-0000-0000-00000000000a"
    owner = c.Ownership(tmp_path, run, row.name)
    owner.acquire()
    try:
        c.save(tmp_path / run / c.COMPLETION_RECORD,
               {"run": run, "selection": "effects-bridge", "ids": ["seq-switch-stop"], "e9": True})
        assert not owner.completed(tmp_path / run)
        c.save(tmp_path / run / c.COMPLETION_RECORD,
               {"run": run, "selection": row.name, "ids": ["seq-switch-stop"], "e9": True})
        assert owner.completed(tmp_path / run)
    finally:
        owner.close()


@pytest.mark.parametrize("foreign,verdict", [([{"rule": "14"}], "discarded"), ([], "fail")])
def test_switch_stop_diagnostic_records_contamination_without_certifying_completion(tmp_path, monkeypatch, foreign, verdict) -> None:
    from types import SimpleNamespace
    from tests.harness import sequence_b3_gate as gate
    reports, recovered = [], []
    product = SimpleNamespace(close=lambda: None)
    watch = SimpleNamespace(foreign=foreign, start=lambda: None, stop=lambda: None)
    monkeypatch.setattr(gate, "SequenceProduct", lambda *args: product)
    monkeypatch.setattr(gate, "ForeignRules", lambda reader: watch)
    def interrupted(*args, **kwargs):
        raise AssertionError("observed product assertion")
    monkeypatch.setattr(gate, "command", interrupted)
    monkeypatch.setattr(gate, "recover_probe", lambda p: recovered.append(True))
    completion = tmp_path / "completed.json"
    monkeypatch.setenv("HUE_BRIDGE_UI_RIG_COMPLETION_RECORD", str(completion))
    p = SimpleNamespace(evidence=tmp_path / "evidence", reader=None,
                        ledger=SimpleNamespace(touch=lambda *args: None),
                        light=lambda lid: {"on": True, "bri": 60},
                        save=lambda name, record: reports.append(record.copy()))
    with pytest.raises(AssertionError, match="observed product assertion"):
        gate.test_b3_diagnostic(p, monkeypatch)
    assert reports[0]["verdict"] == verdict
    assert reports[0]["source_other"] == foreign
    assert reports[0]["failure"] == "observed product assertion"
    assert recovered == [True] and not completion.exists()


def test_bridge_observation_window_uses_calibration() -> None:
    from tests.e2e.test_effects_bridge import observation_window
    assert observation_window(0) == 57
    assert observation_window(1.181079178) == 79
    assert observation_window(2) == 93


def test_bridge_step_edges_ignore_transition_crossings() -> None:
    from tests.e2e.test_effects_bridge import changes
    samples = [(0, 60), (0.2, 60), (1, 110), (1.2, 140), (1.4, 180), (1.6, 180),
               (4.4, 110), (4.6, 110), (7.4, 60), (7.6, 60)]
    assert changes(samples) == [(1.4, 180), (4.4, 110), (7.4, 60)]


def test_bridge_step_edges_skip_the_mid_step_baseline() -> None:
    """The dwell sampler measures whole dwells only: a sampler that starts mid-step must not count that partial step as an
    interval (measured live: a first 'interval' of 0.42 s against a 3 s dwell)."""
    from tests.e2e.test_effects_bridge import changes
    samples = [(0.0, 180), (0.2, 180), (0.4, 140), (0.6, 110), (3.6, 110), (3.8, 80), (4.0, 60), (7.0, 60), (7.2, 180), (7.4, 180)]
    assert changes(samples) == [(0.6, 110), (4.0, 60), (7.2, 180)]
    assert changes([]) == []


def test_foreign_sequence_rule_trigger_discards_fake_bridge(r: R) -> None:
    from tests.e2e.test_effects_bridge import ForeignRules
    # A real fake-bridge rules GET, with the same read-only interface used by the live probe.
    from tests.harness.recording_proxy import make_reader
    reader = make_reader("127.0.0.1", r.w.bridge_id, r.keyfile, ca=r.pki.ca, port=r.port)
    action = lambda addr: {"address": addr, "method": "PUT", "body": {"bri": 77}}
    r.rb.dump["rules"] = {
        "1": {"name": "house", "actions": [action("/groups/90/action")], "lasttriggered": "none"},
        "2": {"name": "sequence ha:ABC123", "actions": [action("/groups/90/action")], "lasttriggered": "none"},
        "3": {"name": "unrelated", "actions": [action("/lights/24/state")], "lasttriggered": "none"},
        "4": {"name": "closet", "actions": [action("/lights/8/state")], "lasttriggered": "none"},
    }
    watch = ForeignRules(reader)
    watch.sample()
    assert watch.foreign == []
    for rid, rule in r.rb.dump["rules"].items():
        r.rb._run(rid, rule)  # bridge engine fires mid-window, then the observer reads over TLS
    watch.sample()
    assert {row["rule"] for row in watch.foreign} == {"1", "4"}
    watch.sample()
    assert len(watch.foreign) == 2


def test_bridge_discard_replaces_trial_and_never_counts_failure(monkeypatch) -> None:
    from types import SimpleNamespace
    import tests.e2e.test_effects_bridge as t
    trials, cleanup, reports = [], [], []
    watches = iter([SimpleNamespace(foreign=[{"rule": "1"}], start=lambda: None, stop=lambda: None),
                    SimpleNamespace(foreign=[], start=lambda: None, stop=lambda: None)])
    monkeypatch.setattr(t, "ForeignRules", lambda reader: next(watches))
    def trial(probe, rep, attempt):
        trials.append(attempt)
        if attempt == 0:
            raise AssertionError("foreign rule interrupted an assertion")
    monkeypatch.setattr(t, "_bridge_trial", trial)
    monkeypatch.setattr(t, "recover_probe", lambda p: cleanup.append(True))
    monkeypatch.setattr(t, "PASSED", set())
    monkeypatch.setattr(t, "JITTER", {})
    p = SimpleNamespace(reader=None, save=lambda name, report: reports.append(report))
    t.test_bridge_b1_to_b5(p, 0)
    assert trials == [0, 1] and cleanup == [True, True]
    assert [r["verdict"] for r in reports] == ["discarded", "pass"]
    assert t.PASSED == {0}


def test_container_receipt_must_name_this_run(tmp_path) -> None:
    """The container evidence is the CURRENT run's receipt only (a live run once read an older run's stale file
    while its own container failed rc=1)."""
    from tests.e2e.test_effects_bridge import studio_report
    result = tmp_path / "host-result.json"
    good = {"frames": 750, "elapsed_s": 30.0, "source": "host container"}
    result.write_text(json.dumps({**good, "run": "old-run"}))
    with pytest.raises(AssertionError, match="did not report for run new-run"):
        studio_report(result, "new-run", timeout_s=0.5)
    result.write_text(json.dumps({**good, "run": "new-run"}))
    assert studio_report(result, "new-run", timeout_s=0.5)["run"] == "new-run"


# ---- strict count + order with a two-poll debounce;
# interval jitter recorded, not gating.

def _cycle(n_steps: int, dwell: float = 3.0, poll: float = 0.2, offsets: dict[int, float] | None = None
           ) -> list[tuple[float, int]]:
    """Ideal bridge samples: steps 60 -> 180 -> 110 -> 60 ..., each held `dwell` s (step i shifted by offsets[i])."""
    order, out, t = (60, 180, 110), [], 0.0
    starts = [i * dwell + (offsets or {}).get(i, 0.0) for i in range(n_steps + 1)]
    while t < starts[-1]:
        step = max(i for i, s in enumerate(starts) if s <= t + 1e-9)
        out.append((round(t, 3), order[step % 3]))
        t += poll
    return out


def test_sampler_single_poll_spurious_value_is_debounced_and_recorded() -> None:
    from tests.e2e.test_effects_bridge import b2_gate
    samples = _cycle(20)
    i = next(k for k, (t, v) in enumerate(samples) if v == 180 and samples[k - 1][1] == 180 and
             samples[k + 1][1] == 180 and t > 4)
    samples[i] = (samples[i][0], 60)  # a measured live shape: one 60 between two 180 reads
    failures, record = b2_gate(samples)
    assert failures == []
    assert record["glitches"] == [{"t": samples[i][0], "value": 60, "between": 180}]


def test_sampler_two_poll_spurious_value_fails_order() -> None:
    from tests.e2e.test_effects_bridge import b2_gate
    samples = _cycle(20)
    i = next(k for k, (t, v) in enumerate(samples) if v == 180 and samples[k - 1][1] == 180 and
             samples[k + 2][1] == 180 and t > 4)
    samples[i], samples[i + 1] = (samples[i][0], 60), (samples[i + 1][0], 60)
    failures, _ = b2_gate(samples)
    assert any(f.startswith("order") for f in failures), failures


def test_sampler_interval_far_off_nominal_is_recorded_not_gating() -> None:
    from tests.e2e.test_effects_bridge import b2_gate
    samples = _cycle(20, offsets={k: 1.2 for k in range(6, 21)})  # one 4.2 s interval
    failures, record = b2_gate(samples)
    assert failures == []
    assert abs(record["max_deviation"] - 1.2) < 0.25 and record["n"] == len(record["intervals"]) >= 18


def test_sampler_missing_step_fails_count() -> None:
    from tests.e2e.test_effects_bridge import b2_gate
    # step 0 is the mid-step baseline (never an edge): _cycle(n) gives n-1 edges = n-2 intervals
    failures, _ = b2_gate(_cycle(19))  # one step short: 17 intervals
    assert any(f.startswith("count") for f in failures), failures
    assert b2_gate(_cycle(20))[0] == []


# ---- fade line: a value strictly between the last confirmed step
# and the next compiled step, on that commanded fade line, is in transition: recorded with its hold, never an edge.


def test_fade_line_out_of_order_and_missing_steps_still_fail() -> None:
    from tests.e2e.test_effects_bridge import b2_gate
    samples = _cycle(20)
    i = next(k for k, (t, v) in enumerate(samples) if v == 180 and samples[k - 1][1] == 180 and
             samples[k + 2][1] == 180 and t > 4)
    samples[i], samples[i + 1] = (samples[i][0], 60), (samples[i + 1][0], 60)
    assert any(f.startswith("order") for f in b2_gate(samples)[0])
    assert any(f.startswith("count") for f in b2_gate(_cycle(19))[0])

