"""Sequence gates. Coordinator only; process outage is real, observer is read-only."""
from __future__ import annotations

import json
import math
import os
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from hue_bridge_ui.writer.writer import light_signature, signature_matches
from tests.e2e.probes_effects import B, Probe, RESULTS, probe, recover_probe  # noqa: F401

PASSED: set[int] = set()
from tests.e2e.test_effects_stream import Product

SPEC = {"kind": "sequence", "steps": [{"xy": [0.3, 0.3], "bri": 60},
        {"xy": [0.5, 0.4], "bri": 180}, {"xy": [0.2, 0.3], "bri": 110}],
        "dwell_s": 3, "target_group": "90", "fade_s": 1, "order": "sequence", "loop": True}


class SequenceProduct(Product):
    def __init__(self, p: Probe, state: Path) -> None:
        self.p = p
        env = {k: v for k, v in os.environ.items() if not k.startswith(("HUE_BRIDGE_UI_COORDINATOR", "PYTEST"))}
        port = p.w._session._base.rsplit(":", 1)[1]
        env.update(HUE_BRIDGE_UI_BRIDGES=f"{B}@{p.ip}", HUE_BRIDGE_UI_SSE="0", HUE_BRIDGE_UI_DB=str(state / "cache.db"),
                   HUE_BRIDGE_UI_FX_WRITE_VIA=f"127.0.0.1:{port}:{p.px.log_path.parent / 'proxy-pki' / 'test-root.pem'}")
        state.mkdir(parents=True, exist_ok=True)
        from hue_bridge_ui.bridge.client import DEFAULT_CA
        wiring = {"ip": p.ip, "port": int(os.environ.get("HUE_BRIDGE_UI_BRIDGE_PORT") or 443),
                  "keyfile": os.environ[f"HUE_BRIDGE_UI_KEYFILE_{B}"],
                  "ca": str(os.environ.get("HUE_BRIDGE_UI_CA") or DEFAULT_CA), "app_id": p.web_id}
        marker = state / "recovery-wiring.json"
        marker.write_text(json.dumps(wiring))
        os.chmod(marker, 0o600)
        with marker.open("r") as durable:
            os.fsync(durable.fileno())
        self.err_path = state / "product-stderr.log"
        with self.err_path.open("a") as err:
            self.proc = subprocess.Popen([sys.executable, "-m", "tests.e2e.sequence_product", str(state)],
                                         env=env, text=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=err)
        self.started = time.monotonic()
        hello = self._line(90)
        if not hello.get("ready"):
            self._reap()
            raise RuntimeError(f"sequence product failed: {hello}: {self.err_path.read_text()[-2000:]}")
        self.pid = int(hello["pid"])


def canary_put(p: Probe, cls: str, rid: str, sub: str, body: dict[str, Any]) -> None:
    if cls == "lights":
        p.canary.stale_sequence_light(rid, p.ledger)
    else:
        from hue_bridge_ui.core.address import Class
        # Product is stopped; read its durable receipt, not a forged helper id.
        matches = []
        from hue_bridge_ui.writer.journal import ReceiptStore
        for directory in p.evidence.parent.glob("sequence-*"):
            store = ReceiptStore(directory / "receipts.db")
            try:
                receipt = store.lookup(B, Class.sensors, rid)
                if receipt is not None:
                    matches.append(receipt)
            finally:
                store.close()
        assert len(matches) == 1
        p.canary.sequence_stop(rid, matches[0])


def command(prod: SequenceProduct, action: str, **kw: Any) -> dict[str, Any]:
    result = prod.do(action, **kw)
    assert "error" not in result and "eof" not in result, result
    return result


def observe(p: Probe, seconds: float, rules: tuple[str, ...] = (),
            triggers: list[dict[str, Any]] | None = None) -> list[tuple[float, int]]:
    """Light 23 bri per poll. With `rules`, also each installed sequence rule's lasttriggered and
    timestriggered on EVERY poll, appended to `triggers`, so a non-endpoint read comes with which rule fired when.
    The rule GETs run beside the light GET, so the light poll keeps its cadence as far as the bridge allows."""
    out = []
    end = time.monotonic() + seconds
    pool = ThreadPoolExecutor(max_workers=len(rules)) if rules and triggers is not None else None
    try:
        while time.monotonic() < end:
            futures = [pool.submit(p.reader.get_class, f"rules/{rid}") for rid in rules] if pool else []
            out.append((time.monotonic(), int(p.light("23")["bri"])))
            if pool is not None and triggers is not None:
                row: dict[str, Any] = {"t": out[-1][0]}
                for rid, future in zip(rules, futures):
                    rule = future.result()
                    row[rid] = [str(rule.get("lasttriggered", "none")), int(rule.get("timestriggered", 0))]
                triggers.append(row)
            time.sleep(0.2)
    finally:
        if pool is not None:
            pool.shutdown(wait=True)
    return out


def sequence_rules(p: Probe, helper: str) -> tuple[str, ...]:
    """The installed rules that read the helper (r0..rN of this sequence), in id order."""
    rules = p.reader.get_class("rules")
    return tuple(sorted((rid for rid, row in rules.items() if any(
        str(c.get("address", "")).startswith(f"/sensors/{helper}/") for c in row.get("conditions") or [])), key=int))


def rule_fires(triggers: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Each poll where a rule's timestriggered moved: which rule, when observed, by how much (delta > 1 between two
    polls = that rule fired more than once in one poll gap). Recorded, not gating."""
    out: list[dict[str, Any]] = []
    for a, b in zip(triggers, triggers[1:]):
        for rid in (k for k in b if k != "t"):
            if rid in a and b[rid][1] != a[rid][1]:
                out.append({"rule": rid, "t": b["t"], "delta": b[rid][1] - a[rid][1], "lasttriggered": b[rid][0]})
    return out


NEXT = {60: 180, 180: 110, 110: 60}  # compiled step order


def on_fade_line(previous: int, target: int, value: int) -> bool:
    """strictly between the last confirmed step and the step it fades to."""
    return min(previous, target) < value < max(previous, target)


def changes(samples: list[tuple[float, int]]) -> list[tuple[float, int]]:
    # Fade is 1s: use only exact step endpoints, not intermediate transition samples. The first sample is a
    # baseline, never an edge: observing from mid-step would otherwise make a partial first interval
    # (a live run: 0.42 s and 1.06 s first "intervals").
    out: list[tuple[float, int]] = []
    last = samples[0][1] if samples else None
    for (t, bri), (_, following) in zip(samples, samples[1:]):
        # A fade can cross another endpoint (60 -> 180 crosses 110). Require a
        # second consecutive sample there; timestamp the first, not the confirmation.
        # the bridge may report the target once and then a mid-fade value on the line last -> target
        # (a live rep: 180, 110 once, 173 held); that in-transition read confirms the target too.
        if bri in (60, 180, 110) and (following == bri or (
                last in NEXT and NEXT[last] == bri and on_fade_line(last, bri, following))):
            if bri != last:
                out.append((t, bri))
            last = bri
    return out


def in_transition(samples: list[tuple[float, int]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """the decision evidence: every non-endpoint run of reads, classified against the commanded fade lines of the step
    currently held on two consecutive polls: the line INTO it (previous held step -> it) and the line OUT of it
    (it -> its compiled successor). One live rep: 180 held, 110 read once, 173 held -> out of 180, [180,110].
    Another: 180 held, 110 held two polls, 153 held -> into 110, [180,110]. On either line: in transition
    (value, polls, hold, between which steps). Anywhere else: off the fade line, which fails order. Reads before any
    held step (a sampler starting mid-fade) are not judged."""
    runs: list[list[tuple[float, int]]] = []
    held: int | None = None
    before: int | None = None
    sides: list[tuple[int | None, int | None]] = []
    for i, (t, bri) in enumerate(samples):
        if bri in NEXT:
            if i > 0 and samples[i - 1][1] == bri and bri != held:
                before, held = held, bri
            continue
        if runs and i > 0 and samples[i - 1][1] == bri:
            runs[-1].append((t, bri))
        else:
            runs.append([(t, bri)])
            sides.append((before, held))
    on, off = [], []
    for run, (prev, current) in zip(runs, sides):
        row = {"t": run[0][0], "value": run[0][1], "polls": len(run), "hold_s": run[-1][0] - run[0][0]}
        lines = []
        if current in NEXT:
            lines.append([current, NEXT[current]])  # out of the held step
        if prev in NEXT and current in NEXT:
            lines.append([prev, current])  # into the held step
        line = next((pair for pair in lines if on_fade_line(pair[0], pair[1], run[0][1])), None)
        if line is not None:
            on.append({**row, "between": line})
        elif current in NEXT:
            off.append({**row, "after": current})
    return on, off


# The one seq-jitter calibration per session: 330 s at a 3 s dwell yields >= 100 step intervals.
CALIBRATION_S = 330
JITTER: dict[str, Any] = {}


def observation_window(maximum: float) -> int:
    """eighteen worst-calibrated dwells plus one nominal period; count stays eighteen."""
    return math.ceil(18 * (3.0 + maximum) + 3.0)


ORDER = {(60, 180), (180, 110), (110, 60)}


def glitches(samples: list[tuple[float, int]]) -> list[dict[str, Any]]:
    """the decision debounce, the evidence half: a value read on ONE poll between two equal neighbours is a read glitch,
    never an edge (`changes` already needs two consecutive polls). Recorded with its timestamp."""
    return [{"t": t, "value": v, "between": a} for (_, a), (t, v), (_, b) in zip(samples, samples[1:], samples[2:])
            if a == b != v]


def b2_gate(samples: list[tuple[float, int]]) -> tuple[list[str], dict[str, Any]]:
    """the decision seq-jitter: STRICT >= 18 intervals in the the decision window and every consecutive pair in compiled order, on
    debounced edges. Interval jitter is RECORDED, not gating (the decision superseded for gating)."""
    edges = changes(samples)
    intervals = [b[0] - a[0] for a, b in zip(edges, edges[1:])]
    failures = []
    if len(intervals) < 18:
        failures.append(f"count {len(intervals)} < 18")
    bad = [(a, b) for a, b in zip(edges, edges[1:]) if (a[1], b[1]) not in ORDER]
    if bad:
        failures.append(f"order {bad}")
    moving, off_line = in_transition(samples)
    if off_line:
        failures.append(f"order off fade line {off_line}")
    record = {"edges": edges, "glitches": glitches(samples), "in_transition": moving, "off_line": off_line,
              "intervals": intervals, "n": len(intervals),
              "max_deviation": max((abs(dt - 3) for dt in intervals), default=None)}
    return failures, record


class ForeignRules:
    """bridge lasttriggered is observable even when foreign actions bypass the proxy."""

    def __init__(self, reader: Any) -> None:
        self.reader = reader
        self.previous: dict[str, str] = {}
        self.foreign: list[dict[str, Any]] = []
        self.errors: list[str] = []
        self.done = threading.Event()
        self.thread: threading.Thread | None = None
        self.sample()

    def sample(self) -> None:
        for rid, rule in self.reader.get_class("rules").items():
            if "ha:" in rule.get("name", ""):
                continue
            addresses = [str(a.get("address", "")).strip("/").split("/")[:2]
                         for a in rule.get("actions") or []]
            if not any(parts in (["groups", "90"], ["groups", "82"], ["groups", "0"],
                                 ["lights", "23"], ["lights", "8"]) for parts in addresses):
                continue
            stamp = str(rule.get("lasttriggered", "none"))
            old = self.previous.get(rid, stamp)
            if stamp != "none" and (old == "none" or stamp > old):
                self.foreign.append({"rule": rid, "before": old, "lasttriggered": stamp, "observed": time.time()})
            self.previous[rid] = stamp

    def start(self) -> None:
        def poll() -> None:
            while not self.done.wait(0.5):
                try:
                    self.sample()
                except Exception as exc:
                    self.errors.append(type(exc).__name__)
        self.thread = threading.Thread(target=poll, daemon=True)
        self.thread.start()

    def stop(self) -> None:
        self.done.set()
        if self.thread is not None:
            self.thread.join(30)
            assert not self.thread.is_alive(), "foreign-rule observer did not stop"
        self.sample()
        assert not self.errors, self.errors


@pytest.mark.parametrize("rep", range(3))
def test_bridge_b1_to_b5(probe: Probe, rep: int) -> None:
    # A discarded trial neither passes nor fails, and cannot satisfy one of the three required reps.
    for attempt in range(6):
        watch = ForeignRules(probe.reader)
        watch.start()
        failure = None
        try:
            _bridge_trial(probe, rep, attempt)
        except AssertionError as exc:
            failure = exc
        finally:
            try:
                watch.stop()
            finally:
                recover_probe(probe)  # leftovers is mandatory even for a discarded/failed trial
        probe.save(f"B-discard-{rep}-{attempt}", {"source_other": watch.foreign,
                   "verdict": "discarded" if watch.foreign else "fail" if failure else "pass"})
        if watch.foreign:
            JITTER.clear()  # an interfered calibration is not a reference for a later trial
            continue
        if failure is not None:
            raise failure
        PASSED.add(rep)
        return
    pytest.fail(f"rep {rep}: six source_other trials discarded; three non-discarded reps not obtained")


def _bridge_trial(probe: Probe, rep: int, attempt: int) -> None:
    p = probe
    from tests.e2e.rig import group_scope_error
    assert group_scope_error("90", p.reader.get_class("groups/90").get("lights"), "23") is None
    p.ledger.touch("23", p.light)
    oracle = light_signature(p.light("23"))
    directory = p.evidence.parent / f"sequence-{rep}-{attempt}"
    prod = SequenceProduct(p, directory)
    rid = None
    summary: dict[str, Any] = {"rep": rep, "pid": prod.pid, "run": os.environ.get("HUE_BRIDGE_UI_COORDINATOR_RUN")}
    try:
        caps = p.reader.capabilities()
        before_full = p.reader.full()
        structural = {c: set(before_full.get(c) or {}) for c in ("rules", "sensors", "resourcelinks")}
        before_rules = {rid: {k: v for k, v in row.items() if k not in ("lasttriggered", "timestriggered")}
                        for rid, row in before_full["rules"].items()}
        installed = command(prod, "install", spec=SPEC, name="Gate sequence")
        rid, helper = installed["receipt"], installed["helper"]
        after = p.reader.capabilities()
        delta = {c: caps[c]["available"] - after[c]["available"] for c in structural}
        assert delta == {"rules": 4, "sensors": 2, "resourcelinks": 1}, delta  # + the armed flag
        summary["seq-install"] = {"delta": delta, "helper": helper}
        op = command(prod, "start", receipt=rid)["op"]
        # seq-jitter J: ONE non-gating calibration on this bridge before the first gate. p99 needs >= 100
        # intervals; the old 24 s window gave 7, i.e. J = max-of-7, which 19 gate intervals routinely exceeded
        # (a live run, all 3 reps).
        if "J" not in JITTER:
            calibration = changes(observe(p, CALIBRATION_S))
            intervals = [b[0] - a[0] for a, b in zip(calibration, calibration[1:])]
            assert len(intervals) >= 100, len(intervals)
            JITTER["J"] = sorted(abs(x - 3) for x in intervals)[math.ceil(0.99 * len(intervals)) - 1]
            JITTER.update(intervals=intervals, n=len(intervals), maximum=max(abs(x - 3) for x in intervals),
                          run=os.environ.get("HUE_BRIDGE_UI_COORDINATOR_RUN"), before_gate=time.time())
            JITTER["window_s"] = observation_window(JITTER["maximum"])
            p.save("seq-jitter-calibration", dict(JITTER))
        jitter = JITTER["J"]
        summary["jitter_calibration"] = {"J": jitter, "n": JITTER["n"], "maximum": JITTER["maximum"],
                                         "run": JITTER["run"]}
        assert prod.sigterm()[1] == 0
        down_start = len(p.px.lines)
        summary["observation_window_s"] = JITTER["window_s"]
        triggers: list[dict[str, Any]] = []
        samples = observe(p, JITTER["window_s"], sequence_rules(p, helper), triggers)
        failures, b2 = b2_gate(samples)
        edges = b2["edges"]
        # recorded before the gate so a failing rep keeps its raw samples, glitches and jitter numbers
        summary["seq-jitter"] = {"samples": samples, **b2, "J": jitter, "calibration_max": JITTER["maximum"],
                         "calibration_n": JITTER["n"], "rule_triggers": triggers, "rule_fires": rule_fires(triggers)}
        p.save(f"seq-jitter-raw-{rep}-{attempt}", summary["seq-jitter"])
        assert not failures, (failures, edges)
        down_lines = p.px.lines[down_start:]
        assert not any(x.source == "Hue Bridge UI" for x in down_lines), down_lines
        restart_start = len(p.px.lines)
        prod = SequenceProduct(p, directory)
        assert command(prod, "op", op=op["op_id"])["op"]["state"] == "running"
        assert not any(x.source == "Hue Bridge UI" for x in p.px.lines[restart_start:])
        summary["seq-jitter"].update(pid_after=prod.pid, writes_while_down=0, writes_on_restart=0)
        # external switch stop, genuine outage, product-attributed restore.
        assert prod.sigterm()[1] == 0
        canary_put(p, "sensors", helper, "/state", {"flag": False})  # the receipt's armed flag
        stopped = observe(p, 4)
        assert max(x[1] for x in stopped) == min(x[1] for x in stopped), stopped
        prod = SequenceProduct(p, directory)
        restored = command(prod, "op", op=op["op_id"])["op"]
        assert restored["restore"]["23"] == "ok" and signature_matches(oracle, p.light("23")), restored
        # Stale variant: a real canary write after stopping; the product must not overwrite it.
        op = command(prod, "start", receipt=rid)["op"]
        time.sleep(1.5)
        assert prod.sigterm()[1] == 0
        canary_put(p, "sensors", helper, "/state", {"flag": False})  # the receipt's armed flag
        canary_put(p, "lights", "23", "/state", {"on": True, "bri": 77})
        prod = SequenceProduct(p, directory)
        stale = command(prod, "op", op=op["op_id"])["op"]
        assert stale["restore"]["23"] == "skipped_stale" and p.light("23")["bri"] == 77, stale
        summary["seq-switch-stop"] = {"restore": restored["restore"], "stale": stale["restore"]}
        # Harness pays its own pre-read before the next independent gate.
        assert p.restore("23")
        op = command(prod, "start", receipt=rid)["op"]
        time.sleep(1.5)
        stop = command(prod, "stop", op=op["op_id"])["op"]
        assert stop["restore"]["23"] == "ok" and signature_matches(oracle, p.light("23"))
        no_transitions = observe(p, 10)
        assert all(signature_matches(oracle, {**p.light("23"), "bri": b}) for _, b in no_transitions)
        summary["seq-stop"] = {"restore": stop["restore"], "quiet_samples": no_transitions}
        command(prod, "start", receipt=rid)
        time.sleep(1.5)
        command(prod, "uninstall", receipt=rid)
        rid = None
        assert signature_matches(oracle, p.light("23"))
        assert {c: set(p.reader.get_class(c)) for c in structural} == structural
        assert {c: p.reader.capabilities()[c]["available"] for c in structural} == {c: caps[c]["available"] for c in structural}
        assert command(prod, "status")["open"] == []
        after_full = p.reader.full()
        assert {rid: {k: v for k, v in row.items() if k not in ("lasttriggered", "timestriggered")}
                for rid, row in after_full["rules"].items()} == before_rules
        # Byte-equal through the rig's versioned normaliser (v3): live state, and the status of foreign
        # rule-driven interval schedules (iConnectHue timers flip while we run; seen on a live run), never
        # stored automation payloads.
        from tests.harness.p4c_recovery import normalise
        n_after, n_before = normalise(after_full), normalise(before_full)
        for cls in ("sensors", "resourcelinks", "scenes", "schedules"):
            assert n_after[cls] == n_before[cls], cls
        summary["seq-uninstall"] = {"capacity_back": True, "structure_back": True, "open": 0,
                         "normalized_bridge_equal": True}
        p.save(f"seq-{rep}-{attempt}", summary)
    finally:
        try:
            if prod.proc.poll() is not None:
                prod = SequenceProduct(p, directory)
            if rid is not None:
                command(prod, "uninstall", receipt=rid)
        finally:
            prod.close()


def studio_report(result: Path, run: str | None, timeout_s: float = 180) -> dict[str, Any]:
    """The container leg's receipt for THIS coordinator run only. A receipt left by an earlier run is never
    evidence (a live run once accepted an earlier run's file while its own container failed rc=1)."""
    until = time.monotonic() + timeout_s
    report: dict[str, Any] = {}
    while time.monotonic() < until:
        if result.exists():
            try:
                report = json.loads(result.read_text())
            except ValueError:
                report = {}
            if report.get("run") == run:
                break
        time.sleep(0.2)
    assert run and report.get("run") == run, f"client-host container leg did not report for run {run} in {timeout_s} s"
    assert report.get("frames", 0) >= 700 and 30 <= report.get("elapsed_s", 0) < 35, report
    return report


def test_q4b_studio_container(probe: Probe) -> None:
    """Coordinator owns REST and recovery; the client host's container owns only the 30 s DTLS leg."""
    p = probe
    assert all(c.get("status") != "active" for c in p.configs()), "foreign streaming holder"
    run = os.environ.get("HUE_BRIDGE_UI_COORDINATOR_RUN")
    result = p.evidence / "studio-result.json"
    result.unlink(missing_ok=True)
    cid, tag, channels = p.create("8", name="container probe")
    started = time.time()
    p.action(cid, tag, "start")
    ready = p.evidence / "studio-ready.json"
    diag: dict[str, Any] = {"run": run, "config": cid, "rest_start_at": started}
    try:
        holder = p.status(cid)
        diag["holder_at_start"] = {k: holder.get(k) for k in ("status", "active_streamer")}
        assert (holder.get("active_streamer") or {}).get("rid") == p.web_id
        ready.write_text(json.dumps({"run": run, "ip": p.ip, "config": cid, "channels": channels}))
        diag["manifest_at"] = time.time()
        try:
            report = studio_report(result, run)
        except AssertionError:
            # a container leg that never reports keeps the slot state it met (read-only, before stop)
            later = p.status(cid)
            diag["holder_at_timeout"] = {k: later.get(k) for k in ("status", "active_streamer")}
            diag["timeout_at"] = time.time()
            raise
    finally:
        p.save("studio-probe-diag", diag)
        p.action(cid, tag, "stop")
        ready.unlink(missing_ok=True)
        recover_probe(p)
    assert RESULTS.get("e9") is True
    p.save("studio-probe", {**report, "run": run, "restore": p.ledger.paid.get("8"), "e9": True})


def test_zz_e9_and_record(probe: Probe) -> None:
    assert PASSED == {0, 1, 2}, "all three non-discarded sequence runs required"
    recover_probe(probe)
    assert RESULTS.get("e9") is True
    assert not probe.px.unexplained(), probe.px.unexplained()
    ids = ["seq-install", "seq-jitter", "seq-switch-stop", "seq-stop", "seq-uninstall"]
    probe.save("sequence-summary", {"ids": ids, "repetitions": 3, "e9": True,
                              "run": os.environ.get("HUE_BRIDGE_UI_COORDINATOR_RUN")})
    path = os.environ.get("HUE_BRIDGE_UI_RIG_COMPLETION_RECORD")
    if path:
        Path(path).write_text(json.dumps({"run": os.environ.get("HUE_BRIDGE_UI_COORDINATOR_RUN"),
                                        "selection": "effects-bridge", "ids": ids, "e9": True}))
        os.chmod(path, 0o600)
