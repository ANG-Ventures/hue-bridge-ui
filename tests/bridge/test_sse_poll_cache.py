"""SSE consumer, poll loop (apiversion pin, whitelist refresh), cache rebuild (a restart renders from the cache)."""

from __future__ import annotations

import errno
import json
import socket
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest

from hue_bridge_ui.bridge.cache import ResourceCache, bri_from_pct
from hue_bridge_ui.bridge.client import ReadOnlyBridgeClient
from hue_bridge_ui.bridge.poll import POLL_CLASSES, ApiVersionError, Poller, check_apiversion
from hue_bridge_ui.bridge.sse import SSEConsumer, SSEState, parse_stream
from tests._fixtures import IPS, load_v1
from tests.conftest import Live


def _client(lv: Live, **kw: Any) -> ReadOnlyBridgeClient:
    return ReadOnlyBridgeClient("127.0.0.1", lv.bridge_id, lv.keyfile, ca_path=lv.pki.ca, port=lv.port, **kw)


# ---------------------------------------------------------------- parse / mapping

def test_parse_stream_keepalive_and_frames() -> None:
    lines = [": hi", "", "id: 1:0", 'data: [{"type":"update","data":[]}]', "", "data: {bad", ""]
    assert list(parse_stream(lines)) == [("keepalive", None), ("event", [{"type": "update", "data": []}]),
                                         ("bad", "{bad")]


def test_bri_mapping_matches_baseline_pairs() -> None:
    n = 0
    for ip in IPS:
        v1 = load_v1(ip)
        v2 = json.loads((Path(__file__).resolve().parents[1] / "fixtures" / "house-a" / ip /
                         "v2_all.json").read_text())
        for r in v2["data"]:
            if r["type"] == "light" and "dimming" in r:
                bri = v1["lights"].get(r["id_v1"].rsplit("/", 1)[1], {}).get("state", {}).get("bri")
                if bri is not None:
                    assert bri_from_pct(r["dimming"]["brightness"]) == bri, (ip, r["id_v1"], bri)
                    n += 1
    assert n >= 50  # every dimmable light of the 10-19 baseline, v1 and v2 read together


def test_bri_mapping_round_trips_every_value() -> None:
    for bri in range(1, 255):
        assert bri_from_pct(round((bri - 1) / 253 * 100, 2)) == bri


# ---------------------------------------------------------------- apiversion

def test_apiversion_pin() -> None:
    assert check_apiversion("B", "1.78.0", "1.78.") == "1.78.0"
    for bad in ("1.77.9", "1.79.0", "", None, "2.0"):
        with pytest.raises(ApiVersionError):
            check_apiversion("B", bad, "1.78.")


def test_apiversion_with_a_non_ascii_digit_is_refused() -> None:
    """"²" passes str.isdigit() but int() raises; the bridge is refused, not a ValueError."""
    with pytest.raises(ApiVersionError):
        check_apiversion("X", "1.78.\u00b2", ">=1.78.0")


def test_startup_refused_on_apiversion_mismatch(live: Live, tmp_path: Path) -> None:
    live.fb.dump["config"]["apiversion"] = "1.77.0"  # below the default floor (>=1.78.0)
    p = Poller(_client(live), ResourceCache(tmp_path / "c.db"))
    with pytest.raises(ApiVersionError):
        p.startup()


def test_startup_pin_is_configurable(live: Live, tmp_path: Path) -> None:
    live.fb.dump["config"]["apiversion"] = "1.79.0"
    Poller(_client(live), ResourceCache(tmp_path / "c.db"), pin="1.79.").startup()


# ---------------------------------------------------------------- poll + cache

def test_startup_rebuilds_cache_and_poll_refreshes_whitelist(live: Live, tmp_path: Path) -> None:
    cache = ResourceCache(tmp_path / "c.db")
    c = _client(live)
    p = Poller(c, cache)
    p.startup()
    assert len(cache.items(live.bridge_id, "lights")) == len(live.fb.dump["lights"])
    assert cache.meta[live.bridge_id].capabilities is not None
    # a new foreign key appears in the whitelist and owns a new rule: the next poll tokenises it
    from tests.fakebridge import synthetic_key
    newcomer = synthetic_key()
    live.fb.dump["config"]["whitelist"][newcomer] = {"name": "someapp#x"}
    live.fb.dump["rules"]["999"] = {**live.fb.dump["rules"]["1"], "owner": newcomer}
    n_config = sum(1 for m, path in live.fb.calls if path.endswith("/config"))
    assert p.poll_once()
    assert sum(1 for m, path in live.fb.calls if path.endswith("/config")) == n_config + 1
    owner = cache.get(live.bridge_id, "rules", "999")["owner"]  # type: ignore[index]
    assert owner.startswith("key:") and newcomer not in owner
    polled = {path.rsplit("/", 1)[1] for _, path in live.fb.calls if path.count("/") == 3}
    assert set(POLL_CLASSES) <= polled
    assert all(m == "GET" for m, _ in live.fb.calls)


def test_cache_persists_and_rebuilds(live: Live, tmp_path: Path) -> None:
    db = tmp_path / "c.db"
    cache = ResourceCache(db)
    Poller(_client(live), cache).startup()
    cache.close()
    warm = ResourceCache(db)
    assert warm.load_persisted() > 0
    assert warm.meta[live.bridge_id].reachable is False  # nothing reachable until re-read
    blob = db.read_bytes()
    assert live.ours.encode() not in blob and live.foreign.encode() not in blob
    # drop the cache file entirely -> restart -> renders from the bridges
    warm.close()
    db.unlink()
    fresh = ResourceCache(db)
    Poller(_client(live), fresh).startup()
    assert fresh.items(live.bridge_id, "rules")


def test_poll_failure_alerts(live: Live, tmp_path: Path) -> None:
    alerts: list[str] = []
    cache = ResourceCache(tmp_path / "c.db")
    c = _client(live)
    p = Poller(c, cache, alert=lambda k, b, d: alerts.append(k))
    p.startup()
    c._base = "https://127.0.0.1:1"  # bridge goes away
    for _ in range(3):
        assert not p.poll_once()
    assert alerts == ["bridge_unreachable", "poll_failing"]
    assert cache.meta[live.bridge_id].reachable is False
    assert cache.items(live.bridge_id, "lights")  # last view still served


def test_apiversion_drift_alerts(live: Live, tmp_path: Path) -> None:
    alerts: list[str] = []
    p = Poller(_client(live), ResourceCache(tmp_path / "c.db"), alert=lambda k, b, d: alerts.append(k))
    p.startup()
    live.fb.dump["config"]["apiversion"] = "2.0.0"  # outside the default pin (1.x at or above 1.78.0)
    p.poll_once()
    assert "apiversion_drift" in alerts


# ---------------------------------------------------------------- SSE end to end

def _wait(pred: Any, t: float = 5.0) -> bool:
    end = time.monotonic() + t
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.02)
    return False


def test_sse_event_updates_cache(live: Live, tmp_path: Path) -> None:
    cache = ResourceCache(tmp_path / "c.db")
    c = _client(live)
    Poller(c, cache).startup()
    resyncs: list[str] = []
    sse = SSEConsumer(c, cache.apply_event, lambda b, r: resyncs.append(r))
    sse.start()
    assert _wait(lambda: sse.health.state is SSEState.connected and sse.health.keepalives == 1)
    live.fb.apply_put("8", {"bri": 77, "on": True})
    assert _wait(lambda: (cache.get(live.bridge_id, "lights", "8") or {}).get("state", {}).get("bri") == 77)
    meta = cache.get(live.bridge_id, "lights", "8")["_hue_bridge_ui"]  # type: ignore[index]
    assert meta["via"] == "sse" and meta["creationtime"].endswith("Z")
    assert resyncs == []
    sse.stop()


def test_sse_no_keepalive_is_a_stall_with_alert(live: Live, tmp_path: Path) -> None:
    """A stream that never delivers `: hi` is not proven: stall -> alert + resync, then reconnect."""
    live.fb.send_keepalive = False
    cache = ResourceCache(tmp_path / "c.db")
    c = _client(live)
    Poller(c, cache).startup()
    alerts: list[str] = []
    resyncs: list[str] = []
    sse = SSEConsumer(c, cache.apply_event, lambda b, r: resyncs.append(r),
                      alert=lambda k, b, d: alerts.append(k), stall_after=0.5, backoff_max=0.2)
    sse.start()
    assert _wait(lambda: "sse_stalled" in alerts, 5)
    assert any(r.startswith("stalled") for r in resyncs)
    assert _wait(lambda: sse.health.reconnects >= 1 and "reconnected" in resyncs, 5)
    sse.stop()


def test_sse_quiet_after_keepalive_is_not_reproven(live: Live, tmp_path: Path) -> None:
    """Measured bridge behaviour: one `: hi`, then silence while the house is idle. Silence on a
    proven stream is not a fault (TCP keepalive finds a dead peer): no reconnect, no resync, no
    alert, however long it lasts past stall_after."""
    cache = ResourceCache(tmp_path / "c.db")
    c = _client(live)
    Poller(c, cache).startup()
    alerts: list[str] = []
    resyncs: list[str] = []
    sse = SSEConsumer(c, cache.apply_event, lambda b, r: resyncs.append(r),
                      alert=lambda k, b, d: alerts.append(k), stall_after=0.4, backoff_max=0.2)
    sse.start()
    assert _wait(lambda: sse.health.keepalives == 1)
    time.sleep(1.5)  # > 3 x stall_after of silence
    h = sse.health
    assert (h.state, h.reconnects, h.idle_reproofs, h.keepalives) == (SSEState.connected, 0, 0, 1)
    assert resyncs == [] and alerts == [] and h.stalls == 0
    # and events still flow on the quiet stream
    live.fb.apply_put("8", {"bri": 99})
    assert _wait(lambda: (cache.get(live.bridge_id, "lights", "8") or {}).get("state", {}).get("bri") == 99)
    sse.stop()


def test_sse_backstop_reproof_is_not_a_reconnect(live: Live, tmp_path: Path) -> None:
    """The long backstop (reproof_after) still re-proves a silent stream, counted as idle_reproofs
    only: `reconnects` stays 0 so the health page does not read as flapping."""
    cache = ResourceCache(tmp_path / "c.db")
    c = _client(live)
    Poller(c, cache).startup()
    alerts: list[str] = []
    resyncs: list[str] = []
    sse = SSEConsumer(c, cache.apply_event, lambda b, r: resyncs.append(r),
                      alert=lambda k, b, d: alerts.append(k), stall_after=0.4, reproof_after=0.5,
                      backoff_max=0.2)
    sse.start()
    assert _wait(lambda: sse.health.idle_reproofs >= 2 and sse.health.keepalives >= 3, 6)
    assert sse.health.reconnects == 0
    assert alerts == [] and sse.health.stalls == 0
    assert resyncs and all(r == "reconnected" for r in resyncs)
    sse.stop()


def test_sse_socket_error_after_keepalive_reconnects_and_resyncs() -> None:
    """A dead peer (TCP keepalive failure) surfaces as a read error: reconnect + resync."""
    holder: list[SSEConsumer] = []
    resyncs: list[str] = []
    calls: list[dict[str, Any]] = []

    class Flaky:
        bridge_id = "B"

        @contextmanager
        def eventstream(self, read_timeout: float | None = None,
                        first_line_timeout: float | None = None) -> Iterator[Iterator[str]]:
            calls.append({"read_timeout": read_timeout, "first_line_timeout": first_line_timeout})
            if len(calls) >= 2:
                holder[0].stop()

            def lines() -> Iterator[str]:
                yield ": hi"
                yield ""
                # what httpcore raises when TCP keepalive gives up: recv -> ETIMEDOUT, mapped to ReadTimeout
                try:
                    raise OSError(errno.ETIMEDOUT, "Connection timed out")
                except OSError as e:
                    raise httpx.ReadTimeout(str(e)) from e
            yield lines()

    sse = SSEConsumer(Flaky(), lambda b, e: None, lambda b, r: resyncs.append(r), backoff_max=0.0)
    holder.append(sse)
    sse.run()
    assert len(calls) == 2 and sse.health.reconnects >= 1 and sse.health.idle_reproofs == 0
    assert resyncs == ["reconnected"] and sse.health.last_error == "ReadTimeout"
    # a proven stream reads with the long backstop, never stall_after
    assert calls[0]["read_timeout"] > sse.stall_after
    assert calls[0]["first_line_timeout"] == sse.stall_after


@pytest.mark.parametrize("linux", [True, False])
def test_keepalive_idle_constant_is_portable(linux: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    import runpy
    import hue_bridge_ui.bridge.client as client

    monkeypatch.setattr(socket, "TCP_KEEPIDLE", 101 if linux else None, raising=False)
    monkeypatch.setattr(socket, "TCP_KEEPALIVE", 102, raising=False)
    options = runpy.run_path(client.__file__)["KEEPALIVE_SOCKET_OPTIONS"]
    assert options == [
        (socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1),
        (socket.IPPROTO_TCP, 101 if linux else 102, 20),
        (socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, 5),
        (socket.IPPROTO_TCP, socket.TCP_KEEPCNT, 3),
    ]


def test_eventstream_socket_has_tcp_keepalive(live: Live, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The eventstream connection's real socket carries SO_KEEPALIVE + idle/interval/count."""
    c = _client(live)
    Poller(c, ResourceCache(tmp_path / "c.db")).startup()
    made: list[int] = []
    real = socket.create_connection

    def spy(*a: Any, **kw: Any) -> socket.socket:
        s = real(*a, **kw)
        made.append(s.fileno())  # TLS wrap detaches this object; the fd lives on in the SSL socket
        return s
    monkeypatch.setattr(socket, "create_connection", spy)
    sse = SSEConsumer(c, lambda b, e: None, lambda b, r: None)
    sse.start()
    try:
        assert _wait(lambda: sse.health.keepalives == 1)
        assert len(made) == 1
        s = socket.fromfd(made[0], socket.AF_INET, socket.SOCK_STREAM)
        idle = getattr(socket, "TCP_KEEPIDLE", None) or socket.TCP_KEEPALIVE  # Linux | macOS
        try:
            assert s.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE) != 0
            assert s.getsockopt(socket.IPPROTO_TCP, idle) == 20
            assert s.getsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL) == 5
            assert s.getsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPCNT) == 3
        finally:
            s.close()
    finally:
        sse.stop()


def test_sse_disconnect_alert_after_bound() -> None:
    """Down for > stall_after (60 s on an injected clock) -> exactly one sse_disconnected alert."""
    t = [0.0]
    alerts: list[str] = []
    holder: list[SSEConsumer] = []

    class Dead:
        bridge_id = "B"
        attempts = 0

        def eventstream(self, read_timeout: float | None = None, first_line_timeout: float | None = None) -> Any:
            Dead.attempts += 1
            t[0] += 10.0  # each failed connect costs 10 s of bridge time
            if Dead.attempts >= 12:
                holder[0].stop()
            raise OSError("down")

    sse = SSEConsumer(Dead(), lambda b, e: None, lambda b, r: None, alert=lambda k, b, d: alerts.append(k),
                      stall_after=60, clock=lambda: t[0], backoff_max=0.0)
    holder.append(sse)
    sse.run()
    assert Dead.attempts == 12
    assert alerts.count("sse_disconnected") == 1
    assert sse.health.state is SSEState.disconnected


def test_apply_event_ignores_non_light_and_unknown() -> None:
    cache = ResourceCache(":memory:")
    cache.rebuild("B", {"lights": {"1": {"state": {"on": False, "bri": 10}}}}, classes=("lights",))
    assert cache.apply_event("B", {"type": "update", "data": [{"type": "grouped_light", "id_v1": "/groups/1"}]}) == 0
    assert cache.apply_event("B", {"type": "update", "data": [{"type": "light", "id_v1": "/lights/9"}]}) == 0
    assert cache.apply_event("B", {"type": "update", "creationtime": "2026-10-26T00:00:00Z",
                                   "data": [{"type": "light", "id_v1": "/lights/1", "on": {"on": True}}]}) == 1
    assert cache.get("B", "lights", "1")["state"]["on"] is True  # type: ignore[index]
