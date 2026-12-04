"""Stream live gates on Middle (`selection effects-stream`; rig coordinator only).

    scripts/rig_coordinator.py start <uuid> --web-key K --canary-key C --web-clientkey WC -- \\
        tests/e2e/test_effects_stream.py -q -s --proxy --mode=acceptance --bridge=EC5EEDFFFEAF55DC

The PRODUCT is `tests/e2e/fx_product.py` in its own process (Runtime + BridgeWriter + StreamEngine + DirectControl,
mutating session through this run's recording proxy). The harness only reads, and restores from its OWN pre-read
 through the probe ledger it shares with `probes_effects.py` (one leftovers at exit). Lights 8 (xy), 23 (ct), 24 (off).
Each gate runs 3 times. Evidence per gate in `<rig state>/v02a-p1/<gate>.json`.

Motion proof rest-follows-frames = B, so observer is observer option A: ours active with OUR application id for 60 s and
the product's frame count over the same window (openly a proxy). The same observer serves dtls-drop "motion resumes".
members's per-light correlation half needs bridge-side brightness, which rest-follows-frames = B shows the bridge does not report; it is
recorded `unobservable (rest-follows-frames = B)`, and members rests on the bridge's own channel membership + non-member sampling.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from tests.e2e.probes_effects import RESULTS, B, Probe, probe, recover_probe  # noqa: F401  shared fixture
from hue_bridge_ui.writer.writer import drift_signature, light_signature, signature_matches

LIGHTS = ["8", "23", "24"]
NON_MEMBERS = ["10", "16", "17"]
PALETTE = {"kind": "palette_cycle", "palette": [[0.6, 0.35], [0.17, 0.7], [0.15, 0.06]], "period_s": 4.0,
           "band": [40, 254], "order": "sequence", "spread": "offset"}
CANDLE = {"kind": "candle", "colour": [0.52, 0.41], "band": [40, 254], "flicker_s": 0.1}
GATES = ("start", "members", "observer", "stop-restore", "dtls-drop", "slot-respect", "interlocks", "sigterm", "kill9", "rollback-drill")
REPS = 3
EXTRA = 2  # discarded runs are replaced, up to 2 extra per gate
STRIDE = REPS + EXTRA  # evidence index per parameter group: a replacement rep never reuses the next group's file
BOUNDARIES = {"after_intent": "recovered", "start_sent": "interrupted", "after_start_ack": "interrupted",
              "running": "interrupted", "after_stop_put": "interrupted", "restore_1": "interrupted"}
RUN: dict[str, Any] = {"passed": {}, "runs": {}}
# every scenario the completion record certifies (`_key` form): a run that deselects one is never complete
EXPECTED_CASES = frozenset({*(f"test_a1_to_a4[{e}]" for e in ("palette", "candle")),
                            *(f"test_a5_dtls_drop[{c}]" for c in "abc"), "test_a6_slot_respect", "test_a7_interlocks",
                            *(f"test_a8_sigterm[{ph}]" for ph in ("running", "reconnecting")),
                            *(f"test_a9_kill9[{b}]" for b in BOUNDARIES), "test_rd1_rollback_drill"})


# ---------------------------------------------------------------------------------- the product process
LIVE_PRODUCTS: list["Product"] = []  # every started product; the per-test teardown reaps what is still alive


class Product:
    def __init__(self, p: Probe, state: Path, kill_at: str | None = None) -> None:
        self.p = p
        env = {k: v for k, v in os.environ.items() if not k.startswith(("HUE_BRIDGE_UI_COORDINATOR", "PYTEST"))}
        port = p.w._session._base.rsplit(":", 1)[1]  # noqa: SLF001  this run's recording proxy
        env.update({"HUE_BRIDGE_UI_BRIDGES": f"{B}@{p.ip}", "HUE_BRIDGE_UI_FX_WRITE_VIA":
                    f"127.0.0.1:{port}:{p.px.log_path.parent / 'proxy-pki' / 'test-root.pem'}",
                    "HUE_BRIDGE_UI_SSE": "0", "HUE_BRIDGE_UI_DB": str(state / "cache.db")})
        env.pop("HUE_BRIDGE_UI_TEST_KILL_AT", None)
        if kill_at:
            env["HUE_BRIDGE_UI_TEST_KILL_AT"] = kill_at
        state.mkdir(parents=True, exist_ok=True)
        self.err_path = state / "product-stderr.log"  # a product that dies at start says why (rc alone did not)
        with self.err_path.open("a") as err:
            err.write(f"--- product start {time.strftime('%H:%M:%S')} kill_at={kill_at}\n")
            err.flush()
            self.proc = subprocess.Popen([sys.executable, "-m", "tests.e2e.fx_product", str(state)], env=env, text=True,
                                         stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=err)
        self.started = time.monotonic()
        hello = self._line(90)
        if not hello.get("ready"):
            self._reap()  # never leave a half-started product on the shared state dir
            tail = self.err_path.read_text(errors="replace")[-2500:]
            raise RuntimeError(f"product did not start: {hello}\n{tail}")
        self.pid = int(hello["pid"])
        LIVE_PRODUCTS.append(self)  # reaped by the per-test teardown whatever the test body raised

    def _line(self, timeout: float) -> dict[str, Any]:
        box: list[str] = []
        t = threading.Thread(target=lambda: box.append(self.proc.stdout.readline() if self.proc.stdout else ""))
        t.daemon = True
        t.start()
        t.join(timeout)
        if not box or not box[0]:
            timed_out = t.is_alive()
            if not timed_out:  # stdout closes a moment before the kernel reports the exit: wait, bounded
                try:
                    self.proc.wait(2)
                except subprocess.TimeoutExpired:
                    pass  # a child that is really still running is recorded as None, honestly
            rc_before = self.proc.poll()
            if timed_out:  # an abandoned reader would take the NEXT answer: end this product
                self._reap()
            result = {"eof": True, "cause": "timeout" if timed_out else "eof", "pid": self.proc.pid,
                      "rc_before_cleanup": rc_before, "rc": self.proc.poll(), "timeout_s": timeout}
            with self.err_path.open("a") as err:
                err.write(json.dumps({"product_read_failure": result}) + "\n")
            return result
        return dict(json.loads(box[0]))

    def _reap(self) -> None:
        if self.proc.poll() is None:
            self.sigterm()

    def do(self, cmd: str, timeout: float = 60, **kw: Any) -> dict[str, Any]:
        assert self.proc.stdin is not None
        try:
            self.proc.stdin.write(json.dumps({"cmd": cmd, **kw}) + "\n")
            self.proc.stdin.flush()
        except BrokenPipeError:  # same race as _line: the pipe breaks before the exit is reported
            try:
                self.proc.wait(2)
            except subprocess.TimeoutExpired:
                pass
            return {"eof": True, "rc": self.proc.poll()}
        return self._line(timeout)

    def sigterm(self) -> tuple[float, int | None]:
        t0 = time.monotonic()
        self.proc.send_signal(signal.SIGTERM)
        try:
            rc = self.proc.wait(25)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            rc = None
        return time.monotonic() - t0, rc

    def close(self) -> None:
        if self.proc.poll() is None:
            self.sigterm()


def _cfg_status(p: Probe, cid: str | None = None) -> list[dict[str, Any]]:
    return [c for c in p.configs() if cid is None or c["id"] == cid]


def _ours_active(p: Probe) -> dict[str, Any] | None:
    return next((c for c in p.configs() if c.get("status") == "active"
                 and (c.get("active_streamer") or {}).get("rid") == p.web_id), None)


def _wait(pred: Callable[[], Any], s: float, step: float = 0.25) -> tuple[Any, float]:
    t0 = time.monotonic()
    while True:
        v = pred()
        if v:
            return v, time.monotonic() - t0
        if time.monotonic() - t0 > s:
            return v, time.monotonic() - t0
        time.sleep(step)


def _restored(p: Probe, pre: dict[str, dict[str, Any]]) -> dict[str, bool]:
    return {lid: signature_matches(pre[lid], p.light(lid)) for lid in LIGHTS}


class Watch:
    """a read-only 1 Hz sampler of 8/23/24 for the whole test. A light whose signature changes with no
    Hue Bridge UI proxy line touching it (its own address, or a group action) within 3 s is a `source=other` change
    (Mid Closet motion rules act on group 91). Such a run is DISCARDED: neither pass nor fail."""

    # dtls-drop (b)(c): when the bridge drops OUR stream (blackhole > T_bridge) it commits the last streamed frame into each
    # member's REST state, with no Hue Bridge UI proxy line (measured live: 23 -> palette green, 24 -> palette blue,
    # 8 -> a candle frame; 8 of 10 dtls-drop b/c runs discarded). Inside a declared drop window (+12 s), a change to xy + on
    # is that commit: recorded as `stream_drop_commits`, never silently dropped; anything else stays foreign.
    DROP_GRACE_S = 12.0

    def __init__(self, p: Probe, baseline: dict[str, dict[str, Any]] | None = None) -> None:
        self.p, self.foreign = p, []  # type: ignore[var-annotated]
        self.stream_commits: list[dict[str, Any]] = []
        self.drop_windows: list[list[float]] = []  # [start, end] wall clock; end = inf while open
        self._stop = threading.Event()
        # only a Hue Bridge UI line from THIS test's span explains a change. The fixture's own pre-image PUTs land
        # just before the watch starts; counting them explained a house change on 24 in a live sigterm running rep.
        self.t_start = time.time()
        # drift_signature: in xy mode the bridge re-derives ct on its own after an xy write (measured: 276 -> 153 on
        # light 8 one sample after the harness's own pre-image write), which is not a foreign change.
        # `baseline` = the harness oracle: a change between the oracle read and the first sample is still seen.
        self._prev = {lid: (time.time(), drift_signature(baseline[lid] if baseline else p.light(lid))) for lid in LIGHTS}
        self._t = threading.Thread(target=self._run, daemon=True)
        self._t.start()

    def _ours_near(self, lid: str, t0: float, t1: float) -> bool:
        return any(max(t0 - 10, self.t_start) <= ln.ts <= t1 + 1 and (f"/lights/{lid}/" in ln.addr or "/groups/" in ln.addr)
                   for ln in list(self.p.px.lines))

    def _run(self) -> None:
        while not self._stop.wait(1.0):
            for lid in LIGHTS:
                try:
                    now, sig = time.time(), drift_signature(self.p.light(lid))
                except Exception:  # noqa: BLE001  a missed sample is not a change
                    continue
                t_prev, prev = self._prev[lid]
                if sig != prev and not self._ours_near(lid, t_prev, now):
                    row = {"light": lid, "t": round(now, 1), "before": prev, "after": sig}
                    (self.stream_commits if self._stream_drop(now, sig) else self.foreign).append(row)
                self._prev[lid] = (now, sig)

    def _stream_drop(self, t: float, after: dict[str, Any]) -> bool:
        return after.get("colormode") == "xy" and after.get("on") is True and \
            any(a <= t <= b + self.DROP_GRACE_S for a, b in self.drop_windows)

    def drop_open(self) -> None:
        self.drop_windows.append([time.time(), float("inf")])

    def drop_close(self) -> None:
        self.drop_windows[-1][1] = time.time()

    def stop(self) -> None:
        self._stop.set()
        self._t.join(3)


# members non-members (measured 2026-11-04): every
# light on Middle is moved by some bridge rule (iConnectHue motion/dim/finalize rules on 10/16/17 and
# group-0 scene restores), so no rule-free non-member exists. A non-member change counts against members only when no rule
# that can move that light fired since the previous rules read (the bridge's own `timestriggered`), and it is judged on
# the light's commanded state (drift_signature: the bridge re-derives ct in xy mode; `reachable` is not state).
def rule_movers(rules: dict[str, Any], groups: dict[str, Any], scenes: dict[str, Any]) -> dict[str, set[str]]:
    """rule id -> the lights its actions can move. A scene recall moves the scene's own lights."""
    out: dict[str, set[str]] = {}
    for rid, rule in rules.items():
        moved: set[str] = set()
        for a in rule.get("actions") or []:
            parts = str(a.get("address", "")).strip("/").split("/")
            body = a.get("body")
            if len(parts) >= 2 and parts[0] == "lights":
                moved.add(parts[1])
            elif len(parts) >= 2 and parts[0] == "groups":
                if isinstance(body, dict) and str(body.get("scene")) in scenes:
                    moved |= {str(x) for x in scenes[str(body["scene"])].get("lights") or []}
                elif parts[1] == "0":
                    moved.add("*")
                else:
                    moved |= {str(x) for x in (groups.get(parts[1]) or {}).get("lights") or []}
        out[str(rid)] = moved
    return out


def nonmember_change(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any] | None:
    """A change of the light's commanded state, with every raw field that differed (incl. `reachable`), else None."""
    if drift_signature(before) == drift_signature(after):
        return None
    fields = sorted(k for k in set(before) | set(after) if before.get(k) != after.get(k))
    return {"fields": fields, "before": {k: before.get(k) for k in fields}, "after": {k: after.get(k) for k in fields}}


def attributed_rules(lid: str, movers: dict[str, set[str]], before: dict[str, int], after: dict[str, int]) -> list[str]:
    """Rules that can move `lid` and fired between two reads of the bridge's trigger counters."""
    return sorted((r for r, n in after.items() if n > before.get(r, n) and (lid in movers.get(r, set())
                                                                            or "*" in movers.get(r, set()))), key=int)


class NonMembers:
    """members's non-member sampler: one read of rules/groups/scenes, then per sample a change log with attribution."""

    def __init__(self, p: Probe, lights: list[str]) -> None:
        self.p, self.lights = p, lights
        self.movers = rule_movers(p.reader.get_class("rules"), p.reader.get_class("groups"),
                                  p.reader.get_class("scenes"))
        self.history = [(time.monotonic(), self._counters())]  # (when, rule trigger counters)
        self.prev = {lid: p.light(lid) for lid in lights}
        self.changes: list[dict[str, Any]] = []

    LOOKBACK_S = 5.0  # a rule that fired just before an earlier counters read still explains a later-seen change

    def _counters(self) -> dict[str, int]:
        return {str(r): int(v.get("timestriggered") or 0) for r, v in self.p.reader.get_class("rules").items()}

    def sample(self) -> None:
        seen = []
        for lid in self.lights:
            cur = self.p.light(lid)
            ch = nonmember_change(self.prev[lid], cur)
            self.prev[lid] = cur
            if ch is not None:
                seen.append((lid, ch))
        if not seen:
            return
        now, counters = time.monotonic(), self._counters()  # ONE read for every light that changed in this sample
        before = next((c for t, c in reversed(self.history) if t <= now - self.LOOKBACK_S), self.history[0][1])
        self.history.append((now, counters))
        for lid, ch in seen:
            fired = attributed_rules(lid, self.movers, before, counters)
            self.changes.append({"t": round(time.time(), 1), "light": lid, **ch, "attributed_rules": fired,
                                 "source": "bridge_rule" if fired else "unexplained"})

    @property
    def unexplained(self) -> int:
        return sum(1 for c in self.changes if c["source"] == "unexplained")


CUR: dict[str, Any] = {"watch": None}


def _key(node: pytest.Item) -> str:
    """The test case without its rep: `test_a5_dtls_drop[b]`."""
    params = dict(getattr(node, "callspec", None).params) if getattr(node, "callspec", None) else {}
    params.pop("rep", None)
    return node.originalname + "".join(f"[{v}]" for _, v in sorted(params.items()))  # type: ignore[attr-defined]


def _save(p: Probe, gate: str, rep: int, doc: dict[str, Any]) -> None:
    if CUR.get("saved_verdict") is None:
        CUR["saved_verdict"] = "pending"
    d = p.evidence.parent / "v02a-p1"
    d.mkdir(parents=True, exist_ok=True)
    w = CUR["watch"]
    foreign = list(w.foreign) if w is not None else []
    verdict = "discarded" if foreign else "pass" if doc.get("pass") else "fail"
    if w is not None and w.stream_commits:
        doc = {**doc, "stream_drop_commits": list(w.stream_commits)}
    doc = {"gate": gate, "rep": rep, "bridge": B, "run": os.environ.get("HUE_BRIDGE_UI_COORDINATOR_RUN"),
           "at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), **doc, "verdict": verdict, "source_other": foreign}
    text = json.dumps(doc, indent=1, sort_keys=True, default=str)
    assert not any(s and s.lower() in text.lower() for s in p.secrets) and "/api/" not in text
    (d / f"{gate}-{rep}.json").write_text(text + "\n")
    RUN["runs"].setdefault(gate, []).append(verdict)
    if verdict == "fail" or CUR["saved_verdict"] == "pending":
        CUR["saved_verdict"] = verdict


def _judge(ok: bool, doc: Any = None) -> None:
    """A discarded run neither passes nor fails; anything else must be ok."""
    w = CUR["watch"]
    if w is not None and w.foreign:
        return
    assert ok, doc


def _wire_count(p: Probe, seconds: float) -> Callable[[], int]:
    """Datagrams to <bridge>:2100 leaving THIS host, counted by tcpdump (read-only), for `seconds`."""
    proc = subprocess.Popen(["sudo", "-n", "timeout", str(seconds), "tcpdump", "-n", "-l", "-q", "-i", "any",
                             f"udp and dst host {p.ip} and dst port 2100"], stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True)

    def done() -> int:
        """-1 when the capture did not run for the window (sudo refused, tcpdump failed): never a 0 count.
        `timeout` ending tcpdump is rc 124; tcpdump says `listening on` once it captures."""
        out, err = proc.communicate(timeout=seconds + 10)
        if proc.returncode != 124 or "listening on" not in err:
            return -1
        return sum(1 for ln in out.splitlines() if "UDP" in ln or "udp" in ln)
    return done


@pytest.fixture(scope="module")
def fx_mod(probe: Probe) -> Iterator[tuple[Probe, Path]]:
    for lid in LIGHTS:  # non-members are only read, never owed
        probe.ledger.touch(lid, probe.light)  # durable BEFORE the product's first write (pre-read oracle)
    if any(c.get("status") == "active" for c in probe.configs()):
        pytest.fail("entertainment slot busy at start: recorded, no writes", pytrace=False)
    state = probe.evidence.parent / "fx-product"
    _prime_proxy(probe, state)
    first = Product(probe, state)  # its startup reconcile + a gc of anything a previous run left
    try:
        RUN["gc_before"] = first.do("gc", timeout=120)
    finally:
        first.close()
    try:
        RUN["pre_run_cleanup"] = resolve_leftovers(probe, state)
        assert RUN["pre_run_cleanup"]["ok"], RUN["pre_run_cleanup"]
        yield probe, state
    finally:
        prod = Product(probe, state)
        try:
            RUN["gc"] = prod.do("gc", timeout=120)
        finally:
            prod.close()


@pytest.fixture
def fx(fx_mod: tuple[Probe, Path], request: pytest.FixtureRequest) -> Iterator[tuple[Probe, Path, dict[str, dict[str, Any]]]]:
    """Per test: distinct pre-images set again (8 an xy colour, 23 ct, 24 off; harness writer, owed), the oracle
    read fresh (the harness's own pre-run readback), and the source=other watch for the test's span."""
    probe, state = fx_mod
    key = _key(request.node)
    cases = RUN.setdefault("cases", {}).setdefault(key, [])
    if cases.count("pass") >= REPS or ("rep" in request.node.callspec.params and
                                       request.node.callspec.params["rep"] > REPS and not cases.count("discarded")):
        yield None  # type: ignore[misc]  # already 3 non-discarded runs: an extra rep only replaces a discard
        return
    probe.put_light("8", {"on": True, "bri": 150, "xy": [0.3, 0.35], "transitiontime": 0})
    probe.put_light("23", {"on": True, "bri": 120, "ct": 330, "transitiontime": 0})
    probe.put_light("24", {"on": False, "transitiontime": 0})
    time.sleep(1.5)
    oracle = {lid: light_signature(probe.light(lid)) for lid in LIGHTS}
    CUR["watch"], CUR["saved_verdict"] = Watch(probe, oracle), None
    try:
        yield probe, state, oracle
    finally:
        CUR["watch"].stop()
        CUR["watch"] = None
        cases.append(CUR["saved_verdict"] or "fail")
        reap_products(LIVE_PRODUCTS)
        RUN.setdefault("between_reps", []).append({"test": request.node.name, **resolve_leftovers(probe, state)})


def reap_products(products: list[Product]) -> list[int]:
    """a product left alive by a test that raised (a refused `_start`, a `wait` timeout) holds the journal lock;
    every later Product() then dies on JournalLocked. Every started product is ended here; the pids reaped are kept."""
    reaped = []
    while products:
        prod = products.pop()
        if prod.proc.poll() is None:
            prod.close()
            reaped.append(prod.pid)
    return reaped


def resolve_leftovers(p: Probe, state: Path) -> dict[str, Any]:
    """An open restore obligation a test left (sigterm reconnecting, a dtls-drop that raised) is resolved before the
    next rep, as the dtls-drop cleanup gate does: Restore through the product, then the light's pre-image must read
    back. One rep's fail-closed debt never turns the next rep's start into `restore_pending`."""
    prod = Product(p, state)
    try:
        owed = prod.do("obligations")["obligations"]
        out = {o["id"]: prod.do("restore_obligation", id=o["id"], timeout=30) for o in owed}
        left = prod.do("obligations")["obligations"]
    finally:
        prod.close()
        LIVE_PRODUCTS.clear()
    ok = not left and all(r.get("result") == "ok" for r in out.values())
    return {"resolved": {k: {"light": v.get("light"), "result": v.get("result"), "readback": v.get("readback")}
                         for k, v in out.items()}, "left": [o["light"] for o in left], "ok": ok}


def _start(prod: Product, spec: dict[str, Any], seed: int = 7) -> str:
    out = prod.do("start", spec=spec, lights=LIGHTS, seed=seed, timeout=90)
    assert "op" in out, out
    return str(out["op"])


# ---------------------------------------------------------------------------------- start to stop-restore
A1_WARM_S, A1_COLD_S = 3.0, 5.0  # both hard


def a1_verdict(timings: dict[str, Any], active_s: float, *, active_streamer_is_web: bool) -> dict[str, Any]:
    """start warm (an ours configuration for the light set existed) <= 3.0 s; start-cold (this start created it, per the
    product's own `config_created`) <= 5.0 s. Unknown is judged warm: never the looser limit by default."""
    cold = timings.get("config_created") is True
    limit = A1_COLD_S if cold else A1_WARM_S
    return {"gate": "start-cold" if cold else "start-warm", "limit_s": limit,
            "pass": active_streamer_is_web and active_s <= limit}


A4_ENGINE_S, A4_CEILING_S = 2.0, 7.0  # engine-owned stages hard; overall a hard ceiling


def a4_verdict(stages: dict[str, Any] | None, stop_to_restored_s: float, *, restored: bool, close_reason: str | None,
               still_active: bool) -> dict[str, Any]:
    """product `inactive_observed` -> last `readback_match.<light>` <= 2.0 s (every light matched), overall
    stop_to_restored <= 7.0 s, 3/3 back on the oracle, closed `stopped`, slot released. Missing stages fail."""
    st = stages or {}
    matches = [float(v) for k, v in st.items() if k.startswith("readback_match.")]
    engine_s = (max(matches) - float(st["inactive_observed"])) if "inactive_observed" in st and matches else None
    ok = engine_s is not None and engine_s <= A4_ENGINE_S and stop_to_restored_s <= A4_CEILING_S and restored \
        and close_reason == "stopped" and not still_active
    return {"pass": ok, "engine_stages_s": None if engine_s is None else round(engine_s, 3),
            "engine_limit_s": A4_ENGINE_S, "ceiling_s": A4_CEILING_S}


@pytest.mark.parametrize("rep", range(1, REPS + EXTRA + 1))
@pytest.mark.parametrize("spec_name", ["palette", "candle"])
def test_a1_to_a4(fx: Any, rep: int, spec_name: str) -> None:
    if fx is None:
        return
    p, state, oracle = fx
    spec = PALETTE if spec_name == "palette" else CANDLE
    prod = Product(p, state)
    try:
        seen: list[float] = []
        stop_poll = threading.Event()
        t0, t0_wall = time.monotonic(), time.time()

        def poll() -> None:
            while not stop_poll.is_set() and not seen:
                if _ours_active(p):
                    seen.append(time.monotonic() - t0)
                time.sleep(0.1)
        th = threading.Thread(target=poll, daemon=True)
        th.start()
        op = _start(prod, spec)
        th.join(10)
        stop_poll.set()
        cfg = _ours_active(p)
        a1_s = seen[0] if seen else float("inf")
        # start cold path: the product's own stage timings, lined up with the harness's start send
        timings = next((r.get("timings") or {} for r in prod.do("status").get("running", []) if r["op_id"] == op), {})
        a1_stages = {"product_entry_after_s": round(float(timings.get("entry_wall") or 0.0) - t0_wall, 3),
                     "config_created": timings.get("config_created"), "stages_s": timings.get("stages")}
        a1_v = a1_verdict(timings, a1_s, active_streamer_is_web=bool(cfg))
        a1_ok = bool(a1_v["pass"])
        # the bridge's own membership + channel map == {8, 23, 24}
        members = sorted(str(ls.get("rid")) for ls in (cfg or {}).get("light_services") or [])
        rid_v1 = {str(x["id"]): str(x["id_v1"]).rsplit("/", 1)[1] for x in p.reader.get_v2("light")}
        ent = {str(e["id"]): str(e["id_v1"]).rsplit("/", 1)[1] for e in p.reader.get_v2("entertainment")
               if str(e.get("id_v1", "")).startswith("/lights/")}
        chan = {int(ch["channel_id"]): sorted({ent.get(str(m["service"]["rid"])) for m in ch.get("members") or []})
                for ch in (cfg or {}).get("channels") or []}
        member_lights = sorted(rid_v1.get(r, r) for r in members) if members else \
            sorted(x for v in chan.values() for x in v if x)
        nonm = NonMembers(p, NON_MEMBERS)
        # observer (observer option A): ours active with OUR id, sampled 1 Hz for 60 s, + the product's frame count
        f0 = prod.do("frames")["frames"]
        t_a3 = time.monotonic()
        active_samples: list[bool] = []
        while time.monotonic() - t_a3 < 60.0:  # a monotonic 60 s window, sampled ~1 Hz
            t_s = time.monotonic()
            active_samples.append(bool(_ours_active(p)))
            nonm.sample()
            time.sleep(max(0.0, min(1.0 - (time.monotonic() - t_s), 60.0 - (time.monotonic() - t_a3))))
        non_changes = nonm.unexplained
        f1 = prod.do("frames")["frames"]
        a3_fps = (f1 - f0) / (time.monotonic() - t_a3)  # over the time it actually took
        a3_ok = all(active_samples) and a3_fps >= 0.9 * 25
        a2_ok = member_lights == sorted(LIGHTS) and sorted(x for v in chan.values() for x in v) == sorted(LIGHTS) \
            and all(len(v) == 1 for v in chan.values()) and non_changes == 0
        # stop -> inactive + 3/3 restored against the harness oracle within 5 s
        t_stop, t_stop_wall = time.monotonic(), time.time()
        res = prod.do("stop", op=op, timeout=30)
        stop_returned_s = time.monotonic() - t_stop
        _, inactive_s = _wait(lambda: not _ours_active(p), 5.0, 0.1)
        restored, rs = _wait(lambda: all(signature_matches(oracle[x], p.light(x)) for x in LIGHTS), A4_CEILING_S, 0.25)
        a4_s = time.monotonic() - t_stop
        doc = prod.do("op", op=op)["op"]
        a4_v = a4_verdict((res.get("stages") or {}).get("stages"), a4_s, restored=bool(restored),
                          close_reason=doc["close_reason"], still_active=bool(_ours_active(p)))
        a4_ok = bool(a4_v["pass"])
    finally:
        prod.close()
    for gate, ok, extra in (
            ("start", a1_ok, {"active_after_s": round(a1_s, 3), "active_streamer_is_web": bool(cfg),
                           "a1_gate": a1_v["gate"], "limit_s": a1_v["limit_s"], **a1_stages}),
            ("members", a2_ok, {"members": member_lights, "channels": {str(k): v for k, v in chan.items()},
                           "non_member_changes": non_changes, "non_member_change_log": nonm.changes,
                           "correlation": "unobservable (rest-follows-frames = B)"}),
            ("observer", a3_ok, {"observer": "option A", "active_samples": len(active_samples),
                           "active_all": all(active_samples), "frames_per_s": round(a3_fps, 2)}),
            ("stop-restore", a4_ok, {"stop_to_restored_s": round(a4_s, 3), "inactive_s": round(inactive_s, 3), **a4_v,
                           "stop_returned_s": round(stop_returned_s, 3),
                           # the product's own stop-restore stages, lined up with the harness's stop send
                           "product_entry_after_s": round(float((res.get("stages") or {}).get("entry_wall") or 0.0)
                                                          - t_stop_wall, 3),
                           "stages_s": (res.get("stages") or {}).get("stages"),
                           "restore": res.get("restore"), "close_reason": doc["close_reason"],
                           "lights": {x: light_signature(p.light(x)) for x in LIGHTS}, "oracle": oracle})):
        _save(p, gate, rep + (0 if spec_name == "palette" else STRIDE), {"effect": spec_name, "pass": ok, **extra})
    _judge(a1_ok and a2_ok and a3_ok and a4_ok, (a1_ok, a2_ok, a3_ok, a4_ok))


# ---------------------------------------------------------------------------------- dtls-drop
T_BRIDGE_MIN, T_BRIDGE_MAX = 10.53, 11.90  # bridge-latency probe, two live runs' envelope (min of mins, max of maxes)


def a5_cleanup_verdict(per_light: dict[str, str], unmatched_puts: dict[str, list[Any]],
                       after_restore: dict[str, bool], left: list[Any], e9: list[str]) -> bool:
    """Every dtls-drop case: after the drop each driven light is `restored` (it matched a
    frame we sent, or its pre-image) or carries an `unknown_owner` obligation; ZERO writes reached a light with an
    obligation before the harness's Restore call; after Restore every pre-image reads back, no obligation of the op is
    left and the leftovers check holds."""
    return all(v in ("restored", "unknown_owner") for v in per_light.values()) \
        and not any(unmatched_puts.values()) and all(after_restore.values()) and not left and not e9


def _a5_cleanup(p: Probe, prod: Product, op: str, oracle: dict[str, dict[str, Any]], t_from: float) -> dict[str, Any]:
    mine = {o["light"]: o for o in prod.do("obligations")["obligations"] if o["op_id"] == op}
    rest = _restored(p, oracle)
    per_light = {lid: "restored" if rest[lid] and lid not in mine else
                 "unknown_owner" if (mine.get(lid) or {}).get("outcome") == "unknown_owner" else "neither"
                 for lid in LIGHTS}
    unmatched_puts = {lid: [ln.as_json() for ln in list(p.px.lines) if ln.ts >= t_from and f"/lights/{lid}/" in ln.addr]
                      for lid in mine}  # proxy-checked, before the Restore call below
    restores = {lid: prod.do("restore_obligation", id=o["id"], timeout=30) for lid, o in mine.items()}
    _wait(lambda: all(_restored(p, oracle).values()), 5.0, 0.25)
    after_restore = _restored(p, oracle)
    left = [o for o in prod.do("obligations")["obligations"] if o["op_id"] == op]
    e9 = list(prod.do("status")["e9"])
    return {"per_light": per_light, "obligations": mine, "unmatched_puts": unmatched_puts,
            "obligation_restores": restores, "restored_after_restore": after_restore, "obligations_left": left,
            "e9": e9, "pass": a5_cleanup_verdict(per_light, unmatched_puts, after_restore, left, e9)}


def a5c_close_ok(close_reason: str | None, obligations: list[str]) -> bool:
    """The journal keeps build-1 `failed`; the projection reports `restore_failed` exactly when
    the op left an open restore obligation. An exhausted op with no obligation projects `failed`."""
    return close_reason == ("restore_failed" if obligations else "failed")


@pytest.mark.parametrize("rep", range(1, REPS + EXTRA + 1))
@pytest.mark.parametrize("case", ["a", "b", "c"])
def test_a5_dtls_drop(fx: Any, rep: int, case: str) -> None:
    if fx is None:
        return
    p, state, oracle = fx
    prod = Product(p, state)
    doc: dict[str, Any] = {"case": case}
    try:
        op = _start(prod, PALETTE)
        _wait(lambda: _ours_active(p), 5.0)
        hole = {"a": T_BRIDGE_MIN / 3, "b": T_BRIDGE_MAX + 5.0, "c": T_BRIDGE_MAX + 5.0}[case]
        if case == "c":
            prod.do("fault", refuse=99)
        w = CUR["watch"]
        if case != "a" and w is not None:  # only a blackhole past T_bridge makes the bridge drop the stream
            w.drop_open()
        t_hole_wall = time.time()
        prod.do("fault", blackhole=True)
        t_hole = time.monotonic()
        time.sleep(0.3)
        wire = _wire_count(p, hole - 1.0)
        time.sleep(max(0.0, hole - (time.monotonic() - t_hole)))
        prod.do("fault", blackhole=False)
        if case != "a" and w is not None:
            w.drop_close()
        doc["datagrams_during_blackhole"] = wire()
        doc["blackhole_s"] = round(hole, 2)
        if case == "a":
            f0 = prod.do("frames")["frames"]
            moving, resume_s = _wait(lambda: prod.do("frames")["frames"] > f0 + 25 and _ours_active(p), 5.0)
            o = prod.do("op", op=op)["op"]
            doc.update(reconnects=o["reconnects"], resumed_s=round(resume_s, 2), state=o["state"])
            ok = o["reconnects"] == 0 and bool(moving) and o["state"] == "running"
        elif case == "b":
            st, back_s = _wait(lambda: _ours_active(p) and prod.do("op", op=op)["op"]["state"] == "running", 10.0)
            f0 = prod.do("frames")["frames"]  # frames flow again after the reconnect, not only the state
            moving, _ = _wait(lambda: prod.do("frames")["frames"] > f0 + 25, 5.0)
            o = prod.do("op", op=op)["op"]
            doc.update(reconnects=o["reconnects"], active_again_s=round(back_s, 2), state=o["state"],
                       frames_after_reconnect=bool(moving))
            ok = o["reconnects"] == 1 and bool(st) and back_s <= 10.0 and o["state"] == "running" and bool(moving)
        else:
            o, _ = _wait(lambda: (prod.do("op", op=op)["op"] or {}).get("state") == "closed"
                         and prod.do("op", op=op)["op"], 30.0, 0.5)
            alerts = [a["kind"] for a in prod.do("status").get("alerts", [])]
            rest = _restored(p, oracle)
            owed = sorted(o["light"] for o in prod.do("obligations")["obligations"] if o["op_id"] == op)
            doc.update(close_reason=(o or {}).get("close_reason"), restore=(o or {}).get("restore"), alerts=alerts,
                       restored=rest, obligations_after_close=owed)
            # fail closed; a light matching no sent frame is left alone and offered for Restore
            ok = bool(o) and a5c_close_ok(o["close_reason"], owed) and "effect_failed" in alerts
        ok = ok and doc["datagrams_during_blackhole"] == 0
        if case != "c":
            doc["stop_restore"] = prod.do("stop", op=op, timeout=30).get("restore")
            _wait(lambda: all(_restored(p, oracle).values()), 5.0)
        doc["cleanup"] = _a5_cleanup(p, prod, op, oracle, t_hole_wall)
        ok = ok and doc["cleanup"]["pass"]
    finally:
        prod.close()
    _save(p, "dtls-drop", (ord(case) - 97) * STRIDE + rep, {"pass": ok, **doc})
    _judge(ok, doc)


# ---------------------------------------------------------------------------------- slot-respect
@pytest.mark.parametrize("rep", range(1, REPS + EXTRA + 1))
def test_a6_slot_respect(fx: Any, rep: int) -> None:
    if fx is None:
        return
    p, state, oracle = fx
    prod = Product(p, state)
    doc: dict[str, Any] = {"branch_p0_5": "refused"}
    ent = p._ent()  # noqa: SLF001
    try:
        op = _start(prod, CANDLE)
        _wait(lambda: _ours_active(p), 5.0)
        ccid = p.canary_create("23", [ent["23"]], f"Hue Bridge UI canary a6 {os.urandom(3).hex()}")  # second-streamer's shape
        code, _ = p.canary.action(ccid, "start")
        time.sleep(2.0)
        ours_ok, theirs = bool(_ours_active(p)), _cfg_status(p, ccid)[0]
        doc.update(canary_start_http=code, ours_still_active=ours_ok, canary_status=theirs.get("status"))
        refused_ok = ours_ok and theirs.get("status") != "active"
        prod.do("stop", op=op, timeout=30)
        _wait(lambda: all(_restored(p, oracle).values()), 5.0)
        # start while the canary holds the slot -> busy, 0 Hue Bridge UI writes
        code2, _ = p.canary.action(ccid, "start")
        held, _ = _wait(lambda: _cfg_status(p, ccid)[0].get("status") == "active", 3.0)
        n_lines = len(p.px.lines)
        out = prod.do("start", spec=CANDLE, lights=LIGHTS, seed=1, timeout=60)
        writes = [ln.as_json() for ln in p.px.lines[n_lines:] if ln.method in ("PUT", "POST", "DELETE")]
        doc.update(canary_held_slot=bool(held), start_while_held=out, writes_after=len(writes))
        busy_ok = (out.get("refused") == "SLOT_BUSY" and not writes) if held else None
        if held:
            p.canary.action(ccid, "stop")
        p.canary.delete(ccid)
    finally:
        prod.close()
    ok = refused_ok and busy_ok is not False
    doc["canary_could_hold_slot"] = busy_ok is not None
    _save(p, "slot-respect", rep, {"pass": ok, **doc})
    _judge(ok, doc)


# ---------------------------------------------------------------------------------- interlocks
@pytest.mark.parametrize("rep", range(1, REPS + EXTRA + 1))
def test_a7_interlocks(fx: Any, rep: int) -> None:
    if fx is None:
        return
    p, state, oracle = fx
    prod = Product(p, state)
    try:
        rc8 = prod.do("set_light", light="8", state={"bri": 151})  # a receipt touching 8, before the effect
        op = _start(prod, CANDLE)
        d23 = prod.do("set_light", light="23", state={"bri": 10})
        rv8 = prod.do("revert", receipt=rc8["receipt"])
        prod.do("stop", op=op, timeout=30)
        rv8b = prod.do("revert", receipt=rc8["receipt"])
        d23b = prod.do("set_light", light="23", state={"bri": 121})
        prod.do("revert", receipt=d23b.get("receipt", ""))
    finally:
        prod.close()
    ok = d23.get("refused") == "HOST_OP_ACTIVE" and rv8.get("refused") == "HOST_OP_ACTIVE" \
        and "receipt" in rv8b and "receipt" in d23b
    _save(p, "interlocks", rep, {"pass": ok, "direct_23_during": d23, "revert_8_during": rv8, "revert_8_after": rv8b,
                         "direct_23_after": d23b})
    _judge(ok)


# ---------------------------------------------------------------------------------- sigterm
@pytest.mark.parametrize("rep", range(1, REPS + EXTRA + 1))
@pytest.mark.parametrize("phase", ["running", "reconnecting"])
def test_a8_sigterm(fx: Any, rep: int, phase: str) -> None:
    if fx is None:
        return
    p, state, oracle = fx
    prod = Product(p, state)
    op = _start(prod, PALETTE)
    _wait(lambda: _ours_active(p), 5.0)
    t_hole_wall = time.time()
    w = CUR["watch"]
    if phase == "reconnecting":
        if w is not None:  # the blackhole can outlast T_bridge: the bridge then commits our last frame (dtls-drop b/c)
            w.drop_open()
        prod.do("fault", blackhole=True, refuse=99)
        _wait(lambda: (prod.do("op", op=op)["op"] or {}).get("state") == "reconnecting", 30.0, 0.5)
    seen = (prod.do("op", op=op)["op"] or {}).get("state")
    secs, rc = prod.sigterm()
    if phase == "reconnecting" and w is not None:
        w.drop_close()
    after = Product(p, state)  # read the journal through the product itself
    try:
        o = after.do("op", op=op)["op"]
        rest = _restored(p, oracle)
        if phase == "reconnecting":
            # a disconnected run fails closed; a light matching no sent frame carries an unknown_owner
            # obligation, judged and resolved (Restore + readback) exactly as the dtls-drop cleanup gate does
            owed = sorted(x["light"] for x in after.do("obligations")["obligations"] if x["op_id"] == op)
            cleanup = _a5_cleanup(p, after, op, oracle, t_hole_wall)
            closed_ok = o["close_reason"] == ("restore_failed" if owed else "stopped") and cleanup["pass"]
        else:
            owed, cleanup = [], None
            closed_ok = all(rest.values()) and o["close_reason"] == "stopped"
    finally:
        after.close()
    ok = seen == phase and secs <= 20.0 and rc == 0 and closed_ok
    _save(p, "sigterm", rep + (0 if phase == "running" else STRIDE),
          {"pass": ok, "phase": phase, "state_at_sigterm": seen, "exit_s": round(secs, 2), "rc": rc,
           "close_reason": o["close_reason"], "restored": rest, "obligations_after_close": owed, "cleanup": cleanup})
    _judge(ok)


# ---------------------------------------------------------------------------------- kill9
@pytest.mark.parametrize("rep", range(1, REPS + EXTRA + 1))
@pytest.mark.parametrize("boundary", list(BOUNDARIES))
def test_a9_kill9(fx: Any, rep: int, boundary: str) -> None:
    if fx is None:
        return
    p, state, oracle = fx
    prod = Product(p, state, kill_at=boundary)
    out = prod.do("start", spec=CANDLE, lights=LIGHTS, seed=3, timeout=60)
    if boundary in ("after_stop_put", "restore_1") and "op" in out:
        time.sleep(2.0)
        prod.do("stop", op=out["op"], timeout=30)
    elif boundary == "running":
        time.sleep(1.0)
    rc = prod.proc.wait(30)
    lines_before = len(p.px.lines)
    t0 = time.monotonic()
    again = Product(p, state)  # restart the PRODUCT: its startup reconciler closes the op
    try:
        st = again.do("status")
        ops = [o for o in _closed_ops(again)]
    finally:
        again.close()
    took = time.monotonic() - t0
    last = ops[-1] if ops else {}
    restore_lines = [ln.as_json() for ln in p.px.lines[lines_before:] if "/lights/" in ln.addr]
    recs = _host_records(p, "effect_restore")
    by_reconciler = [r for r in recs if r["op_id"] == last.get("op_id") and r.get("principal") == "system:reconciler"]
    rest = _restored(p, oracle)
    ok = rc == -signal.SIGKILL and took <= 30 and not st["open"] and last.get("close_reason") == BOUNDARIES[boundary] \
        and all(ln["source"] == "Hue Bridge UI" and ln["permitted"] for ln in restore_lines) and all(rest.values()) \
        and not _ours_active(p) and (BOUNDARIES[boundary] == "recovered" or len(by_reconciler) >= 1 or not restore_lines)
    _save(p, "kill9", list(BOUNDARIES).index(boundary) * STRIDE + rep,
          {"pass": ok, "boundary": boundary, "kill_rc": rc, "restart_to_closed_s": round(took, 2),
           "close_reason": last.get("close_reason"), "declared": BOUNDARIES[boundary], "restore": last.get("restore"),
           "restore_lines_after_restart": restore_lines, "restored_vs_oracle": rest,
           "restore_records_by_reconciler": by_reconciler,
           "coordinator_recovery_actions_needed": [x for x, v in rest.items() if not v]})
    _judge(ok)


def _host_records(p: Probe, kind: str) -> list[dict[str, Any]]:
    path = p.evidence.parent / "fx-product" / B / "host_ops.jsonl"
    return [r["payload"] for r in map(json.loads, path.read_text().splitlines()) if r["kind"] == kind]


def _prime_proxy(p: Probe, state: Path) -> None:
    """The recording proxy's ownership index learns the product's earlier creates (a previous, failed run's
    configurations), so the product's cleanup of them is explained, as `_adopt_durable` does for the probes."""
    from hue_bridge_ui.core.address import Class
    from hue_bridge_ui.stream.journal import HostOpsStore
    db = state / B / "receipts.db"
    if not db.exists():
        return
    s = HostOpsStore(db)
    try:
        for bridge, cls, cid, receipt_id in s.created_rows():
            r = s.receipt(receipt_id)
            if r is not None:
                p.px.index.by[(bridge, Class(cls), cid)] = r
    finally:
        s.close()


def _closed_ops(prod: Product) -> list[dict[str, Any]]:
    # the product journals every op; the newest closed one is this run's
    path = prod.p.evidence.parent / "fx-product" / B / "host_ops.jsonl"
    ops: dict[str, dict[str, Any]] = {}
    for line in path.read_text().splitlines():
        r = json.loads(line)
        if r["kind"] == "effect_closed":
            ops[r["payload"]["op_id"]] = r["payload"]
    return list(ops.values())


# ---------------------------------------------------------------------------------- rollback-drill
PREV_TREE = Path.home() / ".cache" / "hue-bridge-ui-prev-release"  # `git archive <previous release>`, placed before the run


@pytest.mark.parametrize("rep", range(1, REPS + EXTRA + 1))
def test_rd1_rollback_drill(fx: Any, rep: int) -> None:
    if fx is None:
        return
    p, state, oracle = fx
    if not (PREV_TREE / "hue_bridge_ui").is_dir():
        pytest.fail(f"the rollback drill needs the previous release tree at {PREV_TREE}", pytrace=False)
    prod = Product(p, state)
    op = _start(prod, CANDLE)
    _wait(lambda: _ours_active(p), 5.0)
    secs, rc = prod.sigterm()  # the deploy script stops the container first: SIGTERM stops + restores
    env = {k: v for k, v in os.environ.items() if not k.startswith(("HUE_BRIDGE_UI_COORDINATOR", "PYTEST"))}
    env.update({"HUE_BRIDGE_UI_BRIDGES": f"{B}@{p.ip}", "HUE_BRIDGE_UI_JOURNAL_DIR": str(state), "HUE_BRIDGE_UI_SSE": "0",
                "HUE_BRIDGE_UI_DB": str(state / "cache.db")})
    stop_all = subprocess.run([sys.executable, "-m", "hue_bridge_ui", "effects", "stop", "--all"], env=env,
                              capture_output=True, text=True, timeout=120)
    e9_ok = stop_all.returncode == 0 and not _ours_active(p) and all(_restored(p, oracle).values())
    prev = subprocess.run([sys.executable, str(Path(__file__).with_name("rd1_prev_boot.py")), str(state), B],
                          cwd=PREV_TREE, env={**env, "PYTHONPATH": str(PREV_TREE)}, capture_output=True, text=True,
                          timeout=180)
    prev_doc = json.loads(prev.stdout.strip().splitlines()[-1]) if prev.stdout.strip() else {"stderr": prev.stderr[-800:]}
    again = Product(p, state)  # the current image on the same volume
    try:
        o = again.do("op", op=op)["op"]
    finally:
        again.close()
    ok = rc == 0 and e9_ok and prev_doc.get("serves") is True and prev_doc.get("head_equal") is True \
        and prev_doc.get("bridges_reachable") is True and prev_doc.get("host_ops_present") is True \
        and bool(o) and o["state"] == "closed" and o["close_reason"] == "stopped"
    _save(p, "rollback-drill", rep, {"pass": ok, "sigterm_s": round(secs, 2), "stop_all_rc": stop_all.returncode,
                         "stop_all_out": stop_all.stdout.strip()[-400:], "e9_after_stop_all": e9_ok,
                         "previous_release": (PREV_TREE / "RELEASE").read_text().strip()
                         if (PREV_TREE / "RELEASE").exists() else "?", "previous_boot": prev_doc,
                         "effect_op_after": o})
    _judge(ok)


# ---------------------------------------------------------------------------------- record
def test_zz_e9_and_record(fx_mod: Any) -> None:
    p, state = fx_mod
    # the product's own configurations (its receipts, its tag): deleted through the product's writer, then the harness leftovers
    prod = Product(p, state)
    try:
        gc = prod.do("gc", timeout=120)
    finally:
        prod.close()
    recover_probe(p)
    RUN["e9"] = RESULTS.get("e9") is True and gc.get("left") == [] and not [c for c in p.configs()
                                                                          if c.get("status") == "active"]
    seen_cases = RUN.get("cases", {})
    cases_ok = {k: v.count("pass") >= REPS and "fail" not in v for k, v in seen_cases.items()}
    missing = sorted(EXPECTED_CASES - set(seen_cases))  # a deselected scenario certifies nothing
    passed = sorted(g for g, runs in RUN["runs"].items()
                    if runs.count("pass") >= REPS and "fail" not in runs and all(cases_ok.values()) and not missing)
    between = RUN.get("between_reps", [])
    p.save("stream-summary", {"runs": RUN["runs"], "cases": RUN.get("cases"), "missing_cases": missing, "passed": passed,
                          "e9": RUN["e9"], "between_reps_ok": all(b["ok"] for b in between),
                          "between_reps_resolved": [b for b in between if b["resolved"] or not b["ok"]],
                          "gc_before": RUN.get("gc_before"), "gc": gc})
    path = os.environ.get("HUE_BRIDGE_UI_RIG_COMPLETION_RECORD")
    if path and RUN["e9"] and set(passed) >= set(GATES) and all(b["ok"] for b in between):
        Path(path).write_text(json.dumps({"run": os.environ.get("HUE_BRIDGE_UI_COORDINATOR_RUN"),
                                          "selection": "effects-stream", "ids": sorted(GATES), "e9": True}))
        os.chmod(path, 0o600)
    assert RUN["e9"]
