"""Liveness harness against the REAL runtime (live mode, poll + SSE threads) on a fake TLS bridge.

These are offline stand-ins for the live acceptance run the operator performs on the four
bridges; they prove the harness measures the SSE path (SSE off -> the gate fails),
restores the light, discards a mid-trial foreign write, and that `--mode acceptance`
refuses missing flags.
"""

from __future__ import annotations

import secrets
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
import uvicorn

from hue_bridge_ui.config import load
from hue_bridge_ui.runtime import Runtime, build_app
from tests.conftest import Live
from tests.harness import liveness as lv
from tests.harness.liveness import DEFAULT_LIVENESS_LIGHT, BridgeResult, Trial, verdict
from tests._fixtures import HOUSE_ENV


@dataclass
class Rig:
    live: Live
    rt: Runtime
    sock: Path
    secret_file: Path
    env: dict[str, str]
    port: int  # same app on loopback TCP too (the production transport)


def _rig(live: Live, tmp_path: Path, *, sse: bool, poll_s: float = 30.0) -> Iterator[Rig]:
    secret = tmp_path / "secret"
    secret.write_text(secrets.token_urlsafe(32))
    sock = tmp_path / "run" / "hue.sock"
    sock.parent.mkdir()
    env = {"HUE_BRIDGE_UI_BRIDGES": f"{live.bridge_id}@127.0.0.1:{live.port}",
           f"HUE_BRIDGE_UI_KEYFILE_{live.bridge_id}": str(live.keyfile),
           f"HUE_BRIDGE_UI_HARNESS_KEYFILE_{live.bridge_id}": str(live.keyfile),
           "HUE_BRIDGE_UI_CA": str(live.pki.ca), "HUE_BRIDGE_UI_SECRET_FILE": str(secret), "HUE_BRIDGE_UI_SOCKET": str(sock),
           "HUE_BRIDGE_UI_DB": str(tmp_path / "state.db"), "HUE_BRIDGE_UI_SSE": "1" if sse else "0",
           "HUE_BRIDGE_UI_POLL_S": str(poll_s)}
    rt = Runtime(load({**HOUSE_ENV, **env}))
    rt.start_live()
    server = uvicorn.Server(uvicorn.Config(build_app(rt), uds=str(sock), log_level="warning"))
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    from tests.web.test_entrypoint import free_port
    port = free_port()
    tcp = uvicorn.Server(uvicorn.Config(build_app(rt), host="127.0.0.1", port=port, log_level="warning"))
    t2 = threading.Thread(target=tcp.run, daemon=True)
    t2.start()
    for _ in range(200):
        if server.started and tcp.started:
            break
        time.sleep(0.02)
    if sse:  # wait until the stream is up
        for _ in range(200):
            if rt.sse[live.bridge_id].health.state.value == "connected":
                break
            time.sleep(0.02)
    try:
        yield Rig(live, rt, sock, secret, env, port)
    finally:
        server.should_exit = tcp.should_exit = True
        for s in rt.sse.values():
            s.stop()
        for p in rt.pollers.values():
            p.stop()
        t.join(5)
        t2.join(5)
        rt.close()


@pytest.fixture
def rig_sse(live: Live, tmp_path: Path) -> Iterator[Rig]:
    yield from _rig(live, tmp_path, sse=True)


@pytest.fixture
def rig_nosse(live: Live, tmp_path: Path) -> Iterator[Rig]:
    yield from _rig(live, tmp_path, sse=False)


def _session(r: Rig) -> lv._TestLightSession:
    return lv._TestLightSession("127.0.0.1", r.live.bridge_id, r.live.ours, "8", ca=r.live.pki.ca,
                                port=r.live.port)


def _reader(r: Rig) -> lv.StateReader:
    return lv.state_reader(f"unix:{r.sock}", r.secret_file.read_text().strip())


def test_state_reader_plain_http_only_to_loopback() -> None:
    lv.state_reader("http://127.0.0.1:8791", "s" * 32)
    lv.state_reader("http://[::1]:8791/", "s" * 32)
    for bad in ("http://192.0.2.18:8791", "http://ui.example:8791"):
        with pytest.raises(lv.HarnessError):
            lv.state_reader(bad, "s" * 32)


FAST: dict[str, Any] = {"trials": 5, "timeout_s": 3.0, "settle_s": 0.2, "log": lambda s: None}


def test_default_light_is_aces_closet_light() -> None:
    assert DEFAULT_LIVENESS_LIGHT == "EC5EEDFFFEAF55DC/lights/8"
    from tests._fixtures import load_v1
    light = load_v1("192.0.2.201")["lights"]["8"]
    assert light["name"] == "Sam's Closet Light" and light["uniqueid"] == "00:17:88:01:f0:63:69:8f-0b"


def test_sse_on_passes_and_restores(rig_sse: Rig) -> None:
    before = dict(rig_sse.live.fb.dump["lights"]["8"]["state"])
    res = lv.run_bridge(_session(rig_sse), _reader(rig_sse), **FAST)
    assert len(res.latencies) == 5 and not res.error, res
    assert res.restored
    after = rig_sse.live.fb.dump["lights"]["8"]["state"]
    for k in ("on", "bri", "xy"):
        assert after[k] == before[k], k
    v = verdict([res], expect_bridges=1, trials=5, mode="acceptance", no_sse=False, max_discard=3)
    assert v.passed, v
    assert (res.p(95) or 99) < 1.0
    # only the test light was ever written
    puts = [p for m, p in rig_sse.live.fb.calls if m != "GET"]
    assert puts and all(p.endswith("/lights/8/state") for p in puts)


def test_sse_off_gate_fails(rig_nosse: Rig) -> None:
    """Mutation check: same trials with HUE_BRIDGE_UI_SSE=0 -> poll-only (30 s) -> timeouts -> FAIL."""
    res = lv.run_bridge(_session(rig_nosse), _reader(rig_nosse), **FAST)
    assert res.restored
    assert sum(t.timed_out for t in res.trials) == 5
    gate = verdict([res], expect_bridges=1, trials=5, mode="acceptance", no_sse=False, max_discard=3)
    assert not gate.passed
    mut = verdict([res], expect_bridges=1, trials=5, mode="acceptance", no_sse=True, max_discard=3)
    assert mut.passed and "sse_off=FAIL(expected)" in mut.line


def test_no_sse_flag_fails_if_sse_actually_on(rig_sse: Rig) -> None:
    """--no-sse against an SSE-on server must NOT report the expected failure."""
    res = lv.run_bridge(_session(rig_sse), _reader(rig_sse), **FAST)
    mut = verdict([res], expect_bridges=1, trials=5, mode="acceptance", no_sse=True, max_discard=3)
    assert not mut.passed and "PASS(UNEXPECTED)" in mut.line


def test_rule_overriding_our_write_is_discarded_and_replaced(rig_sse: Rig) -> None:
    """A motion rule wins the race on trial 2: the bridge ends at the rule's value, Hue Bridge UI never
    shows ours. That trial is DISCARDED (not a timeout failure) and replaced."""
    fb = rig_sse.live.fb
    seen = {"puts": 0, "fired": 0}

    def motion_rule(light_id: str, body: dict[str, Any]) -> dict[str, Any]:
        seen["puts"] += 1
        if seen["puts"] == 3 and "bri" in body:  # PUT 1 = {on}, 2 = trial 1, 3 = trial 2
            seen["fired"] += 1
            return {**body, "bri": 17}
        return body

    fb.pre_put = motion_rule
    res = lv.run_bridge(_session(rig_sse), _reader(rig_sse), **FAST)
    fb.pre_put = None
    assert seen["fired"] == 1
    disc = [t for t in res.trials if t.discarded]
    assert len(disc) == 1 and "17" in disc[0].discarded and not disc[0].timed_out
    assert not any(t.timed_out for t in res.trials)
    assert len(res.latencies) == 5 and res.restored
    assert verdict([res], expect_bridges=1, trials=5, mode="acceptance", no_sse=False, max_discard=3).passed


def test_foreign_write_after_observation_keeps_the_trial(rig_sse: Rig) -> None:
    """Paired negative: a rule that writes AFTER Hue Bridge UI already showed our value does not void it."""
    fb = rig_sse.live.fb
    fired = {"n": 0}

    def late_rule(light_id: str, body: dict[str, Any]) -> None:
        if fired["n"] == 0 and sum(1 for m, _ in fb.calls if m == "PUT") == 3:
            fired["n"] = 1
            threading.Timer(0.5, fb.apply_put, args=(light_id, {"bri": 17})).start()

    fb.put_hook = late_rule
    res = lv.run_bridge(_session(rig_sse), _reader(rig_sse), **FAST)
    fb.put_hook = None
    assert fired["n"] == 1
    assert len(res.latencies) == 5 and res.restored


def test_rule_override_every_trial_fails_the_bridge(rig_sse: Rig) -> None:
    """Discards are capped: a light a rule keeps writing cannot pass by discarding everything."""
    rig_sse.live.fb.pre_put = lambda lid, body: {**body, "bri": 17} if "bri" in body and body["bri"] != 254 \
        and len(body) == 1 else body
    res = lv.run_bridge(_session(rig_sse), _reader(rig_sse), **{**FAST, "max_discard": 2})
    rig_sse.live.fb.pre_put = None
    assert sum(bool(t.discarded) for t in res.trials) == 3 and not res.latencies
    assert not verdict([res], expect_bridges=1, trials=5, mode="acceptance", no_sse=False, max_discard=2).passed


def test_verdict_acceptance_refuses_missing_bridge_and_unrestored() -> None:
    ok = BridgeResult("A", "8", [Trial(i, 100 + i, 0.0, latency_s=0.2) for i in range(20)], restored=True)
    assert verdict([ok], expect_bridges=1, trials=20, mode="acceptance", no_sse=False, max_discard=3).passed
    assert not verdict([ok], expect_bridges=4, trials=20, mode="acceptance", no_sse=False, max_discard=3).passed
    unrestored = BridgeResult("A", "8", ok.trials, restored=False)
    assert not verdict([unrestored], expect_bridges=1, trials=20, mode="acceptance", no_sse=False,
                       max_discard=3).passed
    slow = BridgeResult("A", "8", [Trial(i, 1, 0.0, latency_s=2.5) for i in range(20)], restored=True)
    assert not verdict([slow], expect_bridges=1, trials=20, mode="acceptance", no_sse=False, max_discard=3).passed
    many = BridgeResult("A", "8", ok.trials + [Trial(99, 1, 0, discarded="x")] * 4, restored=True)
    assert not verdict([many], expect_bridges=1, trials=20, mode="acceptance", no_sse=False, max_discard=3).passed
    short = BridgeResult("A", "8", ok.trials[:15], restored=True)
    assert not verdict([short], expect_bridges=1, trials=20, mode="acceptance", no_sse=False, max_discard=3).passed


def test_cli_acceptance_missing_flags_is_failure(tmp_path: Path) -> None:
    (tmp_path / "s").write_text("x" * 32)
    rc = lv.main(["--mode", "acceptance", "--secret-file", str(tmp_path / "s")], env={})
    assert rc == 2
    rc = lv.main(["--mode", "acceptance", "--bridges", "EC5EEDFFFEAF55DC"], env={})
    assert rc == 2  # no secret file
    rc = lv.main(["--mode", "acceptance", "--bridges", "EC5EEDFFFE1475F8", "--secret-file",
                  str(tmp_path / "s")], env={})
    assert rc == 2  # no test light configured for that bridge


def test_cli_end_to_end(rig_sse: Rig, capsys: pytest.CaptureFixture[str]) -> None:
    env = dict(rig_sse.env, HUE_BRIDGE_UI_LIVENESS_LIGHT=f"{rig_sse.live.bridge_id}/lights/8")
    rc = lv.main(["--bridges", rig_sse.live.bridge_id, "--mode", "acceptance", "--trials", "3",
                  "--state-url", f"http://127.0.0.1:{rig_sse.port}"], env=env)
    out = capsys.readouterr().out
    assert rc == 0, out
    assert out.strip().splitlines()[-1].startswith("p95<=2.0s 1/1;")
    assert rig_sse.live.ours not in out
