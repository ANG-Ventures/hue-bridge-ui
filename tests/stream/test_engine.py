"""The host-streamed engine on the loopback fake bridge:
start/stop + restore, the interlock + RestoreHandle, confinement, the supervisor (preempt, reconnect
on attempt 2, exhaustion, flapping, stop during `reconnecting`), and the reconciler per crash boundary."""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from hue_bridge_ui.model.effects import Candle, Order, PaletteCycle, Spread
from hue_bridge_ui.stream.engine import StreamEngine
from hue_bridge_ui.stream.journal import HostKind
from hue_bridge_ui.writer.allowlist import Allowlist
from tests._fixtures import DEV_BRIDGE
from hue_bridge_ui.writer.errors import Code, WriteRefused
from hue_bridge_ui.writer.v2 import CFG, V2Writer
from hue_bridge_ui.writer.writer import light_signature
from tests.stream.faulty_transport import Hub
from tests.writer.conftest import WRig, wrig  # noqa: F401  (fixture)

B = DEV_BRIDGE
LIGHTS = ("8", "23", "24")
PAL = PaletteCycle(((0.6, 0.35), (0.17, 0.7), (0.15, 0.06)), 4.0, (40, 254), Order.sequence, Spread.offset)
CANDLE = Candle((0.52, 0.41), (40, 254), 0.1)


class Kill(BaseException):
    """Stands in for SIGKILL at a boundary: nothing after it runs (not an Exception, so no handler sees it)."""


@dataclass
class ERig:
    wrig: WRig
    v2: V2Writer
    hub: Hub
    eng: StreamEngine
    alerts: list[tuple[str, str]]
    notes: list[str]

    def engine(self, boundary: Callable[[str], None] | None = None) -> StreamEngine:
        return StreamEngine(self.v2, app_id=self.wrig.fb.app_id(self.wrig.ours), transport_factory=self.hub.factory,
                            alert=lambda k, b, d: self.alerts.append((k, d)),
                            notify=lambda k, b, d: self.notes.append(k), frame_hz=200.0, supervise_s=0.05,
                            reconnect_delays=(0.01, 0.02, 0.04), restore_settle_s=0.0, restore_retry_s=0.0,
                            boundary=boundary)

    def light(self, lid: str) -> dict[str, Any]:
        return dict(self.wrig.fb.dump["lights"][lid]["state"])

    def kinds(self) -> list[str]:
        return [r.kind.value for r in self.v2.journal.records()]


def _seed_lights(fb: Any) -> dict[str, dict[str, Any]]:
    """Distinct pre-images (A-gates): 8 an xy colour, 23 ct, 24 off."""
    fb.dump["lights"]["8"]["state"].update({"on": True, "bri": 120, "colormode": "xy", "xy": [0.3, 0.4]})
    fb.dump["lights"]["23"]["state"].update({"on": True, "bri": 200, "colormode": "ct", "ct": 300})
    fb.dump["lights"]["24"]["state"].update({"on": False, "bri": 50, "colormode": "ct", "ct": 400})
    return {lid: light_signature(fb.dump["lights"][lid]["state"]) for lid in LIGHTS}


@pytest.fixture
def erig(wrig: WRig) -> Iterator[ERig]:
    _seed_lights(wrig.fb)
    v2 = V2Writer.open(wrig.w, wrig.tmp / "journal", wrig.tmp / "state.db")
    alerts: list[tuple[str, str]] = []
    notes: list[str] = []
    r = ERig(wrig, v2, Hub(), None, alerts, notes)  # type: ignore[arg-type]
    r.eng = r.engine()
    try:
        yield r
    finally:
        for op in list(r.eng._runs):
            r.eng.stop(op, "ace")
        v2.close()


def _wait(pred: Callable[[], bool], s: float = 15.0) -> None:
    """Poll `pred` until it holds. It returns as soon as it does, so the cap only matters on a failure: keep it far
    above the measured wait (the slowest default wait took 2.4 s idle and over 3 s on a loaded runner)."""
    t0 = time.monotonic()
    while not pred():
        if time.monotonic() - t0 > s:
            raise AssertionError("timed out")
        time.sleep(0.005)


def _cfg(r: ERig) -> dict[str, Any]:
    """Our configuration (a test may add a foreign one beside it)."""
    (c,) = [c for c in r.wrig.fb.v2_configs.values() if r.v2.store.lookup(B, CFG, str(c["id"])) is not None]
    return c


def _restored(r: ERig, pre: dict[str, dict[str, Any]]) -> bool:
    return all(light_signature(r.light(lid)) == pre[lid] for lid in LIGHTS)


# ------------------------------------------------------------------ streamer, channel map and stop shape, offline
def test_start_streams_ours_by_id_fixed_set_then_stop_restores(erig: ERig) -> None:
    r = erig
    pre = {lid: light_signature(r.light(lid)) for lid in LIGHTS}
    op = r.eng.start(PAL, LIGHTS, "ace", seed=3)
    cfg = _cfg(r)
    assert cfg["status"] == "active" and cfg["active_streamer"]["rid"] == r.wrig.fb.app_id(r.wrig.ours)  # the active streamer is ours
    _wait(lambda: len(r.hub.packets) > 20)
    # every packet carries exactly the configuration's channels, mapped to {8, 23, 24}
    assert sorted(r.eng._runs[op].channels.values()) == sorted(LIGHTS)
    assert {len(p) for p in r.hub.packets} == {16 + 36 + 7 * 3}
    assert r.v2.store.op(op)["state"] == "running"
    # mutate the lights as if the stream had (REST does not follow frames on a bridge, but a foreign
    # app or the bridge might): stop must put back the pre-images regardless
    for lid in LIGHTS:
        r.wrig.fb.dump["lights"][lid]["state"].update({"on": True, "bri": 7, "colormode": "xy", "xy": [0.6, 0.35]})
    res = r.eng.stop(op, "ace")
    assert res == {x: "ok" for x in LIGHTS}
    assert _cfg(r)["status"] == "inactive" and _restored(r, pre)  # stopped and restored
    doc = r.v2.store.op(op)
    assert doc["state"] == "closed" and doc["close_reason"] == "stopped" and doc["frames_sent"] > 20
    assert r.v2.store.open_ops() == []  # no open op


def test_start_records_stage_timings_in_order_without_journaling_them(erig: ERig) -> None:
    """Cold path: where a start's seconds go, measured in the product.
    Seconds since start() was entered, per stage, plus the wall clock of entry (to line up with the harness)."""
    r = erig
    before = time.time()
    op = r.eng.start(PAL, LIGHTS, "ace", seed=3)
    _wait(lambda: "first_frame" in r.eng.running()[0]["timings"]["stages"])
    t = r.eng.running()[0]["timings"]
    stages = ["reads", "config", "pre_images", "start_ack", "map_checked", "handshake", "first_frame"]
    assert list(t["stages"]) == stages
    vals = [t["stages"][s] for s in stages]
    assert vals == sorted(vals) and vals[0] >= 0.0
    assert before <= t["entry_wall"] <= time.time()
    assert not any("stages" in json.dumps(rec.payload) for rec in r.v2.journal.records())  # host journal unchanged
    r.eng.stop(op, "ace")


def test_stop_mints_no_receipt_and_restore_writes_are_journaled_under_the_op(erig: ERig) -> None:
    r = erig
    n_v1 = len(r.wrig.w.store.list(B)) if hasattr(r.wrig.w.store, "list") else None
    op = r.eng.start(CANDLE, LIGHTS, "ace")
    r.eng.stop(op, "ace")
    rest = [rec.payload for rec in r.v2.journal.records() if rec.kind is HostKind.effect_restore]
    attempts = [x for x in rest if x.get("phase") == "attempt"]  # durable before the batch
    rest = [x for x in rest if x.get("phase") != "attempt"]
    assert [x["light"] for x in attempts] == list(LIGHTS) and all(x["verified"] is False for x in attempts)
    assert [x["light"] for x in rest] == list(LIGHTS) and all(x["write"] for x in rest)
    if n_v1 is not None:
        assert len(r.wrig.w.store.list(B)) == n_v1
    # the v1 journal saw none of it (host ops have their own journal): no effect record, and the light restores are not receipts
    v1 = r.wrig.tmp / "journal" / "j.jsonl"
    assert not v1.exists() or not any("effect" in line for line in v1.read_text().splitlines())


def test_seed_and_spec_and_preimages_are_in_effect_intent_before_activation(erig: ERig) -> None:
    r = erig
    op = r.eng.start(PAL, LIGHTS, "ace", seed=11)
    recs = list(r.v2.journal.records())
    i_intent = next(i for i, x in enumerate(recs) if x.kind is HostKind.effect_intent)
    i_act = next(i for i, x in enumerate(recs) if x.kind is HostKind.effect_state and x.payload["state"] == "activating")
    start_put = [w for w in r.wrig.fb.v2_writes if w[0] == "PUT" and w[2] == {"action": "start"}]
    assert i_intent < i_act and start_put
    p = recs[i_intent].payload
    assert p["seed"] == 11 and p["spec"]["kind"] == "palette_cycle" and set(p["pre_images"]) == set(LIGHTS)
    r.eng.stop(op, "ace")


# ------------------------------------------------------------------ interlock + RestoreHandle
def test_interlock_refuses_direct_and_revert_while_live_then_accepts(erig: ERig) -> None:
    from hue_bridge_ui.control import DirectControl
    r = erig
    dc = DirectControl({B: r.wrig.w}, principal="ace")
    rc = dc.set_light(B, "8", bri=99)  # a receipt touching 8, made before the effect
    op = r.eng.start(CANDLE, LIGHTS, "ace")
    with pytest.raises(WriteRefused) as e:
        dc.set_light(B, "23", bri=10)
    assert e.value.code is Code.HOST_OP_ACTIVE
    with pytest.raises(WriteRefused) as e:
        dc.revert(B, rc.receipt_id)
    assert e.value.code is Code.HOST_OP_ACTIVE
    with pytest.raises(WriteRefused) as e:
        dc.set_group(B, "90", bri=10)  # group 90 holds 23
    assert e.value.code is Code.HOST_OP_ACTIVE
    dc.set_light(B, "10", on=True)  # a light the effect does not drive
    r.eng.stop(op, "ace")
    dc.set_light(B, "23", bri=10)


def test_restore_handle_refused_while_running_and_after_release(erig: ERig) -> None:
    r = erig
    op = r.eng.start(CANDLE, LIGHTS, "ace")
    from hue_bridge_ui.writer.restore import mint
    h = mint(r.wrig.w, op, LIGHTS, allowed=lambda: r.v2.store.op(op)["state"] in ("stopping", "reconciling"))
    with pytest.raises(WriteRefused) as e:
        h.write("8", {"on": True, "bri": 1})
    assert e.value.code is Code.HOST_OP_ACTIVE
    with pytest.raises(WriteRefused) as e:  # the batch the engine's restore uses: same window
        h.write_many({"8": {"on": True, "bri": 1}})
    assert e.value.code is Code.HOST_OP_ACTIVE
    with pytest.raises(WriteRefused):
        h.write("10", {"on": True})  # not the op's light
    with pytest.raises(WriteRefused):
        h.write("8", {"name": "x"})  # not a light_signature key
    r.eng.stop(op, "ace")
    h.release()
    with pytest.raises(WriteRefused) as e:
        h.write("8", {"on": True})
    assert e.value.code is Code.HOST_OP_ACTIVE


def test_web_cannot_import_the_restore_capability_or_construct_a_transport() -> None:
    import subprocess
    import sys
    from tests._fixtures import REPO
    out = subprocess.run([str(Path(sys.executable).parent / "lint-imports")], cwd=REPO, capture_output=True, text=True)
    assert out.returncode == 0, out.stdout[-2000:]
    assert "web never reaches the stream engine or the restore capability" in out.stdout


def test_only_stream_constructs_a_dtls_transport() -> None:
    import ast
    from tests._fixtures import REPO
    hits = []
    for p in (REPO / "hue_bridge_ui").rglob("*.py"):
        if p.parent.name == "stream":  # the stream package is the sole DTLS owner
            continue
        for n in ast.walk(ast.parse(p.read_text(encoding="utf-8"))):
            if isinstance(n, ast.Name) and n.id == "DtlsStream" or isinstance(n, ast.Attribute) and n.attr == "DtlsStream":
                hits.append(str(p))
            if isinstance(n, ast.ImportFrom) and (n.module or "").startswith("mbedtls"):
                hits.append(str(p))
            if isinstance(n, ast.Import) and any(a.name.startswith("mbedtls") for a in n.names):
                hits.append(str(p))
    assert hits == []


def test_fault_transport_never_ships_in_the_image() -> None:
    # the image copies only `hue_bridge_ui/` (+ one fixture dir); the fault transport and the kill hook live in tests/
    from tests._fixtures import REPO
    copies = [ln.split()[1] for ln in (REPO / "Dockerfile").read_text().splitlines() if ln.startswith("COPY ")]
    assert all(c in ("pyproject.toml", "hue_bridge_ui", "tests/fixtures/house-a") for c in copies), copies
    assert (REPO / "tests" / "stream" / "faulty_transport.py").exists()
    assert not any("faulty" in p.name for p in (REPO / "hue_bridge_ui").rglob("*.py"))
    assert not any("HUE_BRIDGE_UI_TEST_KILL_AT" in p.read_text(encoding="utf-8") for p in (REPO / "hue_bridge_ui").rglob("*.py"))


# ------------------------------------------------------------------ start refusals
def test_start_refused_while_another_configuration_streams(erig: ERig) -> None:
    r = erig
    r.wrig.fb.v2_configs["x"] = {"id": "x", "status": "active", "metadata": {"name": "Sync Box"},
                                 "active_streamer": {"rid": "other", "rtype": "auth_v1"}, "channels": []}
    with pytest.raises(WriteRefused) as e:
        r.eng.start(CANDLE, LIGHTS, "ace")
    assert e.value.code is Code.SLOT_BUSY and "Sync Box" in e.value.detail
    assert not [w for w in r.wrig.fb.v2_writes if w[0] in ("PUT", "POST")]  # 0 writes
    assert r.v2.store.open_ops() == []


def test_one_streamed_effect_per_bridge(erig: ERig) -> None:
    r = erig
    op = r.eng.start(CANDLE, ("8",), "ace")
    with pytest.raises(WriteRefused) as e:
        r.eng.start(CANDLE, ("23",), "ace")
    assert e.value.code is Code.SLOT_BUSY
    r.eng.stop(op, "ace")


def test_non_streamable_light_refused(erig: ERig) -> None:
    with pytest.raises(WriteRefused):
        erig.eng.start(CANDLE, ("8", "1"), "ace")  # Middle 1: not stream-capable
    assert erig.v2.store.open_ops() == []


def test_effects_bridges_fail_closed(erig: ERig, tmp_path: Path) -> None:
    r = erig
    r.wrig.w.allowlist = Allowlist(frozenset({B}), frozenset({B}), frozenset())  # type: ignore[misc]
    with pytest.raises(WriteRefused) as e:
        r.eng.start(CANDLE, LIGHTS, "ace")
    assert e.value.reason == "allowlist_empty"


def test_existing_ours_configuration_is_reused(erig: ERig) -> None:
    r = erig
    r.eng.stop(r.eng.start(CANDLE, LIGHTS, "ace"), "ace")
    r.eng.stop(r.eng.start(PAL, LIGHTS, "ace"), "ace")
    assert len(r.wrig.fb.v2_configs) == 1
    assert len([w for w in r.wrig.fb.v2_writes if w[0] == "POST"]) == 1


def test_fifth_light_set_deletes_the_oldest_unused_ours_configuration(erig: ERig) -> None:
    r = erig
    sets = [("8",), ("23",), ("24",), ("8", "23"), ("8", "24")]
    for ls in sets:
        r.eng.stop(r.eng.start(CANDLE, ls, "ace"), "ace")
    assert len(r.wrig.fb.v2_configs) == 4  # at most 4 per bridge
    assert len([w for w in r.wrig.fb.v2_writes if w[0] == "DELETE"]) == 1
    left = {tuple(sorted(r.eng.channel_map(c, r.eng._ent_by_light()).values())) for c in r.wrig.fb.v2_configs.values()}
    assert ("8",) not in left  # the oldest went


# ------------------------------------------------------------------ supervisor
def test_preempted_no_reconnect_no_restore(erig: ERig) -> None:
    r = erig
    op = r.eng.start(CANDLE, LIGHTS, "ace")
    _wait(lambda: len(r.hub.packets) > 5)
    writes_before = len(r.wrig.fb.v2_writes)
    light_puts_before = len([w for w in r.wrig.fb.writes if "/lights/" in w[1]]) if hasattr(r.wrig.fb, "writes") else 0
    cfg = _cfg(r)
    cfg["active_streamer"] = {"rid": "a-sync-box", "rtype": "auth_v1"}  # someone else now streams on our config
    _wait(lambda: r.v2.store.op(op)["state"] == "closed")
    doc = r.v2.store.op(op)
    assert doc["close_reason"] == "preempted" and set(doc["restore"].values()) == {"preempted_not_restored"}
    assert len(r.wrig.fb.v2_writes) == writes_before and r.hub.connects == 1
    if hasattr(r.wrig.fb, "writes"):
        assert len([w for w in r.wrig.fb.writes if "/lights/" in w[1]]) == light_puts_before
    assert "effect_preempted" in r.notes
    n = len(r.hub.packets)
    time.sleep(0.1)
    assert len(r.hub.packets) == n  # 0 datagrams afterwards


def test_reconnect_succeeds_on_attempt_2(erig: ERig) -> None:
    r = erig
    op = r.eng.start(CANDLE, LIGHTS, "ace")
    _wait(lambda: len(r.hub.packets) > 5)
    r.hub.refuse_handshake = 1
    _cfg(r)["status"] = "inactive"  # bridge timed the stream out (T_bridge)
    _cfg(r).pop("active_streamer", None)
    # ONE read: two reads can see `running` (before the reconnect) then `reconnects == 1` (after `reconnecting`)
    _wait(lambda: (lambda d: d["state"] == "running" and d["reconnects"] == 1)(r.v2.store.op(op)))
    assert r.hub.connects == 3  # start + refused + ok
    assert _cfg(r)["status"] == "active"
    n = len(r.hub.packets)
    _wait(lambda: len(r.hub.packets) > n + 5)  # frames resume
    r.eng.stop(op, "ace")


def test_blackhole_shorter_than_t_bridge_no_reconnect(erig: ERig) -> None:
    """Sends fail while the bridge still holds ours active -> frames dropped, 0 reconnects, frames resume."""
    r = erig
    op = r.eng.start(CANDLE, LIGHTS, "ace")
    _wait(lambda: len(r.hub.packets) > 5)
    r.hub.blackhole = True
    _wait(lambda: r.hub.dropped > 20)
    r.hub.blackhole = False
    n = len(r.hub.packets)
    _wait(lambda: len(r.hub.packets) > n + 10)
    assert r.v2.store.op(op)["reconnects"] == 0 and r.hub.connects == 1
    r.eng.stop(op, "ace")
    closed = [x.payload for x in r.v2.journal.records() if x.kind is HostKind.effect_closed]
    assert closed[-1]["send_errors"] > 20


def test_reconnect_exhausted_fails_restores_and_alerts(erig: ERig) -> None:
    r = erig
    pre = {lid: light_signature(r.light(lid)) for lid in LIGHTS}
    op = r.eng.start(CANDLE, LIGHTS, "ace")
    _wait(lambda: len(r.hub.packets) > 5)
    r.hub.refuse_handshake = 99
    _cfg(r)["status"] = "inactive"
    _cfg(r).pop("active_streamer", None)
    _wait(lambda: r.v2.store.op(op)["state"] == "closed")
    doc = r.v2.store.op(op)
    assert doc["close_reason"] == "failed" and set(doc["restore"].values()) == {"ok"} and _restored(r, pre)
    assert r.hub.connects == 1 + 3  # +1/+2/+4
    assert any(k == "effect_failed" for k, _ in r.alerts)


def test_foreign_goes_active_between_reconnect_attempts_zero_start_puts(erig: ERig) -> None:
    r = erig
    op = r.eng.start(CANDLE, LIGHTS, "ace")
    _wait(lambda: len(r.hub.packets) > 5)
    starts = len([w for w in r.wrig.fb.v2_writes if w[2] == {"action": "start"}])

    r.hub.refuse_handshake = 1
    orig = r.hub.factory

    def factory() -> Any:  # attempt 1: our start is accepted, the handshake fails, and a foreign app takes the slot
        if r.hub.connects >= 1:
            c = _cfg(r)
            c["status"] = "inactive"
            c.pop("active_streamer", None)
            r.wrig.fb.v2_configs["tv"] = {"id": "tv", "status": "active", "metadata": {"name": "TV"},
                                          "active_streamer": {"rid": "other", "rtype": "auth_v1"}, "channels": []}
        return orig()
    r.eng._factory = factory
    _cfg(r)["status"] = "inactive"
    _cfg(r).pop("active_streamer", None)
    _wait(lambda: r.v2.store.op(op)["state"] == "closed")
    # an unrelated configuration (no member is ours) is not preemption: no reconnect onto it, our lights restored,
    # closed `failed` (the lifecycle table)
    assert r.v2.store.op(op)["close_reason"] == "failed"
    assert set(r.v2.store.op(op)["restore"].values()) == {"ok"}
    assert len([w for w in r.wrig.fb.v2_writes if w[2] == {"action": "start"}]) == starts + 1  # attempt 1 only
    assert r.hub.connects == 2  # the start's handshake + attempt 1's refused one: no handshake while another app streams


def test_flapping_alert_on_third_reconnect(erig: ERig) -> None:
    r = erig
    op = r.eng.start(CANDLE, LIGHTS, "ace")
    for i in range(3):
        _wait(lambda: r.v2.store.op(op)["state"] == "running")
        _cfg(r)["status"] = "inactive"
        _cfg(r).pop("active_streamer", None)
        _wait(lambda i=i: r.v2.store.op(op)["reconnects"] == i + 1 and r.v2.store.op(op)["state"] == "running")
    assert [k for k, _ in r.alerts].count("effect_flapping") >= 1
    r.eng.stop(op, "ace")


def test_stop_during_reconnecting_cancels_and_restores(erig: ERig) -> None:
    r = erig
    pre = {lid: light_signature(r.light(lid)) for lid in LIGHTS}
    slow = r.engine()
    slow._delays = (5.0, 5.0, 5.0)
    op = slow.start(CANDLE, LIGHTS, "ace")
    r.hub.refuse_handshake = 99
    _cfg(r)["status"] = "inactive"
    _cfg(r).pop("active_streamer", None)
    _wait(lambda: r.v2.store.op(op)["state"] == "reconnecting")
    t0 = time.monotonic()
    slow.stop(op, "system:sigterm")
    assert time.monotonic() - t0 < 2.0  # pending reconnect cancelled
    doc = r.v2.store.op(op)
    assert doc["close_reason"] == "stopped" and _restored(r, pre)


def test_membership_change_between_reconnects_fails_and_restores(erig: ERig) -> None:
    r = erig
    op = r.eng.start(CANDLE, LIGHTS, "ace")
    _wait(lambda: len(r.hub.packets) > 5)
    c = _cfg(r)
    c["channels"] = c["channels"][:2]  # confinement: the canary edited our configuration's membership
    c["status"] = "inactive"
    c.pop("active_streamer", None)
    _wait(lambda: r.v2.store.op(op)["state"] == "closed")
    assert r.v2.store.op(op)["close_reason"] == "failed"


def test_frame_watchdog_degraded(erig: ERig) -> None:
    r = erig
    import hue_bridge_ui.stream.engine as eng_mod
    slow = r.engine()
    slow._period = 1 / 10.0
    old = eng_mod.WATCHDOG_S
    eng_mod.WATCHDOG_S = 0.3
    try:
        op = slow.start(CANDLE, LIGHTS, "ace")
        _wait(lambda: any(k == "effect_degraded" for k, _ in r.alerts))
        slow.stop(op, "ace")
    finally:
        eng_mod.WATCHDOG_S = old


# ------------------------------------------------------------------ the reconciler, per crash boundary
BOUNDARY_OUTCOME = {
    "after_intent": "recovered",
    "start_sent": "interrupted",
    "after_start_ack": "interrupted",
    "running": "interrupted",
    "after_stop_put": "interrupted",
    "restore_1": "interrupted",
}


@pytest.mark.parametrize("boundary", list(BOUNDARY_OUTCOME))
def test_kill_at_boundary_then_reconcile(erig: ERig, boundary: str) -> None:
    r = erig
    pre = {lid: light_signature(r.light(lid)) for lid in LIGHTS}
    killed = threading.Event()

    def at(name: str) -> None:
        if name == boundary:
            killed.set()
            raise Kill(name)
    e1 = r.engine(boundary=at)
    if boundary in ("after_stop_put", "restore_1"):
        op = e1.start(CANDLE, LIGHTS, "ace")
        _wait(lambda: len(r.hub.packets) > 3)
        with pytest.raises(Kill):
            e1.stop(op, "ace")
        # a bridge that reports streamed colour shows the last frame; the deferred restore must accept it
        last = next(rec.payload["last_commanded"] for rec in r.v2.journal.records()
                    if rec.kind is HostKind.effect_state and rec.payload.get("op_id") == op
                    and rec.payload.get("state") == "stopping")
        for lid in LIGHTS[1:]:
            r.wrig.fb.dump["lights"][lid]["state"].update(last[lid])
    elif boundary == "running":
        op = e1.start(CANDLE, LIGHTS, "ace")  # the loop thread dies on its first boundary call
        _wait(killed.is_set)
        e1._runs[op].thread.join(2)  # type: ignore[union-attr]
    else:
        with pytest.raises(Kill):
            e1.start(CANDLE, LIGHTS, "ace")
        (op,) = [o["op_id"] for o in r.v2.store.open_ops()]
    e1._runs.clear()  # the process is gone: its memory with it
    # restart the product: a fresh engine on the same journal reconciles
    e2 = r.engine()
    assert e2.reconcile() == [op]
    doc = r.v2.store.op(op)
    assert doc["state"] == "closed" and doc["close_reason"] == BOUNDARY_OUTCOME[boundary]
    assert _cfg(r)["status"] == "inactive"
    if BOUNDARY_OUTCOME[boundary] == "interrupted":
        assert _restored(r, pre)
        rest = [x for x in (rec.payload for rec in r.v2.journal.records() if rec.kind is HostKind.effect_restore)
                if x["op_id"] == op]
        assert {x["light"] for x in rest} == set(LIGHTS)
        after = [x for x in rest if x["principal"] == "system:reconciler"]  # the product's reconciler did them
        assert after and all(x["principal"] in ("system:reconciler", "ace") for x in rest)
        if boundary == "restore_1":  # the light restored before the kill is not written again
            assert len([x for x in rest if x["light"] == LIGHTS[0] and x.get("phase") != "attempt"]) == 1
    else:
        assert not [w for w in r.wrig.fb.v2_writes if w[2] == {"action": "start"}]
    assert r.v2.store.open_ops() == []
    assert e2.reconcile() == []  # idempotent: a second restart does nothing


def test_reconciler_stub_mutation_goes_red(erig: ERig) -> None:
    """Mutation: a no-op reconciler leaves the op open, the lights unrestored -> the gate's checks fail."""
    r = erig
    e1 = r.engine()
    op = e1.start(CANDLE, LIGHTS, "ace")
    for lid in LIGHTS:
        r.wrig.fb.dump["lights"][lid]["state"].update({"bri": 3})
    e1._runs[op].stop_evt.set()
    e1._runs.clear()
    e2 = r.engine()
    e2.reconcile = lambda: []  # type: ignore[method-assign]
    e2.reconcile()
    assert r.v2.store.open_ops() != []  # the gate's "open ops 0" would be red


def test_deferred_restore_skipped_when_light_changed_since(erig: ERig) -> None:
    r = erig
    e1 = r.engine()
    op = e1.start(CANDLE, LIGHTS, "ace")
    e1._runs[op].stop_evt.set()
    e1._runs[op].thread.join(2)  # type: ignore[union-attr]
    e1._runs.clear()
    r.wrig.fb.dump["lights"]["23"]["state"].update({"bri": 17, "on": True, "colormode": "ct", "ct": 222})  # Sam did
    e2 = r.engine()
    e2.reconcile()
    doc = r.v2.store.op(op)
    assert doc["restore"]["23"] == "skipped_stale" and r.light("23")["bri"] == 17


# ------------------------------------------------------------------ host journal invariants
def test_closed_is_never_published_before_effect_closed_is_durable(erig: ERig, monkeypatch: pytest.MonkeyPatch) -> None:
    """If the effect_closed append fails, nothing reads the op as closed: not the projection, not the engine (the
    op stays in `_runs`, still owned), and a restart's reconciler closes it."""
    r = erig
    op = r.eng.start(CANDLE, LIGHTS, "ace")
    real = r.v2.journal.append

    def append(kind: HostKind, payload: Any) -> Any:
        if kind is HostKind.effect_closed:
            raise OSError("ENOSPC")
        return real(kind, payload)
    monkeypatch.setattr(r.v2.journal, "append", append)
    with pytest.raises(OSError):
        r.eng.stop(op, "ace")
    assert r.v2.store.op(op)["state"] != "closed"
    assert op in r.eng._runs and r.eng._runs[op].state != "closed"
    monkeypatch.undo()
    r.eng._runs.clear()
    assert r.engine().reconcile() == [op] and r.v2.store.op(op)["state"] == "closed"


# ------------------------------------------------------------------ frame errors and restore (red first)
def test_stop_after_a_foreign_takeover_sends_no_stop_and_restores_nothing(erig: ERig) -> None:
    """Another app took our configuration before the supervisor saw it; stop() must not PUT stop on
    its stream nor write our pre-images over its lights: closed `preempted`."""
    r = erig
    slow = r.engine()
    slow._supervise_s = 3600.0
    op = slow.start(CANDLE, LIGHTS, "ace")
    _cfg(r)["active_streamer"] = {"rid": "a-sync-box", "rtype": "auth_v1"}
    n_v2 = len(r.wrig.fb.v2_writes)
    for lid in LIGHTS:
        r.wrig.fb.dump["lights"][lid]["state"].update({"on": True, "bri": 5})
    slow.stop(op, "ace")
    doc = r.v2.store.op(op)
    assert doc["close_reason"] == "preempted" and len(r.wrig.fb.v2_writes) == n_v2
    assert all(r.light(lid)["bri"] == 5 for lid in LIGHTS)


def test_reconcile_with_a_foreign_stream_active_restores_nothing(erig: ERig) -> None:
    """Startup finds another app streaming: no stop PUT, no restore, closed `preempted`."""
    r = erig
    e1 = r.engine()
    op = e1.start(CANDLE, LIGHTS, "ace")
    e1._runs[op].stop_evt.set()
    e1._runs[op].thread.join(2)  # type: ignore[union-attr]
    e1._runs.clear()
    _cfg(r)["active_streamer"] = {"rid": "a-sync-box", "rtype": "auth_v1"}
    for lid in LIGHTS:
        r.wrig.fb.dump["lights"][lid]["state"].update({"on": True, "bri": 5})
    n_v2 = len(r.wrig.fb.v2_writes)
    assert r.engine().reconcile() == [op]
    assert r.v2.store.op(op)["close_reason"] == "preempted" and len(r.wrig.fb.v2_writes) == n_v2
    assert all(r.light(lid)["bri"] == 5 for lid in LIGHTS)


@pytest.mark.parametrize("seed", [2**63, -(2**63) - 1])
def test_seed_outside_the_renderer_range_is_refused_before_intent(erig: ERig, seed: int) -> None:
    """The candle renderer packs the seed as a signed 64-bit int."""
    r = erig
    with pytest.raises(WriteRefused) as e:
        r.eng.start(CANDLE, LIGHTS, "ace", seed=seed)
    assert e.value.code is Code.SHAPE and r.v2.store.open_ops() == []
    assert not [rec for rec in r.v2.journal.records() if rec.kind is HostKind.effect_intent]


def test_a_renderer_crash_fails_and_restores_instead_of_leaving_a_running_op(erig: ERig,
                                                                           monkeypatch: pytest.MonkeyPatch) -> None:
    """Any frame error ends the loop as `failed` + restore, never an orphan."""
    import hue_bridge_ui.stream.engine as em
    r = erig
    pre = {lid: light_signature(r.light(lid)) for lid in LIGHTS}
    monkeypatch.setattr(em, "frame", lambda *a, **k: (_ for _ in ()).throw(ValueError("boom")))
    op = r.eng.start(CANDLE, LIGHTS, "ace")
    _wait(lambda: r.v2.store.op(op)["state"] == "closed")
    assert r.v2.store.op(op)["close_reason"] == "failed" and _restored(r, pre)


def test_reconnect_that_outlives_stop_never_reactivates(erig: ERig, monkeypatch: pytest.MonkeyPatch) -> None:
    """A reconnect whose config read outlasts stop()'s join must not send
    start, install a transport or journal `running` after the op closed; the journal stays replayable."""
    r = erig
    eng = r.engine()
    gate, entered = threading.Event(), threading.Event()
    op = eng.start(CANDLE, LIGHTS, "ace")
    _wait(lambda: len(r.hub.packets) > 3)
    real = eng._ent_by_light

    def slow_ent() -> dict[str, str]:
        if threading.current_thread() is eng._runs[op].thread:
            entered.set()
            gate.wait(10)
        return real()
    monkeypatch.setattr(eng, "_ent_by_light", slow_ent)
    _cfg(r)["status"] = "inactive"
    _cfg(r).pop("active_streamer", None)
    assert entered.wait(5)
    import hue_bridge_ui.stream.engine as em
    th = eng._runs[op].thread
    monkeypatch.setattr(em.threading.Thread, "join", lambda self, timeout=None: None)  # the join times out
    eng.stop(op, "ace")
    assert r.v2.store.op(op)["state"] == "closed"
    starts = len([w for w in r.wrig.fb.v2_writes if w[2] == {"action": "start"}])
    gate.set()
    monkeypatch.undo()
    th.join(5)  # type: ignore[union-attr]
    assert len([w for w in r.wrig.fb.v2_writes if w[2] == {"action": "start"}]) == starts
    assert _cfg(r)["status"] == "inactive" and r.v2.store.op(op)["state"] == "closed"
    r.v2.store.roll_forward(r.v2.journal)  # every journaled record is a valid transition


def test_start_locks_run_before_publishing_it_to_concurrent_stop(erig: ERig) -> None:
    eng = erig.eng
    held: list[bool] = []

    class Published(dict):
        def __setitem__(self, key: str, run: Any) -> None:
            super().__setitem__(key, run)
            def stop_contender() -> None:
                got = run.lock.acquire(blocking=False)
                held.append(not got)
                if got:
                    run.lock.release()
            t = threading.Thread(target=stop_contender)
            t.start()
            t.join(2)
            assert not t.is_alive()
    eng._runs = Published()
    op = eng.start(CANDLE, LIGHTS, "ace")
    try:
        assert held == [True], "stop can acquire published run.lock before start while start holds writer.lock"
    finally:
        eng.stop(op, "ace")


def test_stop_during_activation_waits_for_it_and_closes_cleanly(erig: ERig) -> None:
    """Stop_all while start() is between connect and `running` must not let `running` land after
    `effect_closed`."""
    r = erig
    gate, at = threading.Event(), threading.Event()

    def boundary(name: str) -> None:
        if name == "after_start_ack":
            at.set()
            gate.wait(10)
    eng = r.engine(boundary=boundary)
    out: list[str] = []
    t = threading.Thread(target=lambda: out.append(eng.start(CANDLE, LIGHTS, "ace")))
    t.start()
    assert at.wait(5)
    s = threading.Thread(target=lambda: eng.stop_all("system:sigterm"))
    s.start()
    time.sleep(0.2)
    gate.set()
    t.join(10)
    s.join(10)
    (op,) = out
    _wait(lambda: r.v2.store.op(op)["state"] == "closed")
    r.v2.store.roll_forward(r.v2.journal)
    states = [rec.payload.get("state") for rec in r.v2.journal.records()
              if rec.kind is HostKind.effect_state and rec.payload.get("op_id") == op]
    i_stop = states.index("stopping")
    assert "running" not in states[i_stop:] and _cfg(r)["status"] == "inactive"


def test_pre_images_are_captured_under_the_writer_lock(erig: ERig, monkeypatch: pytest.MonkeyPatch) -> None:
    """A direct write that already passed the interlock (holding the writer lock) and has not sent yet
    must land BEFORE the pre-image read, never after it: stop then restores the direct write's value. Reproduced by
    a writer execution paused between its checks and its send while start() reads the pre-images."""
    r = erig
    from hue_bridge_ui.control import DirectControl
    dc = DirectControl({B: r.wrig.w}, principal="ace")
    r.eng.stop(r.eng.start(CANDLE, LIGHTS, "ace"), "ace")  # the configuration exists: start() makes no v2 create
    paused, go = threading.Event(), threading.Event()
    sess = r.wrig.w._session
    real_send = sess.send

    def send(method: str, path: str, body: Any = None) -> Any:
        if path.startswith("/lights/23/") and not paused.is_set():
            paused.set()
            go.wait(5)  # checks passed, lock held, the PUT not yet on the wire
        return real_send(method, path, body)
    monkeypatch.setattr(sess, "send", send)
    t = threading.Thread(target=lambda: dc.set_light(B, "23", bri=17))
    t.start()
    assert paused.wait(5)
    out: list[str] = []
    s = threading.Thread(target=lambda: out.append(r.eng.start(CANDLE, LIGHTS, "ace")))
    s.start()
    time.sleep(0.5)  # start() reads its pre-images here if it does not wait for the writer
    go.set()
    t.join(5)
    s.join(10)
    r.eng.stop(out[0], "ace")
    assert r.light("23")["bri"] == 17

def test_reconcile_keeps_the_original_cessation_time(erig: ERig) -> None:
    """A reconciler that died after journaling `reconciling` must not refresh the staleness window."""
    r = erig
    clock = [1000.0]
    e1 = r.engine()
    e1._now = lambda: clock[0]
    op = e1.start(CANDLE, LIGHTS, "ace")
    e1._runs[op].stop_evt.set()
    e1._runs[op].thread.join(2)  # type: ignore[union-attr]
    e1._runs.clear()
    clock[0] += 901.0  # > 15 min since the op last ran
    e2 = r.engine()
    e2._now = lambda: clock[0]
    e2._state(op, "reconciling")  # ... and that reconciler died here (lights still read their pre-images)
    clock[0] += 1.0
    e3 = r.engine()
    e3._now = lambda: clock[0]
    e3.reconcile()
    assert set(r.v2.store.op(op)["restore"].values()) == {"skipped_stale"}  # the window closed at t=1000+900


def test_a_long_running_effect_is_restorable_right_after_a_crash(erig: ERig, monkeypatch: pytest.MonkeyPatch) -> None:
    """The clock half: a healthy op that ran 20 min then died is judged from when it
    last streamed (the checkpoint), not from its `running` record: a light still at our last frame is restored."""
    import hue_bridge_ui.stream.engine as em
    monkeypatch.setattr(em, "CHECKPOINT_S", 0.02)
    r = erig
    pre = {lid: light_signature(r.light(lid)) for lid in LIGHTS}
    clock = [1000.0]
    e1 = r.engine()
    e1._now = lambda: clock[0]
    op = e1.start(CANDLE, LIGHTS, "ace")
    _wait(lambda: len(r.hub.packets) > 3)
    clock[0] += 1200.0  # 20 min of streaming
    time.sleep(0.2)  # checkpoints at the new time
    last = dict(e1._runs[op].last_frame)
    e1._runs[op].stop_evt.set()
    e1._runs[op].thread.join(2)  # type: ignore[union-attr]
    e1._runs.clear()  # kill -9
    st = r.v2.store.op(op)
    assert st["state"] == "running"
    clock[0] += 5.0
    e2 = r.engine()
    e2._now = lambda: clock[0]
    e2.reconcile()
    assert set(r.v2.store.op(op)["restore"].values()) <= {"ok"} and _restored(r, pre), last


def test_reconcile_restores_a_light_the_bridge_left_at_our_last_frame(erig: ERig) -> None:
    """SIGKILL while running (no `last_commanded` journaled), the bridge commits the last frame
    into REST; the reconciler recognises it from the op's spec and restores. A light changed to anything else
    since stays as it is (skipped_stale)."""
    r = erig
    pre = {lid: light_signature(r.light(lid)) for lid in LIGHTS}
    e1 = r.engine()
    op = e1.start(PAL, LIGHTS, "ace", seed=4)
    _wait(lambda: len(r.hub.packets) > 3)
    run = e1._runs[op]
    run.stop_evt.set()
    run.thread.join(2)  # type: ignore[union-attr]
    last = dict(run.last_frame)
    e1._runs.clear()  # kill -9: no stopping record
    for lid in ("8", "23"):
        x, y, b = last[lid]
        r.wrig.fb.dump["lights"][lid]["state"].update({"on": True, "colormode": "xy", "xy": [round(x, 4), round(y, 4)],
                                                       "bri": round(b)})
    r.wrig.fb.dump["lights"]["24"]["state"].update({"on": True, "colormode": "ct", "ct": 222, "bri": 17})  # Sam did
    r.engine().reconcile()
    res = r.v2.store.op(op)["restore"]
    assert res == {"8": "ok", "23": "ok", "24": "skipped_stale"}
    assert light_signature(r.light("8")) == pre["8"] and light_signature(r.light("23")) == pre["23"]
    assert r.light("24")["bri"] == 17


def test_activation_failure_after_a_foreign_takeover_stops_and_restores_nothing(erig: ERig) -> None:
    """The start PUT is acked, another app takes our configuration, our handshake fails: the
    cleanup must not PUT stop on its stream nor write our pre-images over its lights."""
    r = erig
    r.eng.stop(r.eng.start(CANDLE, LIGHTS, "ace"), "ace")  # the configuration exists
    orig = r.hub.factory

    def factory() -> Any:
        _cfg(r)["active_streamer"] = {"rid": "a-sync-box", "rtype": "auth_v1"}
        for lid in LIGHTS:
            r.wrig.fb.dump["lights"][lid]["state"].update({"on": True, "bri": 5})
        r.hub.refuse_handshake = 1
        return orig()
    r.eng._factory = factory
    n_v2 = len(r.wrig.fb.v2_writes)
    with pytest.raises(WriteRefused):
        r.eng.start(CANDLE, LIGHTS, "ace")
    ops = [rec.payload["op_id"] for rec in r.v2.journal.records() if rec.kind is HostKind.effect_intent]
    assert r.v2.store.op(ops[-1])["close_reason"] == "preempted"
    assert len([w for w in r.wrig.fb.v2_writes[n_v2:] if w[2] == {"action": "stop"}]) == 0
    assert all(r.light(lid)["bri"] == 5 for lid in LIGHTS)
    assert r.v2.store.open_ops() == []
    r.v2.store.roll_forward(r.v2.journal)


# ------------------------------------------------------------------ configuration edits and preemption (red first)
def _remap_channel0_to_23(r: ERig) -> None:
    """Channel 0 (light 8) now addresses light 23: same configuration, same tag, same streamer."""
    ent = r.eng._ent_by_light()
    _cfg(r)["channels"][0]["members"] = [{"service": {"rid": ent["23"], "rtype": "entertainment"}, "index": 0}]


def _light_puts(r: ERig) -> int:
    return len([w for w in r.wrig.fb.writes if "/lights/" in w[1]])


def test_reconnect_on_ours_running_revalidates_the_channel_map(erig: ERig) -> None:
    """Attempt 1 is acked (ours active) but its handshake fails; the channel map changes; attempt 2
    sees `ours_running` and must still compare the live map with the pinned one: no handshake, closed `failed`."""
    r = erig
    op = r.eng.start(CANDLE, LIGHTS, "ace")
    _wait(lambda: len(r.hub.packets) > 5)
    orig = r.hub.factory

    def factory() -> Any:
        if r.hub.connects == 1:  # attempt 1: start acked, the handshake fails, then the map changes
            r.hub.refuse_handshake = 1
            _remap_channel0_to_23(r)
        return orig()
    r.eng._factory = factory
    _cfg(r)["status"] = "inactive"
    _cfg(r).pop("active_streamer", None)
    _wait(lambda: r.v2.store.op(op)["state"] == "closed", 30.0)  # three attempts' reads on a loaded runner
    assert r.v2.store.op(op)["close_reason"] == "failed"
    assert r.hub.connects == 2  # the start's + attempt 1's refused one; none onto the remapped channels


def test_start_revalidates_the_channel_map_after_activation(erig: ERig) -> None:
    """The configuration is edited between `effect_intent` and the start PUT; the acked
    configuration's map differs from the pinned one -> no handshake, no frame, closed `failed`."""
    r = erig
    r.eng.stop(r.eng.start(CANDLE, LIGHTS, "ace"), "ace")  # the configuration exists
    connects = r.hub.connects

    def at(name: str) -> None:
        if name == "after_intent":
            _remap_channel0_to_23(r)
    eng = r.engine(boundary=at)
    with pytest.raises(WriteRefused):
        eng.start(CANDLE, LIGHTS, "ace")
    ops = [rec.payload["op_id"] for rec in r.v2.journal.records() if rec.kind is HostKind.effect_intent]
    assert r.v2.store.op(ops[-1])["close_reason"] == "failed" and r.hub.connects == connects
    assert _cfg(r)["status"] == "inactive"


def test_stop_honours_a_takeover_seen_only_at_write_time(erig: ERig, monkeypatch: pytest.MonkeyPatch) -> None:
    """Another app takes our configuration right after stop's ownership read; the stop PUT must not
    stop its stream, and our pre-images are not written over its lights: closed `preempted`."""
    r = erig
    slow = r.engine()
    slow._supervise_s = 3600.0
    op = slow.start(CANDLE, LIGHTS, "ace")
    slow._runs[op].stop_evt.set()
    slow._runs[op].thread.join(2)  # type: ignore[union-attr]
    real = slow._configs
    n = [0]

    def configs() -> list[dict[str, Any]]:
        out = real()
        n[0] += 1
        if n[0] == 1:  # right after stop's first read: the takeover
            _cfg(r)["active_streamer"] = {"rid": "a-sync-box", "rtype": "auth_v1"}
            for lid in LIGHTS:
                r.wrig.fb.dump["lights"][lid]["state"].update({"on": True, "bri": 5})
        return out
    monkeypatch.setattr(slow, "_configs", configs)
    n_v2, n_l = len(r.wrig.fb.v2_writes), _light_puts(r)
    slow.stop(op, "ace")
    assert r.v2.store.op(op)["close_reason"] == "preempted"
    assert not [w for w in r.wrig.fb.v2_writes[n_v2:] if w[2] == {"action": "stop"}]
    assert _cfg(r)["status"] == "active" and _light_puts(r) == n_l
    assert all(r.light(lid)["bri"] == 5 for lid in LIGHTS)
    r.v2.store.roll_forward(r.v2.journal)


def test_resumed_stop_after_a_foreign_takeover_restores_nothing(erig: ERig, monkeypatch: pytest.MonkeyPatch) -> None:
    """A stop that failed mid-restore leaves the op `stopping`; another app takes the
    configuration; the retried stop must not PUT stop nor restore."""
    from hue_bridge_ui.bridge.client import BridgeError
    r = erig
    op = r.eng.start(CANDLE, LIGHTS, "ace")
    real = r.eng._light
    fail = [True]

    def light(lid: str) -> dict[str, Any]:
        if fail[0]:
            raise BridgeError("transient")
        return real(lid)
    monkeypatch.setattr(r.eng, "_light", light)
    with pytest.raises(BridgeError):
        r.eng.stop(op, "ace")
    assert r.eng._runs[op].state == "stopping"
    fail[0] = False
    _cfg(r).update({"status": "active", "active_streamer": {"rid": "a-sync-box", "rtype": "auth_v1"}})
    for lid in LIGHTS:
        r.wrig.fb.dump["lights"][lid]["state"].update({"on": True, "bri": 5})
    n_v2, n_l = len(r.wrig.fb.v2_writes), _light_puts(r)
    r.eng.stop(op, "ace")
    assert r.v2.store.op(op)["close_reason"] == "preempted"
    assert not [w for w in r.wrig.fb.v2_writes[n_v2:] if w[2] == {"action": "stop"}] and _light_puts(r) == n_l
    assert all(r.light(lid)["bri"] == 5 for lid in LIGHTS)
    r.v2.store.roll_forward(r.v2.journal)


def test_stop_after_a_partly_journaled_preemption_publishes_no_backward_transition(
        erig: ERig, monkeypatch: pytest.MonkeyPatch) -> None:
    """`preempted` is durable, its close record failed (ENOSPC); a later stop completes the op
    without journaling `preempted -> stopping` and without a restore write, and the journal still replays."""
    r = erig
    slow = r.engine()
    slow._supervise_s = 3600.0
    op = slow.start(CANDLE, LIGHTS, "ace")
    run = slow._runs[op]
    run.stop_evt.set()
    run.thread.join(2)  # type: ignore[union-attr]
    real = r.v2.journal.append

    def append(kind: HostKind, payload: Any) -> Any:
        if kind is HostKind.effect_closed:
            raise OSError("ENOSPC")
        return real(kind, payload)
    monkeypatch.setattr(r.v2.journal, "append", append)
    with pytest.raises(OSError):
        slow._preempted(run)
    monkeypatch.undo()
    assert r.v2.store.op(op)["state"] == "preempted" and run.state == "preempted"
    n_l = _light_puts(r)
    slow.stop(op, "ace")
    doc = r.v2.store.op(op)
    assert doc["state"] == "closed" and doc["close_reason"] == "preempted" and _light_puts(r) == n_l
    states = [rec.payload.get("state") for rec in r.v2.journal.records()
              if rec.kind is HostKind.effect_state and rec.payload.get("op_id") == op]
    assert states[-1] == "preempted"
    r.v2.store.roll_forward(r.v2.journal)


# ------------------------------------------------------------------ the lifecycle table on the engine
def _stop_puts(r: ERig, since: int) -> int:
    return len([w for w in r.wrig.fb.v2_writes[since:] if w[2] == {"action": "stop"}])


def _foreign_on(r: ERig, cid: str, lights: tuple[str, ...]) -> None:
    ent = r.eng._ent_by_light()
    r.wrig.fb.v2_configs[cid] = {"id": cid, "status": "active", "metadata": {"name": "Sync Box"},
                                 "active_streamer": {"rid": "a-sync-box", "rtype": "auth_v1"},
                                 "channels": [{"channel_id": i, "members": [{"service": {"rid": ent[x],
                                                                                         "rtype": "entertainment"}}]}
                                              for i, x in enumerate(lights)]}


def _ours_off(r: ERig) -> None:
    _cfg(r)["status"] = "inactive"
    _cfg(r).pop("active_streamer", None)


@pytest.mark.parametrize("obs", ["ours_active", "ours_inactive", "foreign_streamer_on_ours", "foreign_on_our_lights",
                                 "foreign_elsewhere", "unreadable"])
def test_live_stop_obeys_the_table_for_every_observation(erig: ERig, obs: str,
                                                         monkeypatch: pytest.MonkeyPatch) -> None:
    r = erig
    pre = {lid: light_signature(r.light(lid)) for lid in LIGHTS}
    slow = r.engine()
    slow._supervise_s = 3600.0
    op = slow.start(CANDLE, LIGHTS, "ace")
    if obs == "ours_inactive":
        _ours_off(r)
    elif obs == "foreign_streamer_on_ours":
        _cfg(r)["active_streamer"] = {"rid": "a-sync-box", "rtype": "auth_v1"}
    elif obs == "foreign_on_our_lights":
        _ours_off(r)
        _foreign_on(r, "y", ("23",))
    elif obs == "foreign_elsewhere":
        _ours_off(r)
        _foreign_on(r, "x", ())
    elif obs == "unreadable":
        monkeypatch.setattr(slow, "_configs", lambda: (_ for _ in ()).throw(OSError("unreachable")))
    for lid in LIGHTS:
        r.wrig.fb.dump["lights"][lid]["state"].update({"on": True, "bri": 5})
    n_v2, n_l = len(r.wrig.fb.v2_writes), _light_puts(r)
    slow.stop(op, "ace")
    doc = r.v2.store.op(op)
    if obs == "unreadable":  # unreadable bridge: nothing written, the op stays open, a retry finishes it
        assert doc["state"] != "closed" and op in slow.retrying
        assert _stop_puts(r, n_v2) == 0 and _light_puts(r) == n_l
        assert all(r.light(lid)["bri"] == 5 for lid in LIGHTS)
        monkeypatch.undo()  # the bridge answers again
        slow.retry_pending()
        doc = r.v2.store.op(op)
        assert doc["close_reason"] == "stopped" and op not in slow.retrying
        assert set(doc["restore"].values()) == {"skipped_stale"}  # bri 5 is a newer, non-effect state
        assert all(r.light(lid)["bri"] == 5 for lid in LIGHTS)
        assert _stop_puts(r, n_v2) == 1
    elif obs in ("foreign_streamer_on_ours", "foreign_on_our_lights"):
        assert doc["close_reason"] == "preempted" and _stop_puts(r, n_v2) == 0
        assert set(doc["restore"].values()) == {"preempted_not_restored"}
        assert all(r.light(lid)["bri"] == 5 for lid in LIGHTS)
    elif obs in ("ours_inactive", "foreign_elsewhere"):  # dropped before supervision; unmatched state is debt
        assert doc["close_reason"] == "restore_failed" and _stop_puts(r, n_v2) == 0
        assert _light_puts(r) == n_l and set(doc["restore"].values()) == {"failed"}
    else:
        assert doc["close_reason"] == "stopped" and _restored(r, pre)
        assert _stop_puts(r, n_v2) == 1
    r.v2.store.roll_forward(r.v2.journal)


def _stopping(r: ERig, monkeypatch: pytest.MonkeyPatch) -> str:
    """An op left `stopping`: its stop PUT landed, its restore failed on a transient read."""
    from hue_bridge_ui.bridge.client import BridgeError
    op = r.eng.start(CANDLE, LIGHTS, "ace")
    real = r.eng._light
    fail = [True]

    def light(lid: str) -> dict[str, Any]:
        if fail[0]:
            raise BridgeError("transient")
        return real(lid)
    monkeypatch.setattr(r.eng, "_light", light)
    with pytest.raises(BridgeError):
        r.eng.stop(op, "ace")
    fail[0] = False
    assert r.eng._runs[op].state == "stopping"
    return op


def test_resumed_stop_restores_when_only_an_unrelated_configuration_streams(
        erig: ERig, monkeypatch: pytest.MonkeyPatch) -> None:
    """A resumed `stopping` op, another app streams a configuration with none of our lights:
    not preemption, our lights are restored."""
    r = erig
    pre = {lid: light_signature(r.light(lid)) for lid in LIGHTS}
    op = _stopping(r, monkeypatch)
    _ours_off(r)
    _foreign_on(r, "x", ())
    r.eng.stop(op, "ace")
    doc = r.v2.store.op(op)
    assert doc["close_reason"] == "stopped" and _restored(r, pre)
    r.v2.store.roll_forward(r.v2.journal)


def test_reconcile_treats_a_write_time_refusal_as_preemption(erig: ERig, monkeypatch: pytest.MonkeyPatch) -> None:
    """The reconciler's read says ours streams, the writer sees a foreign streamer at write time
    and refuses the stop: closed `preempted`, nothing restored over the other app's lights."""
    r = erig
    e1 = r.engine()
    op = e1.start(CANDLE, LIGHTS, "ace")
    e1._runs[op].stop_evt.set()
    e1._runs[op].thread.join(2)  # type: ignore[union-attr]
    e1._runs.clear()
    me = r.wrig.fb.app_id(r.wrig.ours)
    _cfg(r)["active_streamer"] = {"rid": "a-sync-box", "rtype": "auth_v1"}  # the bridge: taken over
    r.wrig.fb.dump["lights"]["8"]["state"].update({"on": True, "colormode": "xy", "xy": [0.52, 0.41], "bri": 150})
    e2 = r.engine()
    real = e2._configs

    def stale() -> list[dict[str, Any]]:  # the reconciler's own read is from just before the takeover
        out = real()
        for c in out:
            if c["id"] == _cfg(r)["id"]:
                c["active_streamer"] = {"rid": me, "rtype": "auth_v1"}
        return out
    monkeypatch.setattr(e2, "_configs", stale)
    n_l = _light_puts(r)
    assert e2.reconcile() == [op]
    assert r.v2.store.op(op)["close_reason"] == "preempted" and _light_puts(r) == n_l
    assert r.light("8")["bri"] == 150
    r.v2.store.roll_forward(r.v2.journal)


def _fail_close(r: ERig, monkeypatch: pytest.MonkeyPatch, *, restore_from: int | None = None) -> None:
    real = r.v2.journal.append
    n = [0]

    def append(kind: HostKind, payload: Any) -> Any:
        if kind is HostKind.effect_restore and restore_from is not None:
            n[0] += 1
            if n[0] >= restore_from:
                raise OSError("killed")
        if kind is HostKind.effect_closed:
            raise OSError("killed")
        return real(kind, payload)
    monkeypatch.setattr(r.v2.journal, "append", append)


def test_preemption_in_stopping_is_durable_before_any_per_light_record(
        erig: ERig, monkeypatch: pytest.MonkeyPatch) -> None:
    """A `stopping` op is preempted and the process dies while journaling it. What is
    durable must never be per-light `preempted_not_restored` records on a `stopping` op (the reconciler would
    restore the rest); after restart, with the takeover still on, the op closes `preempted` with no write."""
    r = erig
    op = _stopping(r, monkeypatch)
    _cfg(r).update({"status": "active", "active_streamer": {"rid": "a-sync-box", "rtype": "auth_v1"}})
    _fail_close(r, monkeypatch, restore_from=2)
    with pytest.raises(OSError):
        r.eng.stop(op, "ace")
    monkeypatch.undo()
    r.eng._runs.pop(op, None)  # the process died here
    recs = [rec.payload for rec in r.v2.journal.records()
            if rec.kind is HostKind.effect_restore and rec.payload.get("op_id") == op]
    assert not [x for x in recs if x["result"] == "preempted_not_restored"]
    n_l = _light_puts(r)
    assert r.engine().reconcile() == [op]
    assert r.v2.store.op(op)["close_reason"] == "preempted" and _light_puts(r) == n_l
    r.v2.store.roll_forward(r.v2.journal)


def test_preemption_of_a_running_op_is_persisted_before_its_close(erig: ERig,
                                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    """The `preempted` record comes first: a death before the close leaves a `preempted` op, which the restart closes
    `preempted` without restoring even once the other app has gone."""
    r = erig
    slow = r.engine()
    slow._supervise_s = 3600.0
    op = slow.start(CANDLE, LIGHTS, "ace")
    _cfg(r)["active_streamer"] = {"rid": "a-sync-box", "rtype": "auth_v1"}
    _fail_close(r, monkeypatch)
    with pytest.raises(OSError):
        slow.stop(op, "ace")
    monkeypatch.undo()
    assert r.v2.store.op(op)["state"] == "preempted"
    slow._runs.clear()
    _ours_off(r)  # the other app is gone
    assert r.engine().reconcile() == [op]
    assert r.v2.store.op(op)["close_reason"] == "preempted"
    r.v2.store.roll_forward(r.v2.journal)


def test_stop_all_verdict_names_a_durable_failed_restore_of_an_unfinished_op(
        erig: ERig, monkeypatch: pytest.MonkeyPatch) -> None:
    """Light 8's restore is journaled `failed`, the process dies before `effect_closed`; the next
    reconciler skips the recorded light and closes the op. `stop --all`'s verdict still names light 8."""
    from hue_bridge_ui.stream import engine as em
    from hue_bridge_ui.stream.service import stop_all_verdict
    r = erig
    slow = r.engine()
    slow._supervise_s = 3600.0
    op = slow.start(CANDLE, LIGHTS, "ace")
    real_mint = em.mint

    def mint(*a: Any, **k: Any) -> Any:
        h = real_mint(*a, **k)
        real_many = h.write_many

        def write_many(bodies: Any) -> Any:  # light 8's restore never lands
            out = real_many({x: b for x, b in bodies.items() if x != "8"})
            r.wrig.fb.dump["lights"]["8"]["state"].update({"bri": 3})
            return out
        h.write_many = write_many  # type: ignore[method-assign]
        return h
    monkeypatch.setattr(em, "mint", mint)
    with monkeypatch.context() as mp:
        _fail_close(r, mp)
        with pytest.raises(OSError):  # killed between the per-light records and effect_closed
            slow.stop(op, "ace")
    slow._runs.clear()  # kill -9
    bad = stop_all_verdict(r.engine())
    assert any(f"op {op} light 8" in x for x in bad), bad  # the unfinished op names it
    e2 = r.engine()  # light 8 still never restores: reconcile closes the op with an obligation
    assert e2.reconcile() == [op] and r.v2.store.op(op)["close_reason"] == "restore_failed"
    bad = stop_all_verdict(e2)
    assert any(f"op {op} light 8" in x for x in bad), bad


@pytest.mark.parametrize("boundary", ["stopping", "closed"])
def test_cleanup_retry_replays_committed_projection_before_writing(
        erig: ERig, monkeypatch: pytest.MonkeyPatch, boundary: str) -> None:
    r = erig
    op = r.eng.start(CANDLE, LIGHTS, "ace")
    real = r.v2.store.apply
    failed = False

    def apply(rec: Any) -> None:
        nonlocal failed
        target = (rec.kind is HostKind.effect_closed if boundary == "closed" else
                  rec.kind is HostKind.effect_state and rec.payload.get("state") == "stopping")
        if target and not failed:
            failed = True
            raise OSError("projection unavailable after durable append")
        real(rec)

    monkeypatch.setattr(r.v2.store, "apply", apply)
    with pytest.raises(OSError):
        r.eng.stop(op, "ace")
    assert op in r.eng.retrying
    writes = _light_puts(r)
    try:
        r.eng.retry_pending()
    except Exception as exc:
        r.eng._runs.pop(op, None)  # a broken journal cannot be cleaned by another mutation at teardown
        pytest.fail(f"retry corrupted durable state: {exc}")
    recs = [rec for rec in r.v2.journal.records() if rec.payload.get("op_id") == op]
    assert sum(rec.kind is HostKind.effect_state and rec.payload.get("state") == "stopping" for rec in recs) == 1
    assert sum(rec.kind is HostKind.effect_closed for rec in recs) == 1
    assert r.v2.store.op(op)["state"] == "closed" and op not in r.eng.retrying
    if boundary == "closed":
        assert _light_puts(r) == writes
    r.v2.store.roll_forward(r.v2.journal)


def test_cleanup_retry_stops_before_bridge_io_when_replay_fails(erig: ERig, monkeypatch: pytest.MonkeyPatch) -> None:
    r = erig
    op = _stopping(r, monkeypatch)
    before = r.v2.journal.head
    writes = (len(r.wrig.fb.v2_writes), _light_puts(r))
    with monkeypatch.context() as mp:
        mp.setattr(r.v2.store, "roll_forward", lambda _: (_ for _ in ()).throw(OSError("projection unavailable")))
        with pytest.raises(OSError):
            r.eng.retry_pending()
    assert r.v2.journal.head == before and op in r.eng.retrying
    assert (len(r.wrig.fb.v2_writes), _light_puts(r)) == writes
    r.eng.retry_pending()


def test_skipped_stale_retry_does_not_clear_failed_restore(erig: ERig, monkeypatch: pytest.MonkeyPatch) -> None:
    from hue_bridge_ui.stream import engine as em
    from hue_bridge_ui.stream.service import ack_failed, stop_all_verdict
    r = erig
    op = r.eng.start(CANDLE, LIGHTS, "ace")
    real_mint = em.mint

    def mint(*a: Any, **k: Any) -> Any:
        h = real_mint(*a, **k)
        real_many = h.write_many

        def write_many(bodies: Any) -> Any:
            out = real_many({x: b for x, b in bodies.items() if x != "8"})
            r.wrig.fb.dump["lights"]["8"]["state"].update({"bri": 3})
            return out
        h.write_many = write_many
        return h

    with monkeypatch.context() as mp:
        mp.setattr(em, "mint", mint)
        _fail_close(r, mp)
        with pytest.raises(OSError):  # effect_closed lost: the op stays open with light 8 `failed`
            r.eng.stop(op, "ace")
    r.eng.retry_pending()  # bri 3 is stale now: skipped, never written, and the `failed` verdict survives
    assert r.light("8")["bri"] == 3
    assert r.v2.store.op(op)["restore"]["8"] == "failed"
    assert r.v2.store.op(op)["close_reason"] == "restore_failed"
    assert f"restore failed: op {op} light 8" in stop_all_verdict(r.eng)
    ack_failed(r.eng, op, "8", "operator", "manual setting retained")
    r.eng.retry_pending()
    assert stop_all_verdict(r.eng) == []


# ------------------------------------------------------------------ unreadable bridge, operator ack
def _unreadable(eng: StreamEngine, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(eng, "_configs", lambda: (_ for _ in ()).throw(OSError("unreachable")))


def test_unreadable_retries_and_pages_once_after_three_reads_over_sixty_seconds(
        erig: ERig, monkeypatch: pytest.MonkeyPatch) -> None:
    """An unreadable bridge leaves the op open with nothing written; each retry that still cannot read counts.
    3+ consecutive unreadable reads spanning >= 60 s page ONCE (`effect_retry_unreadable`); the op stays open until a
    read succeeds, which finishes it and clears the count."""
    r = erig
    pre = {lid: light_signature(r.light(lid)) for lid in LIGHTS}
    slow = r.engine()
    slow._supervise_s = 3600.0
    op = slow.start(CANDLE, LIGHTS, "ace")
    clock = [1000.0]
    slow._mono = lambda: clock[0]
    _unreadable(slow, monkeypatch)
    n_l = _light_puts(r)
    slow.stop(op, "ace")                      # read 1 at t=0
    for t in (30.0, 40.0):                    # reads 2, 3: three reads, but only 40 s
        clock[0] = 1000.0 + t
        slow.retry_pending()
    assert [k for k, _ in r.alerts if k == "effect_retry_unreadable"] == []
    for t in (61.0, 90.0):                    # 61 s: page; 90 s: already paged
        clock[0] = 1000.0 + t
        slow.retry_pending()
    assert [k for k, _ in r.alerts if k == "effect_retry_unreadable"] == ["effect_retry_unreadable"]
    assert r.v2.store.op(op)["state"] != "closed" and _light_puts(r) == n_l
    assert len(slow.retrying[op]) == 5
    monkeypatch.undo()
    slow.retry_pending()
    assert r.v2.store.op(op)["close_reason"] == "stopped" and _restored(r, pre) and op not in slow.retrying
    r.v2.store.roll_forward(r.v2.journal)


def test_reconcile_on_an_unreadable_bridge_leaves_the_op_open_then_retries(
        erig: ERig, monkeypatch: pytest.MonkeyPatch) -> None:
    """Unreadable bridge on the reconciler: an open op found at startup with the bridge unreadable is not touched, and is closed
    by a later retry once the bridge answers."""
    r = erig
    e1 = r.engine()
    op = e1.start(CANDLE, LIGHTS, "ace")
    e1._runs[op].stop_evt.set()
    e1._runs[op].thread.join(2)  # type: ignore[union-attr]
    e1._runs.clear()  # kill -9
    e2 = r.engine()
    _unreadable(e2, monkeypatch)
    n_v2, n_l = len(r.wrig.fb.v2_writes), _light_puts(r)
    assert e2.reconcile() == []
    assert r.v2.store.op(op)["state"] != "closed" and op in e2.retrying
    assert _stop_puts(r, n_v2) == 0 and _light_puts(r) == n_l
    monkeypatch.undo()
    e2.retry_pending()
    assert r.v2.store.op(op)["close_reason"] == "interrupted" and op not in e2.retrying
    r.v2.store.roll_forward(r.v2.journal)


def test_stop_judges_a_foreign_streamer_on_ours_even_when_the_light_map_read_fails(
        erig: ERig, monkeypatch: pytest.MonkeyPatch) -> None:
    """Our configuration is held by another app and the light->entertainment lookup fails. The
    configuration read alone proves preemption: closed `preempted`, no stop PUT, nothing restored."""
    r = erig
    slow = r.engine()
    slow._supervise_s = 3600.0
    op = slow.start(CANDLE, LIGHTS, "ace")
    _cfg(r)["active_streamer"] = {"rid": "a-sync-box", "rtype": "auth_v1"}
    for lid in LIGHTS:
        r.wrig.fb.dump["lights"][lid]["state"].update({"on": True, "bri": 5})
    monkeypatch.setattr(slow, "_ent_by_light", lambda: (_ for _ in ()).throw(OSError("v2 light read failed")))
    # ... and the guarded stop PUT fails on transport, so the write-time refusal cannot rescue it (the original repro)
    monkeypatch.setattr(slow, "_action", lambda *a, **k: (_ for _ in ()).throw(OSError("transport")))
    n_v2, n_l = len(r.wrig.fb.v2_writes), _light_puts(r)
    slow.stop(op, "ace")
    doc = r.v2.store.op(op)
    assert doc["close_reason"] == "preempted" and _stop_puts(r, n_v2) == 0 and _light_puts(r) == n_l
    assert all(r.light(lid)["bri"] == 5 for lid in LIGHTS)
    r.v2.store.roll_forward(r.v2.journal)


def test_supervisor_preemption_is_decided_on_the_read_that_saw_it(erig: ERig, monkeypatch: pytest.MonkeyPatch) -> None:
    """The supervisor's read shows another app on our configuration; by the time the loop ends the
    other app has gone. The op is decided on the supervisor's read (ONE observation): `preempted`, nothing restored,
    and no second configuration read is taken for the decision."""
    r = erig
    op = r.eng.start(CANDLE, LIGHTS, "ace")
    for lid in LIGHTS:
        r.wrig.fb.dump["lights"][lid]["state"].update({"on": True, "bri": 5})
    real = r.eng._observe

    def observe_after_it_left(cid: Any, lights: Any) -> Any:  # a re-read would see the other app gone
        _ours_off(r)
        return real(cid, lights)
    monkeypatch.setattr(r.eng, "_observe", observe_after_it_left)
    n_l = _light_puts(r)
    _cfg(r)["active_streamer"] = {"rid": "a-sync-box", "rtype": "auth_v1"}
    _wait(lambda: op not in r.eng._runs)
    doc = r.v2.store.op(op)
    assert doc["close_reason"] == "preempted" and _light_puts(r) == n_l
    assert all(r.light(lid)["bri"] == 5 for lid in LIGHTS)
    assert doc["holder"] == "Hue Bridge UI fx (a-sync-box)" or doc["holder"].endswith("(a-sync-box)")
    r.v2.store.roll_forward(r.v2.journal)


def test_retry_keeps_an_op_queued_when_restore_temporarily_fails(erig: ERig,
                                                               monkeypatch: pytest.MonkeyPatch) -> None:
    r = erig
    eng = r.engine()
    eng._supervise_s = 3600.0
    op = eng.start(CANDLE, LIGHTS, "ace")
    with monkeypatch.context() as mp:
        _unreadable(eng, mp)
        eng.stop(op, "ace")
    with monkeypatch.context() as mp:
        mp.setattr(eng, "_restore", lambda *a, **k: (_ for _ in ()).throw(OSError("transient")))
        with pytest.raises(OSError):
            eng.retry_pending()
    assert op in eng.retrying and r.v2.store.op(op)["state"] != "closed"
    eng.retry_pending()
    assert op not in eng.retrying and r.v2.store.op(op)["state"] == "closed"


@pytest.mark.parametrize("entry", ["stop", "supervisor", "reconcile"])
def test_first_cleanup_fault_is_queued_and_resumed_without_overwriting_manual_state(
        erig: ERig, monkeypatch: pytest.MonkeyPatch, entry: str) -> None:
    from hue_bridge_ui.control import DirectControl
    r = erig
    eng = r.eng
    eng._supervise_s = 3600.0
    op = eng.start(CANDLE, LIGHTS, "ace")
    run = eng._runs[op]
    run.stop_evt.set()
    run.thread.join(2)
    if entry == "reconcile":
        eng._runs.clear()
    with monkeypatch.context() as mp:
        mp.setattr(eng, "_light", lambda lid: (_ for _ in ()).throw(OSError("first restore GET")))
        if entry == "stop":
            with pytest.raises(OSError):
                eng.stop(op, "apollo", reason="failed")
        elif entry == "supervisor":
            run.outcome = "failed"
            eng._end_on_own(run)
        else:
            eng.reconcile()
    assert r.v2.store.op(op)["state"] != "closed"
    assert op in eng.retrying
    DirectControl({B: r.wrig.w}, principal="ace").set_light(B, "8", bri=17)
    if entry == "stop":
        eng._clear_retry(op)  # durable stopping, not queue membership, must select deferred restoration
        eng.stop(op, "apollo", reason="failed")
    else:
        eng.retry_pending()
    doc = r.v2.store.op(op)
    assert doc["state"] == "closed" and op not in eng.retrying
    assert doc["restore"]["8"] == "skipped_stale" and r.light("8")["bri"] == 17
    if entry == "stop":
        assert doc["close_reason"] == "failed"
        assert all(x.payload["principal"] == "apollo" for x in r.v2.journal.records()
                   if x.kind is HostKind.effect_restore)


def test_resumed_cleanup_keeps_staleness_and_attributes_restart_to_reconciler(
        erig: ERig, monkeypatch: pytest.MonkeyPatch) -> None:
    from hue_bridge_ui.control import DirectControl
    r = erig
    eng = r.eng
    eng._supervise_s = 3600.0
    op = eng.start(CANDLE, LIGHTS, "ace")
    with monkeypatch.context() as mp:
        mp.setattr(eng, "_light", lambda lid: (_ for _ in ()).throw(OSError("restore GET")))
        with pytest.raises(OSError):
            eng.stop(op, "apollo", reason="failed")
    eng._runs.clear()
    DirectControl({B: r.wrig.w}, principal="ace").set_light(B, "8", bri=17)
    fresh = r.engine()
    assert fresh.reconcile() == [op]
    assert r.v2.store.op(op)["close_reason"] == "interrupted"
    assert r.light("8")["bri"] == 17
    assert all(x.payload["principal"] == "system:reconciler" for x in r.v2.journal.records()
               if x.kind is HostKind.effect_restore)


def test_deferred_restore_serializes_state_check_and_write_with_direct_control(
        erig: ERig, monkeypatch: pytest.MonkeyPatch) -> None:
    from hue_bridge_ui.control import DirectControl
    r = erig
    eng = r.eng
    eng._supervise_s = 3600.0
    op = eng.start(CANDLE, LIGHTS, "ace")
    with monkeypatch.context() as mp:
        _unreadable(eng, mp)
        eng.stop(op, "ace")
    acquired: list[bool] = []
    real = eng._light

    def read(lid: str) -> dict[str, Any]:
        body = real(lid)
        if not acquired:
            def contender() -> None:
                got = r.wrig.w.lock.acquire(blocking=False)
                acquired.append(got)
                if got:
                    r.wrig.w.lock.release()
            t = threading.Thread(target=contender)
            t.start()
            t.join(2)
            assert not t.is_alive()
        return body
    monkeypatch.setattr(eng, "_light", read)
    eng.retry_pending()
    assert acquired == [False], "direct writer entered between deferred read and restore"
    DirectControl({B: r.wrig.w}, principal="ace").set_light(B, "8", bri=17)
    assert r.light("8")["bri"] == 17


def test_retry_supervisor_stops_without_leaving_a_thread(erig: ERig) -> None:
    eng = erig.engine()
    eng.start_retry_supervisor()
    thread = eng._retry_thread
    assert thread is not None and thread.is_alive()
    eng.stop_retry_supervisor()
    assert not thread.is_alive() and eng._retry_thread is None


def test_stop_all_verdict_names_an_op_left_open_by_an_unreadable_bridge(
        erig: ERig, monkeypatch: pytest.MonkeyPatch) -> None:
    """Unreadable bridge: `stop --all` exits 1 and names the op ("bridge unreadable; will retry"); an unreadable configuration list
    is itself reported, never treated as nothing open."""
    from hue_bridge_ui.stream.service import stop_all_verdict
    r = erig
    slow = r.engine()
    slow._supervise_s = 3600.0
    op = slow.start(CANDLE, LIGHTS, "ace")
    _unreadable(slow, monkeypatch)
    slow.stop_all("system:stop-all")
    bad = stop_all_verdict(slow)
    assert f"op {op}: bridge unreadable; will retry" in bad, bad
    monkeypatch.undo()
    slow.retry_pending()
    assert stop_all_verdict(slow) == []
    r.v2.store.roll_forward(r.v2.journal)


# ------------------------------------------------------------------ start timing and reconnect write failures
def test_reconnecting_write_failure_queues_the_op_and_never_kills_the_worker(
        erig: ERig, monkeypatch: pytest.MonkeyPatch) -> None:
    """The bridge drops ours and journaling `reconnecting` raises OSError. The
    worker does not die on it: the op goes through the shared cleanup exit into `retrying`, and the retry
    supervisor closes it (lights restored) once the journal writes again."""
    r = erig
    pre = {lid: light_signature(r.light(lid)) for lid in LIGHTS}
    eng = r.eng
    died: list[Any] = []
    monkeypatch.setattr(threading, "excepthook", lambda a: died.append(a.exc_type))
    op = eng.start(CANDLE, LIGHTS, "ace")
    _wait(lambda: len(r.hub.packets) > 5)
    thread = eng._runs[op].thread
    real = r.v2.journal.append

    def append(kind: HostKind, payload: Any) -> Any:
        if kind is HostKind.effect_state and payload.get("op_id") == op:
            raise OSError("journal disk")
        return real(kind, payload)
    monkeypatch.setattr(r.v2.journal, "append", append)
    _ours_off(r)
    thread.join(5)  # type: ignore[union-attr]  the loop ends either way: dead (the bug) or through cleanup
    assert not thread.is_alive()  # type: ignore[union-attr]
    assert died == [], "the streaming worker died on the journal fault"
    assert op in eng.retrying and r.v2.store.op(op)["state"] != "closed"
    eng.start_retry_supervisor()
    ticker = eng._retry_thread
    monkeypatch.setattr(r.v2.journal, "append", real)
    try:
        _wait(lambda: r.v2.store.op(op)["state"] == "closed", 15.0)
        assert ticker is not None and ticker.is_alive()
    finally:
        eng.stop_retry_supervisor()
    doc = r.v2.store.op(op)
    assert doc["close_reason"] == "failed" and set(doc["restore"].values()) == {"ok"} and _restored(r, pre)
    assert op not in eng.retrying and died == []


def _plan_named(name: str, real: Callable[..., Any]) -> Callable[..., Any]:
    def execute(plan: Any, **kw: Any) -> Any:
        if plan.automation_id == name:
            raise OSError(f"{name} lost")
        return real(plan, **kw)
    return execute


@pytest.mark.parametrize("bridge_ends_it", [False, True])
def test_failed_stop_put_confirms_the_stream_ended_before_restoring(
        erig: ERig, monkeypatch: pytest.MonkeyPatch, bridge_ends_it: bool) -> None:
    """The stop PUT fails. Restoring while ours still streams lets the bridge commit our last frame
    over the restore later. Cleanup reads the configuration back (bounded wait): still active -> nothing restored, the
    op stays open and is retried; inactive within the wait -> restored and closed."""
    r = erig
    pre = {lid: light_signature(r.light(lid)) for lid in LIGHTS}
    slow = r.engine()
    slow._supervise_s = 3600.0
    slow._stop_confirm_s = 0.3
    op = slow.start(CANDLE, LIGHTS, "ace")
    for lid in LIGHTS:
        r.wrig.fb.dump["lights"][lid]["state"].update({"on": True, "bri": 5})
    real = r.v2.execute

    def execute(plan: Any, **kw: Any) -> Any:
        if plan.automation_id == "fx:stop":
            if bridge_ends_it:
                _ours_off(r)  # T_bridge: the bridge ends the unfed stream on its own
            raise OSError("stop PUT lost")
        return real(plan, **kw)
    monkeypatch.setattr(r.v2, "execute", execute)
    n_l = _light_puts(r)
    if bridge_ends_it:
        assert slow.stop(op, "ace") == {x: "ok" for x in LIGHTS} and _restored(r, pre)
        return
    with pytest.raises(Exception):
        slow.stop(op, "ace")
    assert op in slow.retrying and r.v2.store.op(op)["state"] != "closed"
    assert _light_puts(r) == n_l and _cfg(r)["status"] == "active"
    monkeypatch.undo()
    slow.retry_pending()
    doc = r.v2.store.op(op)
    assert doc["state"] == "closed" and _cfg(r)["status"] == "inactive" and op not in slow.retrying


def test_reconcile_failed_stop_put_confirms_the_stream_ended_before_restoring(
        erig: ERig, monkeypatch: pytest.MonkeyPatch) -> None:
    """Reconciler: same rule after a crash."""
    r = erig
    e1 = r.engine()
    op = e1.start(CANDLE, LIGHTS, "ace")
    e1._runs[op].stop_evt.set()
    e1._runs[op].thread.join(2)  # type: ignore[union-attr]
    e1._runs.clear()  # kill -9; ours still active on the bridge
    e2 = r.engine()
    e2._stop_confirm_s = 0.3
    n_l = _light_puts(r)
    with monkeypatch.context() as mp:
        mp.setattr(r.v2, "execute", _plan_named("fx:stop", r.v2.execute))
        assert e2.reconcile() == []
    assert op in e2.retrying and r.v2.store.op(op)["state"] != "closed"
    assert _light_puts(r) == n_l and _cfg(r)["status"] == "active"
    e2.retry_pending()
    assert r.v2.store.op(op)["close_reason"] == "interrupted" and _cfg(r)["status"] == "inactive"
    r.v2.store.roll_forward(r.v2.journal)


def test_channel_map_refuses_an_unresolved_member(erig: ERig, monkeypatch: pytest.MonkeyPatch) -> None:
    """A channel naming a planned light plus a member we cannot resolve is refused (named), never
    read as that one light; start fails closed before its intent."""
    r = erig
    with pytest.raises(WriteRefused) as e:
        r.eng.channel_map({"channels": [{"channel_id": 0, "members": [{"service": {"rid": "ent-8"}},
                                                                      {"service": {"rid": "ent-10"}}]}]}, {"8": "ent-8"})
    assert "ent-10" in str(e.value)
    real = r.eng._configs

    def configs() -> list[dict[str, Any]]:
        out = real()
        for c in out:
            if r.v2.store.lookup(B, CFG, str(c["id"])) is not None:
                c["channels"][0]["members"].append({"service": {"rid": "ent-unknown", "rtype": "entertainment"}})
        return out
    monkeypatch.setattr(r.eng, "_configs", configs)
    with pytest.raises(WriteRefused) as e:
        r.eng.start(CANDLE, LIGHTS, "ace")
    assert "ent-unknown" in str(e.value)
    assert not [x for x in r.v2.journal.records() if x.kind is HostKind.effect_intent]
    assert not [w for w in r.wrig.fb.v2_writes if w[2] == {"action": "start"}]


def test_restore_rechecks_a_takeover_right_before_writing(erig: ERig) -> None:
    """Another app takes our lights after our stop PUT, before the restore writes. The restore
    re-checks ownership immediately before writing: closed `preempted`, no light written."""
    r = erig

    def at(name: str) -> None:
        if name == "after_stop_put":
            _foreign_on(r, "sync", LIGHTS)
    slow = r.engine(boundary=at)
    slow._supervise_s = 3600.0
    op = slow.start(CANDLE, LIGHTS, "ace")
    for lid in LIGHTS:
        r.wrig.fb.dump["lights"][lid]["state"].update({"bri": 5})
    n_l = _light_puts(r)
    from hue_bridge_ui.stream.engine import CleanupDeferred
    try:
        slow.stop(op, "ace")
    except CleanupDeferred:
        pass
    doc = r.v2.store.op(op)
    assert doc["close_reason"] == "preempted" and _light_puts(r) == n_l
    assert all(r.light(lid)["bri"] == 5 for lid in LIGHTS)
    r.v2.store.roll_forward(r.v2.journal)


def test_restore_retry_rechecks_a_takeover_before_writing_again(erig: ERig, monkeypatch: pytest.MonkeyPatch) -> None:
    """Retry: light 8's first restore does not land; the other app takes our lights during the settle.
    The retry write is not sent."""
    from hue_bridge_ui.stream import engine as em
    r = erig
    slow = r.engine()
    slow._supervise_s = 3600.0
    op = slow.start(CANDLE, LIGHTS, "ace")
    calls: list[int] = []
    real_mint = em.mint

    def mint(*a: Any, **k: Any) -> Any:
        h = real_mint(*a, **k)
        real_many = h.write_many

        def write_many(bodies: Any) -> Any:
            calls.append(len(bodies))
            out = real_many({x: b for x, b in bodies.items() if x != "8"})
            r.wrig.fb.dump["lights"]["8"]["state"].update({"bri": 3})
            return out
        h.write_many = write_many  # type: ignore[method-assign]
        return h
    monkeypatch.setattr(em, "mint", mint)
    slow._sleep = lambda s: _foreign_on(r, "sync", LIGHTS)
    from hue_bridge_ui.stream.engine import CleanupDeferred
    try:
        slow.stop(op, "ace")
    except CleanupDeferred:
        pass
    assert len(calls) == 1
    assert r.v2.store.op(op)["close_reason"] == "preempted"
    r.v2.store.roll_forward(r.v2.journal)


@pytest.mark.parametrize("crash_after", [1, 2])
def test_reconcile_of_a_never_activated_intent_never_persists_an_activated_state(
        erig: ERig, monkeypatch: pytest.MonkeyPatch, crash_after: int) -> None:
    """An `intent` op (no start PUT) is reconciled and the process dies after N durable records.
    Nothing durable may ever read as activated: the next restart closes it `recovered` with no light write, even when
    the user has since set a light to a colour the effect could have produced."""
    r = erig

    def at(name: str) -> None:
        if name == "after_intent":
            raise Kill(name)
    e1 = r.engine(boundary=at)
    with pytest.raises(Kill):
        e1.start(CANDLE, LIGHTS, "ace")
    (op,) = [o["op_id"] for o in r.v2.store.open_ops()]
    e1._runs.clear()
    real = r.v2.journal.append
    n = [0]

    def append(kind: HostKind, payload: Any) -> Any:
        out = real(kind, payload)
        n[0] += 1
        if n[0] >= crash_after:
            raise Kill("crash in reconcile")
        return out
    with monkeypatch.context() as mp:
        mp.setattr(r.v2.journal, "append", append)
        try:
            r.engine().reconcile()
        except Kill:
            pass
    r.v2.store.roll_forward(r.v2.journal)
    assert r.v2.store.op(op)["state"] in ("intent", "closed")
    r.wrig.fb.dump["lights"]["8"]["state"].update({"on": True, "colormode": "xy", "xy": [0.52, 0.41], "bri": 150})
    n_l = _light_puts(r)
    r.engine().reconcile()
    doc = r.v2.store.op(op)
    assert doc["state"] == "closed" and doc["close_reason"] == "recovered"
    assert _light_puts(r) == n_l and r.light("8")["bri"] == 150


def test_never_activated_recovery_keeps_each_light_readback_in_its_close(erig: ERig) -> None:
    """An `intent` op is reconciled after light 8 changed. The ONE closing record carries each
    light's observed signature next to its result, so a `skipped_stale` stays traceable to what was seen."""
    r = erig

    def at(name: str) -> None:
        if name == "after_intent":
            raise Kill(name)
    e1 = r.engine(boundary=at)
    with pytest.raises(Kill):
        e1.start(CANDLE, LIGHTS, "ace")
    (op,) = [o["op_id"] for o in r.v2.store.open_ops()]
    e1._runs.clear()
    r.wrig.fb.dump["lights"]["8"]["state"].update({"on": True, "colormode": "xy", "xy": [0.5, 0.5], "bri": 77})
    assert r.engine().reconcile() == [op]
    (closed,) = [x.payload for x in r.v2.journal.records()
                 if x.kind is HostKind.effect_closed and x.payload.get("op_id") == op]
    assert closed["close_reason"] == "recovered" and closed["restore"]["8"] == "skipped_stale"
    assert set(closed.get("readbacks") or {}) == set(LIGHTS), closed
    assert closed["readbacks"]["8"] == light_signature(r.light("8"))


def test_start_timings_say_whether_the_start_created_its_configuration(erig: ERig) -> None:
    """A cold start (the one that CREATES the configuration) is judged against 5.0 s, a warm one
    against 3.0 s. The product says which, in the same in-memory timings (never journaled)."""
    r = erig
    op = r.eng.start(PAL, LIGHTS, "ace", seed=3)
    assert r.eng.running()[0]["timings"]["config_created"] is True
    r.eng.stop(op, "ace")
    op = r.eng.start(PAL, LIGHTS, "ace", seed=3)
    assert r.eng.running()[0]["timings"]["config_created"] is False
    r.eng.stop(op, "ace")
    assert not any("config_created" in json.dumps(rec.payload) for rec in r.v2.journal.records())


# ------------------------------------------------------------------ bounded final stop/restore review
@pytest.mark.parametrize("all_ops", [False, True])
def test_invalid_stop_reason_never_appends(erig: ERig, all_ops: bool) -> None:
    r = erig
    op = r.eng.start(CANDLE, LIGHTS, "ace")
    before = list(r.v2.journal.records())
    with pytest.raises(ValueError, match="close_reason"):
        if all_ops:
            r.eng.stop_all("ace", reason="sigterm")
        else:
            r.eng.stop(op, "ace", reason="sigterm")
    try:
        assert list(r.v2.journal.records()) == before
        r.v2.store.roll_forward(r.v2.journal)
        assert r.v2.store.op(op)["state"] == "running"
    finally:
        if any(rec.payload.get("close_reason") == "sigterm" for rec in r.v2.journal.records()):
            r.eng._runs.pop(op)  # the pre-fix journal is deliberately poisoned; do not replay it in teardown


def test_stop_serializes_manual_write_until_restore_finishes(erig: ERig) -> None:
    from hue_bridge_ui.control import DirectControl
    r = erig
    dc = DirectControl({B: r.wrig.w}, principal="ace")
    started, finished = threading.Event(), threading.Event()
    errors: list[Exception] = []

    def manual() -> None:
        started.set()
        try:
            dc.set_light(B, "8", bri=17)
        except Exception as e:
            errors.append(e)
        finally:
            finished.set()

    t = threading.Thread(target=manual)
    def boundary(name: str) -> None:
        if name == "after_stop_put":
            t.start()
            assert started.wait(1)
            # The write either refuses the still-live interlock or waits for the entire restore.
            finished.wait(0.1)
    r.eng._boundary = boundary
    op = r.eng.start(CANDLE, LIGHTS, "ace")
    try:
        r.eng.stop(op, "ace")
    finally:
        t.join(3)
    assert not t.is_alive()
    assert errors or r.light("8")["bri"] == 17


@pytest.mark.parametrize("batch", [False, True])
def test_restore_revocation_is_checked_after_waiting_for_writer_lock(erig: ERig, batch: bool) -> None:
    from hue_bridge_ui.writer.restore import mint
    r = erig
    waiting = threading.Event()
    real_lock = r.wrig.w.lock
    owner = threading.get_ident()
    class NotifyingLock:
        def __enter__(self) -> None:
            if threading.get_ident() != owner:
                waiting.set()
            real_lock.acquire()
        def __exit__(self, *args: object) -> None:
            real_lock.release()
    r.wrig.w.lock = NotifyingLock()
    h = mint(r.wrig.w, "revoked-op", LIGHTS, lambda: True)
    errors: list[Exception] = []
    def restore() -> None:
        try:
            if batch:
                h.write_many({"8": {"bri": 120}})
            else:
                h.write("8", {"bri": 120})
        except Exception as e:
            errors.append(e)
    t = threading.Thread(target=restore)
    try:
        with real_lock:
            t.start()
            assert waiting.wait(2)
            h.release()
            r.wrig.fb.dump["lights"]["8"]["state"]["bri"] = 17
        t.join(3)
        assert not t.is_alive()
        assert r.light("8")["bri"] == 17
        assert len(errors) == 1 and isinstance(errors[0], WriteRefused)
    finally:
        r.wrig.w.lock = real_lock


def test_reconnect_projection_failure_is_not_a_transport_retry(erig: ERig, monkeypatch: pytest.MonkeyPatch) -> None:
    r = erig
    op = r.eng.start(CANDLE, LIGHTS, "ace")
    run = r.eng._runs[op]
    run.stop_evt.set()
    run.thread.join(3)
    run.stop_evt.clear()
    real = r.v2.store.apply
    failed = False
    def apply(rec: Any) -> None:
        nonlocal failed
        if rec.kind is HostKind.effect_state and rec.payload.get("state") == "running" and not failed:
            failed = True
            raise OSError("projection unavailable after durable running append")
        real(rec)
    monkeypatch.setattr(r.v2.store, "apply", apply)
    try:
        with pytest.raises(OSError):
            r.eng._reconnect(run)
    finally:
        monkeypatch.undo()
        try:
            r.v2.store.roll_forward(r.v2.journal)
        except ValueError:  # the mutant corrupts replay; do not mask the assertion with fixture teardown
            if run.transport is not None:
                run.transport.close()
            r.eng._runs.pop(op, None)
        else:
            run.state = r.v2.store.op(op)["state"]
    records = [x for x in r.v2.journal.records() if x.kind is HostKind.effect_state
               and x.payload.get("op_id") == op and x.payload.get("state") == "running"]
    assert len(records) == 2  # initial activation, then exactly one committed reconnect


def test_restore_failure_is_durable_before_retry_guard_read(erig: ERig, monkeypatch: pytest.MonkeyPatch) -> None:
    from hue_bridge_ui.stream.engine import CleanupDeferred
    from hue_bridge_ui.stream.service import ack_failed, durable_restore_failures
    r = erig
    op = r.eng.start(CANDLE, LIGHTS, "ace")
    run = r.eng._runs[op]
    run.stop_evt.set()
    run.thread.join(3)
    r.eng._state(run, "stopping")
    r.eng._action(run, "stop", "ace")
    r.wrig.fb.dump["lights"]["8"]["state"].update(on=True, bri=150, colormode="xy", xy=[0.52, 0.41])
    real_send, real_light = r.wrig.w._session.send, r.eng._light
    reads = 0
    def fail_eight(method: str, path: str, body: Any, **kwargs: Any) -> Any:
        if path == "/lights/8/state":
            raise OSError("restore unavailable")
        return real_send(method, path, body, **kwargs)
    def light(lid: str) -> dict[str, Any]:
        nonlocal reads
        if lid == "8":
            reads += 1
            if reads == 3:
                raise OSError("retry guard read unavailable")
        return real_light(lid)
    monkeypatch.setattr(r.wrig.w._session, "send", fail_eight)
    monkeypatch.setattr(r.eng, "_light", light)
    try:
        with pytest.raises(OSError, match="retry guard read"):
            r.eng._restore(op, LIGHTS, run.pre, deferred=(time.time(), {}), effect=CANDLE,
                           config_id=run.config_id)
        assert (op, "8") in durable_restore_failures(r.eng)
        assert r.v2.store.op(op)["restore"]["8"] == "failed"
    finally:
        monkeypatch.undo()
        r.eng.stop(op, "ace")  # ack is only allowed once cleanup has closed
        for failed_op, lid in durable_restore_failures(r.eng):
            ack_failed(r.eng, failed_op, lid, "test", "restore fault injection ended")


@pytest.mark.parametrize("entry", ["stop", "reconcile"])
def test_cleanup_retry_never_rewrites_a_durably_restored_light(erig: ERig, entry: str) -> None:
    from hue_bridge_ui.control import DirectControl
    from hue_bridge_ui.stream.service import ack_failed, durable_restore_failures
    r = erig
    op = r.eng.start(CANDLE, LIGHTS, "ace")
    run = r.eng._runs[op]
    run.stop_evt.set()
    run.thread.join(3)
    real_send = r.wrig.w._session.send
    def fail_eight(method: str, path: str, body: Any, **kwargs: Any) -> Any:
        if path == "/lights/8/state":
            raise OSError("restore unavailable")
        return real_send(method, path, body, **kwargs)
    r.wrig.fb.dump["lights"]["8"]["state"].update(on=True, bri=150, colormode="xy", xy=[0.52, 0.41])
    r.wrig.w._session.send = fail_eight
    try:
        with pytest.MonkeyPatch.context() as mp:
            _fail_close(r, mp)
            with pytest.raises(OSError):  # effect_closed lost: the op stays open, light 23 durably `ok`
                r.eng.stop(op, "ace")
        assert r.v2.store.op(op)["restore"]["23"] == "ok"
        prior_records = sum(x.kind is HostKind.effect_restore and x.payload.get("light") == "23"
                            for x in r.v2.journal.records())
        DirectControl({B: r.wrig.w}, principal="ace").set_light(B, "23", bri=155, xy=[0.52, 0.41])
        newer = r.light("23")
        r.wrig.w._session.send = real_send
        if entry == "reconcile":
            r.eng._runs.pop(op)
            r.engine().reconcile()
        else:
            r.eng.retry_pending()
        assert r.light("23") == newer
        records = [x for x in r.v2.journal.records()
                   if x.kind is HostKind.effect_restore and x.payload["light"] == "23"]
        assert len(records) == prior_records
    finally:
        r.wrig.w._session.send = real_send
        for failed_op, lid in durable_restore_failures(r.eng):
            ack_failed(r.eng, failed_op, lid, "test", "restore fault injection ended")


def test_renewed_send_is_durable_before_the_next_checkpoint(erig: ERig) -> None:
    from hue_bridge_ui.stream.transport import TransportError
    r = erig
    clock = [1000.0]
    r.eng._now = lambda: clock[0]
    op = r.eng.start(CANDLE, LIGHTS, "ace")
    run = r.eng._runs[op]
    _wait(lambda: run.frames_sent > 2)
    run.stop_evt.set()
    run.thread.join(3)
    r.eng._checkpoint(run)
    transport = run.transport
    class FailedTransport:
        def send(self, packet: bytes) -> None:
            raise TransportError("offline")
        def close(self) -> None:
            pass
    run.transport = FailedTransport()
    clock[0] += 901
    with pytest.raises(TransportError):
        r.eng._send_frame(run, 1.0, 2)
    run.transport = transport
    r.eng._send_frame(run, 2.0, 3)
    assert r.eng._checkpointed() == (op, clock[0])
    _cfg(r).update(status="inactive", active_streamer=None)
    r.eng._runs.pop(op)
    e2 = r.engine()
    e2._now = lambda: clock[0]
    e2.reconcile()
    assert set(r.v2.store.op(op)["restore"].values()) == {"ok"}


def test_failed_sends_do_not_refresh_crash_staleness(erig: ERig) -> None:
    from hue_bridge_ui.stream.transport import TransportError
    r = erig
    clock = [1000.0]
    r.eng._now = lambda: clock[0]
    op = r.eng.start(CANDLE, LIGHTS, "ace")
    run = r.eng._runs[op]
    _wait(lambda: run.frames_sent > 2)
    run.stop_evt.set()
    run.thread.join(3)
    class FailedTransport:
        def send(self, packet: bytes) -> None:
            raise TransportError("offline")
        def close(self) -> None:
            pass
    run.transport = FailedTransport()
    clock[0] += 901
    with pytest.raises(TransportError):
        r.eng._send_frame(run, 1.0, 2)
    r.eng._checkpoint(run)
    _cfg(r).update(status="inactive", active_streamer=None)
    r.eng._runs.pop(op)
    e2 = r.engine()
    e2._now = lambda: clock[0]
    e2.reconcile()
    assert set(r.v2.store.op(op)["restore"].values()) == {"failed"}  # failed sends + inactive on restart is debt
    from hue_bridge_ui.stream.service import restore_obligations
    assert {o["light"] for o in restore_obligations(e2)} == set(LIGHTS)
    assert all(o["outcome"] == "unknown_owner" for o in restore_obligations(e2))
    with pytest.raises(WriteRefused) as refusal:
        e2.start(CANDLE, ("8",), "ace")
    assert refusal.value.reason == "restore_pending" and refusal.value.detail == "8"


@pytest.mark.parametrize("entry", ["stop", "reconcile"])
def test_partial_restore_put_stays_failed_not_skipped_stale(
        erig: ERig, monkeypatch: pytest.MonkeyPatch, entry: str) -> None:
    """A mixed Hue PUT (on/bri applied, ct refused) leaves light 24 matching neither the pre-image
    nor an effect frame. This invocation wrote it, so the retry guard may suppress a further write but the verdict
    stays `failed`: stop_all_verdict names it until an operator ack."""
    from hue_bridge_ui.stream.service import ack_failed, stop_all_verdict
    r = erig
    op = r.eng.start(CANDLE, LIGHTS, "ace")
    run = r.eng._runs[op]
    _wait(lambda: run.frames_sent > 2)
    run.stop_evt.set()
    run.thread.join(3)
    r.eng._checkpoint(run)
    _cfg(r).update(status="inactive", active_streamer=None)
    if entry == "reconcile":
        r.eng._runs.pop(op)
    for lid in LIGHTS:
        r.wrig.fb.dump["lights"][lid]["state"].update({"on": True, "bri": 150, "colormode": "xy", "xy": [0.52, 0.41]})
    wrote: list[str] = []

    def mixed(method: str, path: str, body: Any) -> Any:
        if path == "/lights/24/state":
            wrote.append("24")
            r.wrig.fb.dump["lights"]["24"]["state"].update({"on": body["on"], "bri": body["bri"]})
            return [{"success": {"/lights/24/state/on": False}},
                    {"success": {"/lights/24/state/bri": 50}},
                    {"error": {"type": 7, "address": "/lights/24/state/ct", "description": "ct not available"}}]
        return None

    if entry == "stop":
        r.eng._state(run, "stopping")
        e2 = r.eng
    else:
        e2 = r.engine()
    monkeypatch.setattr(r.wrig.fb, "reject_next", mixed)
    if entry == "stop":
        e2.stop(op, "ace")
    else:
        e2.reconcile()
    assert wrote.count("24") == 1  # the guard suppressed a second write to the hybrid light
    doc = r.v2.store.op(op)
    assert doc["restore"]["24"] == "failed"
    # the op closes `restore_failed`; the failure lives on as a durable obligation
    assert doc["state"] == "closed" and doc["close_reason"] == "restore_failed" and op not in e2.retrying
    from hue_bridge_ui.stream.service import restore_obligations
    assert [o["light"] for o in restore_obligations(e2)] == ["24"]
    assert f"restore failed: op {op} light 24" in stop_all_verdict(e2)
    assert ("restore_failed", f"{op}: 24") in r.alerts
    e2.retry_pending()
    e2.reconcile()
    assert wrote.count("24") == 1  # nothing reopens the op or rewrites the hybrid light
    assert f"restore failed: op {op} light 24" in stop_all_verdict(e2)
    ack_failed(e2, op, "24", "operator", "partial restore accepted")
    assert restore_obligations(e2) == [] and stop_all_verdict(e2) == []


def test_deferred_restore_rechecks_staleness_before_retry_batch(erig: ERig) -> None:
    r = erig
    op = r.eng.start(CANDLE, LIGHTS, "ace")
    run = r.eng._runs[op]
    run.stop_evt.set()
    run.thread.join(3)
    r.eng._state(run, "stopping")
    r.eng._action(run, "stop", "ace")
    real_send = r.wrig.w._session.send
    def drop_first(method: str, path: str, body: Any, **kwargs: Any) -> Any:
        if path == "/lights/8/state":
            return None
        return real_send(method, path, body, **kwargs)
    r.wrig.w._session.send = drop_first
    slept = []
    def settle(seconds: float) -> None:
        slept.append(seconds)
        if len(slept) == 1:
            r.wrig.fb.dump["lights"]["8"]["state"]["bri"] = 17
            r.wrig.w._session.send = real_send
    r.eng._sleep = settle
    try:
        out = r.eng._restore(op, LIGHTS, run.pre, deferred=(time.time(), {}), config_id=run.config_id)
        assert out["8"] == "failed"  # no exception; the caller closes the op with an obligation
        records = [x for x in r.v2.journal.records() if x.kind is HostKind.effect_restore and x.payload["light"] == "8"]
        assert records[-1].payload["result"] == "failed"
        assert r.light("8")["bri"] == 17
    finally:
        r.wrig.w._session.send = real_send
        from hue_bridge_ui.stream.service import ack_failed, durable_restore_failures
        r.eng.stop(op, "ace")  # ack is only allowed once cleanup has closed
        for failed_op, lid in durable_restore_failures(r.eng):
            ack_failed(r.eng, failed_op, lid, "test", "restore fault injection ended")



def test_skipped_stale_is_terminal_across_live_cleanup_retries(erig: ERig) -> None:
    """A never-written light judged `skipped_stale` is never reclaimed by a later retry, even when a
    newer manual setting resembles an effect frame."""
    r = erig
    op = r.eng.start(CANDLE, LIGHTS, "ace")
    run = r.eng._runs[op]
    _wait(lambda: run.frames_sent > 2)
    run.stop_evt.set()
    run.thread.join(3)
    r.eng._state(run, "stopping")  # a deferred cleanup: the staleness predicate applies
    r.eng._action(run, "stop", "ace")
    r.wrig.fb.dump["lights"]["8"]["state"].update(on=True, bri=150, colormode="xy", xy=[0.52, 0.41])
    r.wrig.fb.dump["lights"]["23"]["state"].update(on=True, bri=77, colormode="xy", xy=[0.2, 0.2])
    real_send = r.wrig.w._session.send
    def fail_eight(method: str, path: str, body: Any, **kwargs: Any) -> Any:
        if path == "/lights/8/state":
            raise OSError("restore unavailable")
        return real_send(method, path, body, **kwargs)
    r.wrig.w._session.send = fail_eight
    try:
        with pytest.MonkeyPatch.context() as mp:
            _fail_close(r, mp)
            with pytest.raises(OSError):  # effect_closed lost: the live retry runs again
                r.eng.stop(op, "ace")
        assert r.v2.store.op(op)["restore"] == {"8": "failed", "23": "skipped_stale", "24": "ok"}
    finally:
        r.wrig.w._session.send = real_send
    r.wrig.fb.dump["lights"]["23"]["state"].update(on=True, bri=150, colormode="xy", xy=[0.52, 0.41])
    manual = r.light("23")
    r.eng.retry_pending()
    assert r.light("23") == manual
    assert r.v2.store.op(op)["restore"] == {"8": "ok", "23": "skipped_stale", "24": "ok"}
    assert r.v2.store.op(op)["state"] == "closed"


def test_unverified_failed_attempt_stays_in_the_reconcile_worklist(
        erig: ERig, monkeypatch: pytest.MonkeyPatch) -> None:
    """A restore whose verification never completed is journaled `failed` with verified:false and is
    restored again by reconcile after a restart, with light IO, until it reads back ok."""
    from hue_bridge_ui.stream.service import stop_all_verdict
    r = erig
    op = r.eng.start(CANDLE, LIGHTS, "ace")
    run = r.eng._runs[op]
    _wait(lambda: run.frames_sent > 2)
    real_send, real_light = r.wrig.w._session.send, r.eng._light
    reads = 0
    def fail_eight(method: str, path: str, body: Any, **kwargs: Any) -> Any:
        if path == "/lights/8/state":
            raise OSError("restore unavailable")
        return real_send(method, path, body, **kwargs)
    def light(lid: str) -> dict[str, Any]:
        nonlocal reads
        if lid == "8":
            reads += 1
            if reads == 3:  # initial + pre-send reachable check precede the first post-PUT verification read
                raise OSError("readback unavailable")
        return real_light(lid)
    r.wrig.fb.dump["lights"]["8"]["state"].update(on=True, bri=150, colormode="xy", xy=[0.52, 0.41])
    monkeypatch.setattr(r.wrig.w._session, "send", fail_eight)
    monkeypatch.setattr(r.eng, "_light", light)
    with pytest.raises(OSError, match="readback unavailable"):
        r.eng.stop(op, "ace")
    monkeypatch.undo()
    recs = [x.payload for x in r.v2.journal.records()
            if x.kind is HostKind.effect_restore and x.payload["light"] == "8"]
    assert recs and recs[-1]["result"] == "failed" and recs[-1]["verified"] is False
    r.eng._checkpoint(run)
    _cfg(r).update(status="inactive", active_streamer=None)
    r.eng._runs.pop(op)
    e2 = r.engine()
    e2.reconcile()
    e2.retry_pending()
    assert r.v2.store.op(op)["restore"]["8"] == "ok"
    assert r.v2.store.op(op)["state"] == "closed"
    assert stop_all_verdict(e2) == []


def test_legacy_checkpoint_at_is_read_as_last_successful_send(
        erig: ERig, caplog: pytest.LogCaptureFixture) -> None:
    """A pre-upgrade checkpoint carries only `at`; it still proves recent streaming (logged once)."""
    from hue_bridge_ui.stream.engine import CHECKPOINT_FILE
    r = erig
    clock = [1000.0]
    r.eng._now = lambda: clock[0]
    op = r.eng.start(CANDLE, LIGHTS, "ace")
    run = r.eng._runs[op]
    _wait(lambda: run.frames_sent > 2)
    run.stop_evt.set()
    run.thread.join(3)
    clock[0] += 901
    (r.v2.journal.path.parent / CHECKPOINT_FILE).write_text(json.dumps({"op_id": op, "at": clock[0] - 1}))
    _cfg(r).update(status="inactive", active_streamer=None)
    r.eng._runs.pop(op)
    e2 = r.engine()
    e2._now = lambda: clock[0]
    with caplog.at_level("INFO", logger="hue_bridge_ui.stream"):
        assert e2._checkpointed() == (op, clock[0] - 1)
        e2.reconcile()
    assert set(r.v2.store.op(op)["restore"].values()) == {"ok"}
    assert sum("legacy checkpoint" in m for m in caplog.messages) == 1


def test_new_checkpoints_write_both_keys(erig: ERig) -> None:
    from hue_bridge_ui.stream.engine import CHECKPOINT_FILE
    r = erig
    op = r.eng.start(CANDLE, LIGHTS, "ace")
    run = r.eng._runs[op]
    _wait(lambda: run.frames_sent > 2)
    r.eng._checkpoint(run)
    d = json.loads((r.v2.journal.path.parent / CHECKPOINT_FILE).read_text())
    assert {"at", "last_successful_send_at"} <= set(d)


# ------------------------------------------------------------------ failed restore: obligation sticky, op closes; stop stages
def _light8_never_restores(r: ERig, mp: pytest.MonkeyPatch) -> None:
    """Light 8 is unreachable: its restore PUT never lands and it reads back something else."""
    from hue_bridge_ui.stream import engine as em
    real_mint = em.mint

    def mint(*a: Any, **k: Any) -> Any:
        h = real_mint(*a, **k)
        real_many = h.write_many

        def write_many(bodies: Any) -> Any:
            out = real_many({x: b for x, b in bodies.items() if x != "8"})
            r.wrig.fb.dump["lights"]["8"]["state"].update({"bri": 3})
            return out
        h.write_many = write_many  # type: ignore[method-assign]
        return h
    mp.setattr(em, "mint", mint)


def test_failed_restore_closes_the_op_and_blocks_only_its_light(erig: ERig) -> None:
    """Light 8 unreachable for more than 15 min. The cleanup whose only unresolved
    light is `failed` CLOSES the op (projected `restore_failed`; the journaled close_reason stays the first build's `failed`) with one durable obligation; a new effect without light 8 starts; one with light 8 is refused
    `restore_pending:8` until the obligation is acked; `stop --all` keeps failing while it is open."""
    r = erig
    clock = [5000.0]
    r.eng._now = lambda: clock[0]
    op = r.eng.start(CANDLE, LIGHTS, "ace")
    _wait(lambda: len(r.hub.packets) > 3)
    with pytest.MonkeyPatch.context() as mp:
        _light8_never_restores(r, mp)
        out = r.eng.stop(op, "ace")
    assert out["8"] == "failed"
    doc = r.v2.store.op(op)
    assert doc["state"] == "closed" and doc["close_reason"] == "restore_failed" and op not in r.eng.retrying
    from hue_bridge_ui.stream.service import OBLIGATIONS_FILE, Obligations, restore_obligations, stop_all_verdict
    closed = [x for x in r.v2.journal.records() if x.kind is HostKind.effect_closed and x.payload["op_id"] == op]
    assert [x.payload["close_reason"] for x in closed] == ["failed"]  # the first build's enum
    assert closed[0].payload["restore_outcome"] == "restore_failed"
    assert (r.v2.journal.path.parent / OBLIGATIONS_FILE).exists()
    (obl,) = restore_obligations(r.eng)
    assert (obl["id"], obl["light"]) == (f"{op}-8", "8") and obl["readback"]["bri"] == 3
    assert obl["pre_image"] == doc["pre_images"]["8"]
    clock[0] += 901.0  # past the staleness window: nothing reopens it, nothing rewrites light 8
    puts = _light_puts(r)
    r.eng.retry_pending()
    assert _light_puts(r) == puts and r.light("8")["bri"] == 3
    op2 = r.eng.start(CANDLE, ("23", "24"), "ace")  # the restore-pending refusal no longer applies to the bridge
    r.eng.stop(op2, "ace")
    with pytest.raises(WriteRefused) as e:
        r.eng.start(CANDLE, LIGHTS, "ace")
    assert (e.value.reason, e.value.detail) == ("restore_pending", "8")
    assert f"restore failed: op {op} light 8" in stop_all_verdict(r.eng)
    obls = Obligations({B: r.eng})
    obls.ack(f"{op}-8", "ace", "lamp unplugged at the wall; left as is")
    assert restore_obligations(r.eng) == [] and stop_all_verdict(r.eng) == []
    op3 = r.eng.start(CANDLE, LIGHTS, "ace")
    r.eng.stop(op3, "ace")


def test_obligation_restore_in_server_resolves_it_durably(erig: ERig) -> None:
    """Restore runs in-server: the pre-image is written, read back, and `ok` resolves the obligation
    (journaled `restored`), so the light is free again and `stop --all` holds."""
    from hue_bridge_ui.stream.service import Obligations, obligation_events, restore_obligations, stop_all_verdict
    r = erig
    pre = {lid: light_signature(r.light(lid)) for lid in LIGHTS}
    op = r.eng.start(CANDLE, LIGHTS, "ace")
    _wait(lambda: len(r.hub.packets) > 3)
    with pytest.MonkeyPatch.context() as mp:
        _light8_never_restores(r, mp)
        r.eng.stop(op, "ace")
    obls = Obligations({B: r.eng})
    assert [o["id"] for o in obls.obligations()] == [f"{op}-8"] and obls.bridge_of(f"{op}-8") == B
    out = obls.restore(f"{op}-8", "ace")
    assert out["result"] == "ok" and light_signature(r.light("8")) == pre["8"]
    assert [e["event"] for e in obligation_events(r.eng)] == ["opened", "restored"]
    assert restore_obligations(r.eng) == [] and stop_all_verdict(r.eng) == [] and obls.bridge_of(f"{op}-8") is None
    with pytest.raises(KeyError):
        obls.restore(f"{op}-8", "ace")
    op2 = r.eng.start(CANDLE, LIGHTS, "ace")
    r.eng.stop(op2, "ace")


@pytest.mark.parametrize("holder", ["foreign_on_light", "unreadable"])
def test_obligation_restore_refuses_while_another_app_streams_the_light(
        erig: ERig, monkeypatch: pytest.MonkeyPatch, holder: str) -> None:
    """op_A closed with an obligation for light 8; another app then streams a
    configuration containing light 8. The in-server retry is a cleanup write and passes the same not-taken
    predicate as every restore: refused, nothing written, the obligation stays outstanding. Unreadable: refused too."""
    from hue_bridge_ui.stream.service import Obligations, restore_obligations
    r = erig
    op = r.eng.start(CANDLE, LIGHTS, "ace")
    _wait(lambda: len(r.hub.packets) > 3)
    with pytest.MonkeyPatch.context() as mp:
        _light8_never_restores(r, mp)
        r.eng.stop(op, "ace")
    if holder == "foreign_on_light":
        _foreign_on(r, "sync", ("8",))
    else:
        monkeypatch.setattr(r.eng, "_configs", lambda: (_ for _ in ()).throw(OSError("unreachable")))
    puts, other = _light_puts(r), r.light("8")
    with pytest.raises(WriteRefused):
        Obligations({B: r.eng}).restore(f"{op}-8", "ace")
    assert _light_puts(r) == puts and r.light("8") == other
    assert [o["id"] for o in restore_obligations(r.eng)] == [f"{op}-8"]
    monkeypatch.undo()
    r.wrig.fb.v2_configs.pop("sync", None)
    assert Obligations({B: r.eng}).restore(f"{op}-8", "ace")["result"] == "ok"


def test_reconcile_closes_with_an_obligation_instead_of_staying_open(erig: ERig) -> None:
    """The reconcile site: a killed op whose restore fails at reconcile closes `restore_failed`."""
    r = erig
    op = r.eng.start(CANDLE, LIGHTS, "ace")
    run = r.eng._runs[op]
    _wait(lambda: run.frames_sent > 2)
    run.stop_evt.set()
    run.thread.join(3)
    r.eng._runs.pop(op)  # kill -9
    _cfg(r).update(status="inactive", active_streamer=None)
    e2 = r.engine()
    with pytest.MonkeyPatch.context() as mp:
        _light8_never_restores(r, mp)
        assert e2.reconcile() == [op]
    doc = r.v2.store.op(op)
    assert doc["state"] == "closed" and doc["close_reason"] == "restore_failed" and op not in e2.retrying
    from hue_bridge_ui.stream.service import restore_obligations
    assert [o["light"] for o in restore_obligations(e2)] == ["8"]


def test_stop_records_stage_timings(erig: ERig) -> None:
    """The stop path stamps stop PUT ack, inactive observed, each light's restore PUT ack and each
    readback match (seconds since stop entry, in order), kept in memory for the stop case JSON."""
    r = erig
    op = r.eng.start(CANDLE, LIGHTS, "ace")
    _wait(lambda: len(r.hub.packets) > 3)
    r.eng.stop(op, "ace")
    st = r.eng.stop_stages[op]["stages"]
    want = ["locks_held", "stop_put_ack", "inactive_observed"]
    assert all(k in st for k in want), st
    for lid in LIGHTS:
        assert f"restore_put_ack.0.{lid}" in st and f"readback_match.{lid}" in st, st
    assert st["locks_held"] <= st["stop_put_ack"] <= st["inactive_observed"]
    assert max(st[f"restore_put_ack.0.{x}"] for x in LIGHTS) <= min(st[f"readback_match.{x}"] for x in LIGHTS)
    assert st["closed"] >= max(st.values()) - 1e-9
    assert isinstance(r.eng.stop_stages[op]["entry_wall"], float)


# ------------------------------------------------------------------ five writer-path cases
def test_stop_of_a_reconnecting_op_keeps_a_manual_change_made_while_disconnected(erig: ERig) -> None:
    """A run in `reconnecting` has already stopped streaming, so its cleanup is deferred: the
    staleness predicate (keyed to the last successful send) applies, never `deferred=None`. A light changed by hand
    while the stream was down keeps that change."""
    r = erig
    pre = {lid: light_signature(r.light(lid)) for lid in LIGHTS}
    slow = r.engine()
    slow._delays = (5.0, 5.0, 5.0)
    op = slow.start(CANDLE, LIGHTS, "ace")
    _wait(lambda: len(r.hub.packets) > 3)
    r.hub.refuse_handshake = 99
    _ours_off(r)
    _wait(lambda: r.v2.store.op(op)["state"] == "reconnecting")
    r.wrig.fb.dump["lights"]["23"]["state"].update({"on": True, "bri": 77, "colormode": "ct", "ct": 250})
    manual = r.light("23")
    out = slow.stop(op, "ace")
    assert r.light("23") == manual
    # a disconnected light that matches no sent frame fails closed (unknown_owner obligation)
    assert out["23"] == "failed" and out["8"] == out["24"] == "ok"
    assert all(light_signature(r.light(x)) == pre[x] for x in ("8", "24"))
    assert r.v2.store.op(op)["state"] == "closed"
    from hue_bridge_ui.stream.service import ack_failed
    ack_failed(slow, op, "23", "test", "manual change kept")


def _raising_alert(k: str, b: str, d: str) -> None:
    raise RuntimeError(f"alert backend down ({k})")


def test_a_raising_alert_on_start_failure_still_closes_and_restores(erig: ERig) -> None:
    """The alert callback is a sink. A notification backend that raises never skips `_finish`."""
    r = erig
    pre = {lid: light_signature(r.light(lid)) for lid in LIGHTS}
    eng = StreamEngine(r.v2, app_id=r.wrig.fb.app_id(r.wrig.ours), transport_factory=r.hub.factory,
                       alert=_raising_alert, notify=_raising_alert, frame_hz=200.0, supervise_s=0.05,
                       reconnect_delays=(0.01, 0.02, 0.04), restore_settle_s=0.0, restore_retry_s=0.0)
    r.hub.refuse_handshake = 1
    with pytest.raises(WriteRefused) as e:
        eng.start(CANDLE, LIGHTS, "ace")
    assert e.value.reason == "effect_start_failed"
    assert eng._runs == {} and r.v2.store.open_ops() == []
    assert _restored(r, pre)


def test_a_raising_watchdog_alert_never_kills_the_worker(erig: ERig, monkeypatch: pytest.MonkeyPatch) -> None:
    """Sends fail for longer than the watchdog window and the degraded alert raises.
    The worker keeps supervising; stop then restores every light and closes the op."""
    import hue_bridge_ui.stream.engine as engine_mod
    r = erig
    pre = {lid: light_signature(r.light(lid)) for lid in LIGHTS}
    monkeypatch.setattr(engine_mod, "WATCHDOG_S", 0.05)
    raised: list[str] = []

    def alert(k: str, b: str, d: str) -> None:
        raised.append(k)
        raise RuntimeError("alert backend down")
    eng = StreamEngine(r.v2, app_id=r.wrig.fb.app_id(r.wrig.ours), transport_factory=r.hub.factory,
                       alert=alert, frame_hz=200.0, supervise_s=0.05, reconnect_delays=(0.01, 0.02, 0.04),
                       restore_settle_s=0.0, restore_retry_s=0.0)
    op = eng.start(CANDLE, LIGHTS, "ace")
    r.hub.blackhole = True
    _wait(lambda: "effect_degraded" in raised)
    time.sleep(0.2)
    run = eng._runs[op]
    assert run.thread is not None and run.thread.is_alive()
    r.hub.blackhole = False
    eng.stop(op, "ace")
    doc = r.v2.store.op(op)
    assert doc["state"] == "closed" and doc["close_reason"] == "stopped" and _restored(r, pre)


def test_kill_between_restore_send_and_result_leaves_an_obligation(
        erig: ERig, monkeypatch: pytest.MonkeyPatch) -> None:
    """A mixed PUT half-applies light 24 and the process dies before any result is
    journaled. The attempt was durable before the batch went out, so reconcile keeps 24 `failed` (sticky) and the op
    closes with an obligation for it, never `skipped_stale`."""
    from hue_bridge_ui.stream.service import ack_failed, restore_obligations
    r = erig
    op = r.eng.start(CANDLE, LIGHTS, "ace")
    run = r.eng._runs[op]
    _wait(lambda: run.frames_sent > 2)

    def mixed(method: str, path: str, body: Any) -> Any:
        if path == "/lights/24/state":
            r.wrig.fb.dump["lights"]["24"]["state"].update({"on": body["on"], "bri": body["bri"],
                                                            "colormode": "xy", "xy": [0.52, 0.41]})
            return [{"success": {"/lights/24/state/on": False}},
                    {"success": {"/lights/24/state/bri": 50}},
                    {"error": {"type": 7, "address": "/lights/24/state/ct", "description": "ct not available"}}]
        return None

    def die(seconds: float) -> None:
        raise Kill("SIGKILL after the restore batch")
    with monkeypatch.context() as mp:
        mp.setattr(r.wrig.fb, "reject_next", mixed)
        mp.setattr(r.eng, "_sleep", die)
        with pytest.raises(Kill):
            r.eng.stop(op, "ace")
    r.eng._runs.pop(op)  # the process is gone
    e2 = r.engine()
    e2.reconcile()
    doc = r.v2.store.op(op)
    assert doc["state"] == "closed" and doc["restore"]["24"] == "failed"
    assert [o["light"] for o in restore_obligations(e2)] == ["24"]
    ack_failed(e2, op, "24", "test", "fault injection ended")


def test_interlock_holds_until_the_stream_is_confirmed_stopped(
        erig: ERig, monkeypatch: pytest.MonkeyPatch) -> None:
    """The stop PUT fails and the configuration still reads active past the confirm
    bound. The bridge may still own the stream, so a DirectControl write to a driven light stays refused until the
    stream is confirmed stopped and the op closes."""
    from hue_bridge_ui.control import DirectControl
    r = erig
    slow = r.engine()
    slow._supervise_s = 3600.0
    slow._stop_confirm_s = 0.3
    dc = DirectControl({B: r.wrig.w}, principal="ace")
    op = slow.start(CANDLE, LIGHTS, "ace")
    with monkeypatch.context() as mp:
        mp.setattr(r.v2, "execute", _plan_named("fx:stop", r.v2.execute))
        with pytest.raises(Exception):
            slow.stop(op, "ace")
    assert r.v2.store.op(op)["state"] == "stopping" and _cfg(r)["status"] == "active"
    with pytest.raises(WriteRefused) as e:
        dc.set_light(B, "8", bri=150)
    assert e.value.code is Code.HOST_OP_ACTIVE
    slow.retry_pending()
    assert r.v2.store.op(op)["state"] == "closed"
    dc.set_light(B, "8", bri=150)


def test_group_action_refused_when_a_driven_light_joins_the_group_mid_plan(
        erig: ERig, monkeypatch: pytest.MonkeyPatch) -> None:
    """Group 90 does not hold driven light 8 at the snapshot; another client adds it
    before the write. The fresh pre-image read re-checks membership and refuses the group action."""
    from hue_bridge_ui.control import DirectControl
    r = erig
    op = r.eng.start(CANDLE, ("8",), "ace")
    assert "8" not in r.wrig.fb.dump["groups"]["90"]["lights"]
    real = r.wrig.w._snapshot

    def snapshot() -> Any:
        view = real()
        r.wrig.fb.dump["groups"]["90"]["lights"] = ["8", *r.wrig.fb.dump["groups"]["90"]["lights"]]
        return view
    monkeypatch.setattr(r.wrig.w, "_snapshot", snapshot)
    dc = DirectControl({B: r.wrig.w}, principal="ace")
    puts = len([w for w in r.wrig.fb.writes if "/groups/90/action" in w[1]])
    from hue_bridge_ui.writer.errors import WriteFailed
    with pytest.raises(WriteFailed) as e:  # a write-time refusal closes the plan's receipt with nothing sent
        dc.set_group(B, "90", bri=10)
    assert e.value.reason.startswith("HOST_OP_ACTIVE: group_membership_changed (8)"), e.value
    assert len([w for w in r.wrig.fb.writes if "/groups/90/action" in w[1]]) == puts
    monkeypatch.undo()
    r.eng.stop(op, "ace")


def test_restore_rechecks_ownership_after_persisting_attempts(erig: ERig) -> None:
    """Another app takes our lights while the attempt records are being journaled.
    The ownership read happens after them, right before the PUTs: closed `preempted`, no light written."""
    r = erig
    slow = r.engine()
    slow._supervise_s = 3600.0
    op = slow.start(CANDLE, LIGHTS, "ace")
    for lid in LIGHTS:
        r.wrig.fb.dump["lights"][lid]["state"].update({"bri": 5})
    real = slow._log
    fired = []

    def log(kind: HostKind, payload: Any) -> None:
        real(kind, payload)
        if kind is HostKind.effect_restore and payload.get("phase") == "attempt" and not fired:
            fired.append(1)
            _foreign_on(r, "sync", LIGHTS)
    slow._log = log  # type: ignore[method-assign]
    n_l = _light_puts(r)
    from hue_bridge_ui.stream.engine import CleanupDeferred
    try:
        slow.stop(op, "ace")
    except CleanupDeferred:
        pass
    assert fired and _light_puts(r) == n_l
    assert r.v2.store.op(op)["close_reason"] == "preempted"
    assert all(r.light(lid)["bri"] == 5 for lid in LIGHTS)
    r.v2.store.roll_forward(r.v2.journal)
    from hue_bridge_ui.stream.service import durable_restore_failures, restore_obligations
    assert durable_restore_failures(slow) == []
    assert restore_obligations(slow) == []
    assert set(r.v2.store.op(op)["restore"].values()) == {"preempted_not_restored"}
    r.wrig.fb.v2_configs["sync"]["status"] = "inactive"
    op2 = slow.start(CANDLE, LIGHTS, "ace")  # no restore_pending from the unsent batch
    slow.stop(op2, "ace")


def test_interlock_exemption_is_revoked_when_ours_is_active_again(
        erig: ERig, monkeypatch: pytest.MonkeyPatch) -> None:
    """Attempt 1 confirms the stop, then its restore read fails; ours goes active
    again; attempt 2's stop PUT fails and cannot be confirmed. The interlock holds again for that op's lights."""
    from hue_bridge_ui.control import DirectControl
    r = erig
    slow = r.engine()
    slow._supervise_s = 3600.0
    slow._stop_confirm_s = 0.3
    dc = DirectControl({B: r.wrig.w}, principal="ace")
    op = slow.start(CANDLE, ("8",), "ace")
    with monkeypatch.context() as mp:
        def boom(lid: str) -> dict[str, Any]:
            raise OSError("restore GET failed")
        mp.setattr(slow, "_light", boom)
        with pytest.raises(OSError):
            slow.stop(op, "ace")
    c = _cfg(r)
    c["status"] = "active"
    c["active_streamer"] = {"rid": slow.app_id, "rtype": "auth_v1"}
    with monkeypatch.context() as mp:
        mp.setattr(r.v2, "execute", _plan_named("fx:stop", r.v2.execute))
        with pytest.raises(Exception):  # the deferral surfaces; the op stays queued
            slow.retry_pending()
    assert r.v2.store.op(op)["state"] != "closed" and _cfg(r)["status"] == "active"
    with pytest.raises(WriteRefused) as e:
        dc.set_light(B, "8", bri=150)
    assert e.value.code is Code.HOST_OP_ACTIVE
    slow.retry_pending()
    assert r.v2.store.op(op)["state"] == "closed"


def test_deferred_restore_keeps_a_manual_change_during_attempt_fsync(erig: ERig) -> None:
    """Ownership is unchanged, but durable appends can outlast a manual light write."""
    from hue_bridge_ui.stream.service import durable_restore_failures, restore_obligations
    r = erig
    slow = r.engine()
    slow._supervise_s = 3600.0
    op = slow.start(CANDLE, LIGHTS, "ace")
    run = slow._runs[op]
    run.stop_evt.set()
    assert run.thread is not None
    run.thread.join(timeout=2.0)
    slow._state(run, "reconnecting")
    _ours_off(r)
    real = slow._log
    manual = {"on": True, "bri": 17, "colormode": "ct", "ct": 250}
    fired = []

    def log(kind: HostKind, payload: Any) -> None:
        real(kind, payload)
        if kind is HostKind.effect_restore and payload.get("phase") == "attempt" and not fired:
            fired.append(1)
            r.wrig.fb.dump["lights"]["8"]["state"].update(manual)
    slow._log = log  # type: ignore[method-assign]
    before = len([w for w in r.wrig.fb.writes if w[1] == "/lights/8/state"])
    out = slow.stop(op, "ace")
    assert fired and out["8"] == "failed"  # unsent + unmatched on a disconnected run -> unknown_owner
    assert all(r.light("8")[k] == v for k, v in manual.items())
    assert len([w for w in r.wrig.fb.writes if w[1] == "/lights/8/state"]) == before
    assert durable_restore_failures(slow) == [(op, "8")]
    assert [(o["light"], o["outcome"]) for o in restore_obligations(slow)] == [("8", "unknown_owner")]
    assert r.v2.store.op(op)["restore"]["8"] == "failed"



# ------------------------------------------------------------------ reconnect exhaustion fails closed
def _disconnected(r: ERig) -> tuple[StreamEngine, str]:
    slow = r.engine()
    slow._delays = (5.0, 5.0, 5.0)
    op = slow.start(CANDLE, LIGHTS, "ace")
    _wait(lambda: len(r.hub.packets) > 3)
    r.hub.refuse_handshake = 99
    _ours_off(r)
    _wait(lambda: r.v2.store.op(op)["state"] == "reconnecting")
    return slow, op


def _puts_to(r: ERig, lid: str) -> int:
    return len([w for w in r.wrig.fb.writes if w[1] == f"/lights/{lid}/state"])


@pytest.mark.parametrize("resumed", [False, True])
def test_disconnected_cleanup_never_writes_an_unmatched_light_and_offers_it_for_restore(
        erig: ERig, resumed: bool) -> None:
    """Unit level: after a drop, a light matching a sent frame or its pre-image is restored; a
    light matching nothing gets NO write, an `unknown_owner` obligation (source unknown), the restore-pending refusal names it with
    restore_pending:<light>, and the Restore endpoint seam puts its pre-image back and closes the obligation."""
    from hue_bridge_ui.stream.service import Obligations, restore_obligations
    r = erig
    pre = {lid: light_signature(r.light(lid)) for lid in LIGHTS}
    slow, op = _disconnected(r)
    # a successful reconnect must not forget that this run disconnected.
    if resumed:
        slow._state(slow._runs[op], "running")
    r.wrig.fb.dump["lights"]["23"]["state"].update({"on": True, "bri": 77, "colormode": "ct", "ct": 250})
    n23 = _puts_to(r, "23")
    out = slow.stop(op, "ace")
    assert _puts_to(r, "23") == n23 and r.light("23")["bri"] == 77  # zero PUTs to the unmatched light
    assert out == {"8": "ok", "23": "failed", "24": "ok"}
    recs = {x.payload["light"]: x.payload for x in r.v2.journal.records()
            if x.kind is HostKind.effect_restore and x.payload.get("op_id") == op and x.payload.get("phase") is None}
    assert recs["23"]["outcome"] == "unknown_owner" and recs["23"]["source"] == "unknown"
    assert recs["23"]["write"] is None and recs["23"]["verified"] is False
    assert recs["8"]["source"] == recs["24"]["source"] == "pre_image"
    doc = r.v2.store.op(op)
    assert doc["state"] == "closed" and doc["unknown_owner"] == ["23"]
    obl = restore_obligations(slow)
    assert [(o["light"], o["outcome"]) for o in obl] == [("23", "unknown_owner")]
    assert obl[0]["pre_image"] == pre["23"]
    with pytest.raises(WriteRefused) as e:
        slow.start(CANDLE, ("23",), "ace")
    assert e.value.reason == "restore_pending" and e.value.detail == "23"
    res = Obligations({B: slow}).restore(obl[0]["id"], "ace")
    assert res["result"] == "ok" and light_signature(r.light("23")) == pre["23"]
    assert restore_obligations(slow) == []


def test_disconnected_cleanup_restores_a_light_showing_our_last_frame(erig: ERig) -> None:
    """Control: the bridge's drop commit of a frame we sent (last_commanded, existing tolerance) is
    ours and is restored to its pre-image; no obligation."""
    from hue_bridge_ui.stream.service import restore_obligations
    r = erig
    pre = {lid: light_signature(r.light(lid)) for lid in LIGHTS}
    slow, op = _disconnected(r)
    run = slow._runs[op]
    x, y, bri = run.last_frame["8"]
    r.wrig.fb.dump["lights"]["8"]["state"].update({"on": True, "bri": int(round(bri)), "colormode": "xy",
                                                   "xy": [x, y]})
    out = slow.stop(op, "ace")
    assert out == {"8": "ok", "23": "ok", "24": "ok"} and _restored(r, pre)
    assert restore_obligations(slow) == []
    src = [x.payload.get("source") for x in r.v2.journal.records() if x.kind is HostKind.effect_restore
           and x.payload.get("op_id") == op and x.payload.get("light") == "8" and x.payload.get("phase") is None]
    assert src[-1] == "stream_frame"


def test_restore_ownership_check_follows_the_deferred_validation_reads(erig: ERig) -> None:
    """A foreign stream takes our lights during a `_light` GET of the post-attempt
    validation loop. The ownership read comes after that loop, right before the PUTs: preempted, nothing written,
    the unsent attempts cancelled (no obligation)."""
    from hue_bridge_ui.stream.service import restore_obligations
    r = erig
    slow, op = _disconnected(r)
    real_log, real_light = slow._log, slow._light
    armed: list[int] = []
    fired: list[int] = []

    def log(kind: HostKind, payload: Any) -> None:
        real_log(kind, payload)
        if kind is HostKind.effect_restore and payload.get("phase") == "attempt":
            armed.append(1)

    def light(lid: str) -> Any:
        body = real_light(lid)
        if armed and not fired:
            fired.append(1)
            _foreign_on(r, "sync", LIGHTS)
        return body
    slow._log = log  # type: ignore[method-assign]
    slow._light = light  # type: ignore[method-assign]
    n = _light_puts(r)
    from hue_bridge_ui.stream.engine import CleanupDeferred
    try:
        slow.stop(op, "ace")
    except CleanupDeferred:
        pass
    assert fired and _light_puts(r) == n
    assert r.v2.store.op(op)["close_reason"] == "preempted"
    assert restore_obligations(slow) == []


def test_restart_after_disconnect_preserves_unknown_owner_obligation(erig: ERig) -> None:
    """Replaying a reconnecting record must retain the disconnected cleanup contract after process death."""
    from hue_bridge_ui.stream.service import Obligations, restore_obligations
    r = erig
    slow, op = _disconnected(r)
    run = slow._runs[op]
    run.stop_evt.set()
    assert run.thread is not None
    run.thread.join(2)
    slow._runs.clear()
    r.wrig.fb.dump["lights"]["23"]["state"].update({"on": True, "bri": 77, "colormode": "ct", "ct": 250})
    before = _puts_to(r, "23")
    again = r.engine()
    assert again.reconcile() == [op]
    assert _puts_to(r, "23") == before
    obligations = restore_obligations(again)
    assert [(o["light"], o["outcome"]) for o in obligations] == [("23", "unknown_owner")]
    Obligations({B: again}).ack(obligations[0]["id"], "ace", "keep manual setting after restart")
    assert restore_obligations(again) == []


def test_obligation_holder_recheck_follows_its_fresh_light_read(erig: ERig, monkeypatch: pytest.MonkeyPatch) -> None:
    from hue_bridge_ui.stream.service import restore_obligations
    r = erig
    op = r.eng.start(CANDLE, ("23",), "ace")
    state = r.wrig.fb.dump["lights"]["23"]["state"]
    state["reachable"] = False
    assert r.eng.stop(op, "ace") == {"23": "failed"}
    state["reachable"] = True
    real = r.eng._light

    def light(lid: str) -> dict[str, Any]:
        body = real(lid)
        _foreign_on(r, "sync", ("23",))
        return body
    monkeypatch.setattr(r.eng, "_light", light)
    before = _puts_to(r, "23")
    with pytest.raises(WriteRefused, match="restore_not_safe"):
        r.eng.restore_obligation(op, "23", "ace")
    assert _puts_to(r, "23") == before and restore_obligations(r.eng)


@pytest.mark.parametrize("recovery", [False, True])
def test_inactive_without_reconnect_stays_fail_closed_after_cleanup_interruption(erig: ERig, recovery: bool) -> None:
    from hue_bridge_ui.stream.service import restore_obligations
    r = erig
    r.eng._supervise_s = 1000.0
    op = r.eng.start(CANDLE, ("23",), "ace")
    run = r.eng._runs[op]
    _wait(lambda: run.frames_sent > 2)
    run.stop_evt.set()
    run.thread.join(2)
    _ours_off(r)
    r.wrig.fb.dump["lights"]["23"]["state"].update(bri=77, ct=250, colormode="ct")

    def kill(name: str) -> None:
        if name == "after_stop_put":
            raise Kill("cleanup interrupted")
    r.eng._boundary = kill
    with pytest.raises(Kill):
        r.eng.stop(op, "ace")
    before = _puts_to(r, "23")
    if recovery:
        r.eng._runs.clear()
        eng = r.engine()
        assert eng.reconcile() == [op]
    else:
        eng = r.eng
        eng._boundary = lambda name: None
        eng.stop(op, "ace")
    assert _puts_to(r, "23") == before
    assert [(o["light"], o["outcome"]) for o in restore_obligations(eng)] == [("23", "unknown_owner")]


def test_final_verification_timeout_never_promotes_a_cached_match(erig: ERig, monkeypatch: pytest.MonkeyPatch) -> None:
    r = erig
    op = r.eng.start(CANDLE, ("23",), "ace")
    real = r.eng._light
    reads = []

    def light(lid: str) -> Any:
        reads.append(lid)
        if len(reads) == 4:  # preflight, pre-send, matching readback, final verification
            r.wrig.fb.dump["lights"][lid]["state"].update(bri=77)
            raise TimeoutError("final verification GET")
        return real(lid)
    with monkeypatch.context() as mp:
        mp.setattr(r.eng, "_light", light)
        with pytest.raises(Exception):
            r.eng.stop(op, "ace")
    records = [x.payload for x in r.v2.journal.records()
               if x.kind is HostKind.effect_restore and x.payload.get("op_id") == op]
    assert len(reads) == 4
    assert records[-1]["verified"] is False
    r.eng.retry_pending()
    from hue_bridge_ui.stream.service import restore_obligations
    assert r.light("23")["bri"] == 77
    assert r.v2.store.op(op)["restore"]["23"] == "failed"
    assert [o["light"] for o in restore_obligations(r.eng)] == ["23"]


def test_group_membership_rechecked_after_intent_fsync(erig: ERig, monkeypatch: pytest.MonkeyPatch) -> None:
    from hue_bridge_ui.control import DirectControl
    from hue_bridge_ui.writer.errors import WriteFailed
    from hue_bridge_ui.core.receipts import RecordKind
    r = erig
    op = r.eng.start(CANDLE, ("8",), "ace")
    real = r.wrig.w._log
    fired = []

    def log(kind: Any, payload: Any) -> None:
        real(kind, payload)
        if kind is RecordKind.intent and payload.get("path") == "/groups/90/action":
            r.wrig.fb.dump["groups"]["90"]["lights"].append("8")
            fired.append(True)
    monkeypatch.setattr(r.wrig.w, "_log", log)
    before = len(r.wrig.fb.writes)
    with pytest.raises(WriteFailed, match="group_membership_changed"):
        DirectControl({B: r.wrig.w}, principal="ace").set_group(B, "90", bri=10)
    assert fired and not any(w[1] == "/groups/90/action" for w in r.wrig.fb.writes[before:])
    monkeypatch.undo()
    r.eng.stop(op, "ace")


def test_verification_record_rechecks_a_light_after_other_records_fsync(erig: ERig) -> None:
    from hue_bridge_ui.stream.service import restore_obligations
    r = erig
    op = r.eng.start(CANDLE, LIGHTS, "ace")

    def boundary(name: str) -> None:
        if name == "restore_1":
            r.wrig.fb.dump["lights"]["23"]["state"]["reachable"] = False
    r.eng._boundary = boundary
    assert r.eng.stop(op, "ace")["23"] == "failed"
    assert any(o["light"] == "23" for o in restore_obligations(r.eng))


def test_ack_rejects_an_inflight_restore_attempt(erig: ERig) -> None:
    from hue_bridge_ui.stream.service import Obligations
    r = erig
    op = r.eng.start(CANDLE, ("23",), "ace")
    run = r.eng._runs[op]
    run.stop_evt.set()
    assert run.thread is not None
    run.thread.join(2)
    r.eng._state(run, "stopping")
    r.eng._log(HostKind.effect_restore, {"op_id": op, "light": "23", "result": "failed",
                                        "verified": False, "phase": "attempt"})
    with pytest.raises(ValueError, match="still in cleanup"):
        Obligations({B: r.eng}).ack(f"{op}-23", "ace", "do not acknowledge a pending write")
    r.eng.stop(op, "ace")


def test_failed_sends_before_first_reconnect_preserve_manual_state(erig: ERig) -> None:
    from hue_bridge_ui.stream.service import restore_obligations
    r = erig
    r.eng._supervise_s = 1000.0
    op = r.eng.start(CANDLE, ("23",), "ace")
    run = r.eng._runs[op]
    _wait(lambda: run.frames_sent > 2)
    r.hub.blackhole = True
    _wait(lambda: run.send_errors > 2)
    _ours_off(r)
    r.wrig.fb.dump["lights"]["23"]["state"].update({"bri": 77, "ct": 250, "colormode": "ct"})
    before = _puts_to(r, "23")
    assert run.reconnects == 0 and run.last_successful_send_at is not None
    assert r.eng.stop(op, "ace") == {"23": "failed"}
    assert _puts_to(r, "23") == before
    assert restore_obligations(r.eng)[0]["outcome"] == "unknown_owner"


def test_stop_rechecks_holder_after_intent_fsync(erig: ERig, monkeypatch: pytest.MonkeyPatch) -> None:
    r = erig
    op = r.eng.start(CANDLE, ("23",), "ace")
    real = r.v2._log
    fired = []

    def log(kind: HostKind, payload: Any) -> None:
        real(kind, payload)
        if kind is HostKind.config_intent and payload.get("body") == {"action": "stop"}:
            _cfg(r)["active_streamer"] = {"rid": "foreign-app"}
            fired.append(True)
    monkeypatch.setattr(r.v2, "_log", log)
    before, lights = len(r.wrig.fb.v2_writes), _light_puts(r)
    r.eng.stop(op, "ace")
    assert fired and _stop_puts(r, before) == 0 and _light_puts(r) == lights
    assert r.v2.store.op(op)["close_reason"] == "preempted"


def test_gc_rechecks_victim_after_intent_fsync(erig: ERig, monkeypatch: pytest.MonkeyPatch) -> None:
    from hue_bridge_ui.core.address import Address
    from hue_bridge_ui.core.receipts import OpKind
    from hue_bridge_ui.writer.errors import WriteFailed
    from hue_bridge_ui.writer.writer import Op, Plan
    r = erig
    op = r.eng.start(CANDLE, ("23",), "ace")
    r.eng.stop(op, "ace")
    cfg = _cfg(r)
    cid = str(cfg["id"])
    real = r.v2._log

    def log(kind: HostKind, payload: Any) -> None:
        real(kind, payload)
        if kind is HostKind.config_intent and payload.get("method") == "DELETE":
            cfg.update(status="active", active_streamer={"rid": "foreign-app"})
    monkeypatch.setattr(r.v2, "_log", log)
    before = len(r.wrig.fb.v2_writes)
    with pytest.raises(WriteFailed, match="gc_victim_active"):
        r.v2.execute(Plan(B, "fx:cfg:gc", (Op(OpKind.delete, Address(CFG, cid), expect_tag=r.eng._tag_of(cfg)),)),
                     principal="ace", confirm=f"delete /clip/v2/resource/entertainment_configuration/{cid}")
    assert not any(w[0] == "DELETE" for w in r.wrig.fb.v2_writes[before:])
    cfg.update(status="inactive", active_streamer=None)


@pytest.mark.parametrize("when", ["before_put", "after_put", "obligation"])
def test_unreachable_cached_preimage_never_verifies_restore(erig: ERig, monkeypatch: pytest.MonkeyPatch,
                                                           when: str) -> None:
    from hue_bridge_ui.stream.service import restore_obligations
    r = erig
    op = r.eng.start(CANDLE, ("23",), "ace")
    state = r.wrig.fb.dump["lights"]["23"]["state"]
    real_sleep = r.eng._sleep
    if when == "after_put":
        def sleep(seconds: float) -> None:
            real_sleep(seconds)
            state["reachable"] = False
        monkeypatch.setattr(r.eng, "_sleep", sleep)
    else:
        state["reachable"] = False
    before = _puts_to(r, "23")
    assert r.eng.stop(op, "ace") == {"23": "failed"}
    assert restore_obligations(r.eng)
    if when != "after_put":
        assert _puts_to(r, "23") == before
    if when == "obligation":
        before = _puts_to(r, "23")
        assert r.eng.restore_obligation(op, "23", "ace")["result"] == "failed"
        assert _puts_to(r, "23") == before and restore_obligations(r.eng)


# ------------------------------------------------------------------ every act goes through the one recheck entry
def test_write_many_rechecks_permission_per_light_before_each_send() -> None:
    """`allowed()` is true when the batch starts; the first send revokes it. The
    remaining worker re-checks immediately before its own PUT: refused (a WriteRefused in the batch result), unsent."""
    from hue_bridge_ui.writer.restore import RestoreHandle
    flag = {"allowed": True}
    sent: list[str] = []
    first_sent = threading.Event()
    calls = [0]
    gate = threading.Lock()

    def allowed() -> bool:
        with gate:
            calls[0] += 1
            n = calls[0]
        if n >= 3:  # the second worker's check happens after the first worker's send
            first_sent.wait(2.0)
        return flag["allowed"]

    def send(method: str, path: str, body: Any, *, locked: bool = False) -> Any:
        sent.append(path)
        flag["allowed"] = False  # e.g. the op was preempted while the batch ran
        first_sent.set()
        return []
    h = RestoreHandle("op_x", frozenset({"8", "23"}), send, allowed)
    out = h.write_many({"8": {"on": False}, "23": {"on": False}})
    assert len(sent) == 1
    refused = [lid for lid, e in out.items() if isinstance(e, WriteRefused)]
    assert len(refused) == 1 and f"/lights/{refused[0]}/state" not in sent
    assert out[refused[0]].code is Code.HOST_OP_ACTIVE  # type: ignore[union-attr]


def test_restore_never_records_ok_when_another_app_takes_a_light_during_settle(erig: ERig) -> None:
    """The restore PUT lands; another app activates a configuration containing light 8
    during the settle; REST still reads the pre-image. The holder is re-observed immediately before each `verified`
    record: 8 is not claimed restored (failed, verified false, an open obligation); 23/24 are untouched by it."""
    from hue_bridge_ui.stream.service import restore_obligations
    r = erig
    op = r.eng.start(CANDLE, LIGHTS, "ace")
    _wait(lambda: len(r.hub.packets) > 3)
    real_sleep = r.eng._sleep

    def sleep(s: float) -> None:
        real_sleep(s)
        if "sync" not in r.wrig.fb.v2_configs:
            _foreign_on(r, "sync", ("8",))
    r.eng._sleep = sleep
    try:
        res = r.eng.stop(op, "ace")
    finally:
        r.eng._sleep = real_sleep
    assert res == {"8": "failed", "23": "ok", "24": "ok"}
    last = [x.payload for x in r.v2.journal.records()
            if x.kind is HostKind.effect_restore and x.payload.get("light") == "8"][-1]
    assert last["result"] == "failed" and last["verified"] is False
    assert [o["light"] for o in restore_obligations(r.eng)] == ["8"]
    r.wrig.fb.v2_configs.pop("sync", None)


def test_obligation_restore_never_records_restored_when_taken_during_settle(
        erig: ERig, monkeypatch: pytest.MonkeyPatch) -> None:
    """The obligation site: the in-server retry's readback matches but another app took light 8 during
    the settle. No `restored` event (it would clear the obligation for good): `retry_failed`, still outstanding."""
    from hue_bridge_ui.stream.service import obligation_events, restore_obligations
    r = erig
    op = r.eng.start(CANDLE, LIGHTS, "ace")
    _wait(lambda: len(r.hub.packets) > 3)
    with pytest.MonkeyPatch.context() as mp:
        _light8_never_restores(r, mp)
        r.eng.stop(op, "ace")
    assert [o["light"] for o in restore_obligations(r.eng)] == ["8"]
    real_sleep = r.eng._sleep

    def sleep(s: float) -> None:
        real_sleep(s)
        if "sync" not in r.wrig.fb.v2_configs:
            _foreign_on(r, "sync", ("8",))
    monkeypatch.setattr(r.eng, "_sleep", sleep)
    try:  # the retry's own pre-PUT holder check then refuses the second attempt: either way, never `restored`
        assert r.eng.restore_obligation(op, "8", "ace")["result"] == "failed"
    except WriteRefused as e:
        assert e.reason == "restore_not_safe"
    assert any(w[1] == "/lights/8/state" for w in r.wrig.fb.writes)  # the first attempt's PUT did go out
    assert not any(e.get("event") == "restored" for e in obligation_events(r.eng))
    assert [o["light"] for o in restore_obligations(r.eng)] == ["8"]
    r.wrig.fb.v2_configs.pop("sync", None)


def test_a_raising_writer_alert_never_replaces_the_write_failure(erig: ERig, monkeypatch: pytest.MonkeyPatch) -> None:
    """The writer's alert sites: a notification backend that raises during the write_failed path must
    not replace the WriteFailed (and the receipt that closes the plan) with its own exception."""
    from hue_bridge_ui.control import DirectControl
    from hue_bridge_ui.core.receipts import RecordKind
    from hue_bridge_ui.writer.errors import WriteFailed
    r = erig
    op = r.eng.start(CANDLE, ("8",), "ace")
    real = r.wrig.w._log

    def log(kind: Any, payload: Any) -> None:
        real(kind, payload)
        if kind is RecordKind.intent and payload.get("path") == "/groups/90/action":
            r.wrig.fb.dump["groups"]["90"]["lights"].append("8")

    def alert(k: str, b: str, d: str) -> None:
        raise RuntimeError("alert backend down")
    monkeypatch.setattr(r.wrig.w, "_log", log)
    monkeypatch.setattr(r.wrig.w, "_alert", alert)
    with pytest.raises(WriteFailed, match="group_membership_changed"):
        DirectControl({B: r.wrig.w}, principal="ace").set_group(B, "90", bri=10)
    monkeypatch.undo()
    r.eng.stop(op, "ace")


def test_a_later_verification_failure_never_reopens_a_durably_restored_light(
        erig: ERig, monkeypatch: pytest.MonkeyPatch) -> None:
    """8 is journaled `ok`; the user then changes 8; 23's final verification read
    raises. The exception path writes fallback records only for unfinished lights: 8's completed restore stands (no
    later `failed` that would make recovery replay its old pre-image over the user's change)."""
    r = erig
    op = r.eng.start(CANDLE, LIGHTS, "ace")
    _wait(lambda: len(r.hub.packets) > 3)
    real = r.eng._verified_now

    def verified_now(cid: Any, light: str, pre: Any, gamut: Any = None) -> Any:
        if light == "23":
            r.wrig.fb.dump["lights"]["8"]["state"]["bri"] = 9  # the user, after 8's ok is durable
            raise TimeoutError("final verification GET")
        return real(cid, light, pre, gamut)
    monkeypatch.setattr(r.eng, "_verified_now", verified_now)
    with pytest.raises(TimeoutError):
        r.eng.stop(op, "ace")
    monkeypatch.undo()
    eight = [x.payload for x in r.v2.journal.records()
             if x.kind is HostKind.effect_restore and x.payload.get("light") == "8" and x.payload.get("phase") != "attempt"]
    assert eight and eight[-1]["result"] == "ok"
    assert r.v2.store.op(op)["restore"]["8"] == "ok"
    twenty_three = [x.payload for x in r.v2.journal.records()
                    if x.kind is HostKind.effect_restore and x.payload.get("light") == "23"]
    assert twenty_three[-1]["result"] == "failed" and twenty_three[-1]["verified"] is False
    r.eng.retry_pending()
    assert r.light("8")["bri"] == 9  # the user's change is never overwritten
