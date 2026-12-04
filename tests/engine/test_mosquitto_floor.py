"""The protocol floor against a REAL mosquitto: no Z2M, no Zigbee.

A disposable `eclipse-mosquitto:2` container on loopback with the GENERATED engine ACL (`acl_lines()`) plus the
`z2m` user's write grant. Runs where docker is available, or from an unpacked mosquitto .deb when
`HUE_BRIDGE_UI_MOSQUITTO_ROOT` is set (CI: `.github/ci/mosquitto.sh`); skipped elsewhere with the reason printed, never
silently green: `HUE_BRIDGE_UI_REQUIRE_MOSQUITTO=1` turns a skip into a failure (CI sets it).

  * publish door: random topics/bodies through the engine's own `Publisher` over a real paho connection -> a subscriber
    sees exactly the permitted shapes; `bridge/request/permit_join` -> PUBLISH_REFUSED; the same publish sent RAW
    with the engine's credentials is dropped by the ACL (subscriber sees nothing).
  * forged publishes: a device `action`, `bridge/devices` and a retained `bridge/state offline` published by the engine's user or
    any other non-`z2m` user are dropped: 0 fire records, transport stays up.
  * clean session: the engine connects clean (no queued delivery from a prior session); a DUP redelivery within 2 s fires once.
"""

from __future__ import annotations

import json
import os
import random
import shutil
import socket
import subprocess
import threading
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from hue_bridge_ui.engine.mqtt import DEFAULT_BASE, Z2M_SET_KEYS, acl_lines

if os.environ.get("HUE_BRIDGE_UI_REQUIRE_MOSQUITTO") == "1":
    import paho.mqtt.client as paho  # a required floor run fails collection without paho, never skips
else:
    paho = pytest.importorskip("paho.mqtt.client")
from paho.mqtt.enums import CallbackAPIVersion  # noqa: E402

IMAGE = "eclipse-mosquitto:2"
LIGHT = "0x0017880100000008"
DIMMER = "0x0017880100000d01"
PW = {"engine": "e-" + uuid.uuid4().hex[:8], "z2m": "z-" + uuid.uuid4().hex[:8], "other": "o-" + uuid.uuid4().hex[:8]}


def _docker() -> str | None:
    d = shutil.which("docker") or next((x for x in ("/usr/local/bin/docker", "/usr/bin/docker") if Path(x).exists()), None)
    if d is None:
        return None
    r = subprocess.run([d, "image", "inspect", IMAGE], capture_output=True)
    return d if r.returncode == 0 else None


@dataclass
class Broker:
    host: str
    port: int


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _native_broker(root: Path, cfg: Path, acl: list[str]) -> Iterator[Broker]:
    """The same broker config run from an unpacked mosquitto .deb (`HUE_BRIDGE_UI_MOSQUITTO_ROOT`, set by
    `.github/ci/mosquitto.sh` on the CI runners, which have no docker socket)."""
    env = {**os.environ, "LD_LIBRARY_PATH": str(root / "usr/lib/x86_64-linux-gnu")}
    (cfg / "acl").write_text("\n".join(acl) + "\n")
    pw = cfg / "passwd"
    pw.touch(mode=0o600)
    for u, p in PW.items():
        subprocess.run([str(root / "usr/bin/mosquitto_passwd"), "-b", str(pw), u, p], env=env, check=True,
                       capture_output=True)
    for f in (pw, cfg / "acl"):
        f.chmod(0o600)
    port = _free_port()
    (cfg / "mosquitto.conf").write_text(f"listener {port} 127.0.0.1\nallow_anonymous false\npassword_file {pw}\n"
                                        f"acl_file {cfg / 'acl'}\npersistence false\nlog_dest stdout\n")
    proc = subprocess.Popen([str(root / "usr/sbin/mosquitto"), "-c", str(cfg / "mosquitto.conf")], env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(100):
            try:
                socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
                break
            except OSError:
                assert proc.poll() is None, f"native mosquitto exited rc={proc.returncode}"
                time.sleep(0.1)
        time.sleep(0.5)
        yield Broker("127.0.0.1", port)
    finally:
        proc.terminate()
        proc.wait(10)


@pytest.fixture(scope="module")
def broker(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Broker]:
    root = os.environ.get("HUE_BRIDGE_UI_MOSQUITTO_ROOT")
    if root:
        acl = acl_lines(DEFAULT_BASE) + ["", "user z2m", f"topic readwrite {DEFAULT_BASE}/#", "", "user other",
                                         f"topic read {DEFAULT_BASE}/#"]
        yield from _native_broker(Path(root), tmp_path_factory.mktemp("mosq"), acl)
        return
    found = _docker()
    if found is None:
        msg = f"docker or image {IMAGE} unavailable: the mosquitto floor did not run"
        if os.environ.get("HUE_BRIDGE_UI_REQUIRE_MOSQUITTO") == "1":
            pytest.fail(msg)
        pytest.skip(msg)
    d: str = found
    cfg = tmp_path_factory.mktemp("mosq")
    cfg.chmod(0o755)
    acl = acl_lines(DEFAULT_BASE) + ["", "user z2m", f"topic readwrite {DEFAULT_BASE}/#", "", "user other",
                                     f"topic read {DEFAULT_BASE}/#"]
    (cfg / "acl").write_text("\n".join(acl) + "\n")
    (cfg / "mosquitto.conf").write_text("listener 1883 0.0.0.0\nallow_anonymous false\npassword_file /m/passwd\n"
                                        "acl_file /m/acl\npersistence false\nlog_dest stdout\n")
    for f in cfg.iterdir():
        f.chmod(0o644)
    port = _free_port()
    name = f"hue-bridge-ui-mosq-{uuid.uuid4().hex[:8]}"
    users = "; ".join(f"mosquitto_passwd -b /tmp/passwd {u} {p}" for u, p in PW.items())
    script = (f"cp /m/mosquitto.conf /m/acl /tmp/ && touch /tmp/passwd && chmod 0700 /tmp/passwd && {users} && "
              "sed -i s#/m/#/tmp/#g /tmp/mosquitto.conf && chown mosquitto /tmp/passwd /tmp/acl && "
              "exec mosquitto -c /tmp/mosquitto.conf")
    subprocess.run([d, "run", "-d", "--rm", "--name", name, "-p", f"127.0.0.1:{port}:1883", "-v", f"{cfg}:/m:ro",
                    IMAGE, "sh", "-c", script], check=True, capture_output=True)
    try:
        for _ in range(100):
            try:
                socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
                break
            except OSError:
                time.sleep(0.1)
        time.sleep(0.5)
        yield Broker("127.0.0.1", port)
    finally:
        subprocess.run([d, "rm", "-f", name], capture_output=True)


class Client:
    """A plain paho client recording everything it receives."""

    def __init__(self, b: Broker, user: str, *, sub: str | None = None, clean: bool = True, cid: str | None = None):
        self.got: list[tuple[str, bytes, bool, bool]] = []
        self.up = threading.Event()
        self.c = paho.Client(CallbackAPIVersion.VERSION2, client_id=cid or f"t-{uuid.uuid4().hex[:8]}",
                             clean_session=clean, protocol=paho.MQTTv311)
        self.c.username_pw_set(user, PW[user])
        def on_connect(cl: Any, ud: Any, fl: Any, rc: Any, pr: Any = None) -> None:
            if sub:
                cl.subscribe(sub, qos=1)
            self.up.set()
        self.c.on_connect = on_connect
        self.c.on_message = lambda cl, ud, m: self.got.append((m.topic, bytes(m.payload), m.retain, m.dup))
        self.c.connect(b.host, b.port, 30)
        self.c.loop_start()
        assert self.up.wait(10), "connect"
        time.sleep(0.3)

    def pub(self, topic: str, body: Any, *, retain: bool = False, qos: int = 1) -> None:
        self.c.publish(topic, json.dumps(body).encode(), qos=qos, retain=retain).wait_for_publish(5)

    def close(self) -> None:
        self.c.loop_stop()
        self.c.disconnect()


def _engine(b: Broker, user: str = "engine") -> Any:
    """The engine over a real PahoTransport, against the real broker; device table = one light, one dimmer."""
    from hue_bridge_ui.engine.clock import SystemClock
    from hue_bridge_ui.engine.core import Engine, EngineConfig, Principal
    from hue_bridge_ui.engine.mqtt import PahoTransport

    t = PahoTransport(b.host, b.port, username=user, password=PW[user], base=DEFAULT_BASE,
                      client_id=f"hue-bridge-ui-engine-{uuid.uuid4().hex[:6]}")
    e = Engine(EngineConfig("02A1B2C3D4E5F601", enabled=True, light_ids={LIGHT: "8"}, group_ids={}),
               state_dir=None, clock=SystemClock(), transport=t)
    e.connect()
    kid, _ = e.keys.mint("hue_bridge_ui#web")
    e.test_web = Principal(kid, "hue_bridge_ui#web")  # type: ignore[attr-defined]
    return e, t


def _seed(z: Client) -> None:
    from tests.engine.fake_z2m import device
    devices = [device("l8", LIGHT, "LCA003", "light"), device("dim", DIMMER, "RWL022", "switch")]
    z.pub(f"{DEFAULT_BASE}/bridge/devices", devices, retain=True)
    z.pub(f"{DEFAULT_BASE}/bridge/groups", [], retain=True)
    z.pub(f"{DEFAULT_BASE}/bridge/info", {"config": {"advanced": {"output": "json", "legacy_api": False}}},
          retain=True)
    z.pub(f"{DEFAULT_BASE}/bridge/state", {"state": "online"}, retain=True)
    z.pub(f"{DEFAULT_BASE}/{LIGHT}", {"state": "OFF", "brightness": 10, "color_temp": 366}, retain=True)


def _pump_until(e: Any, cond: Any, s: float = 10.0) -> bool:
    end = time.time() + s
    while time.time() < end:
        e.pump()
        e.tick()
        if cond():
            return True
        time.sleep(0.05)
    return False


@pytest.fixture(scope="module")
def world(broker: Broker) -> Iterator[tuple[Broker, Client]]:
    z = Client(broker, "z2m")
    _seed(z)
    yield broker, z
    z.close()


# ------------------------------------------------------------------ publish door
def test_acl_drops_a_raw_engine_publish_outside_set_get(world: tuple[Broker, Client]) -> None:
    b, _ = world
    spy = Client(b, "z2m", sub=f"{DEFAULT_BASE}/#")
    raw = Client(b, "engine")
    try:
        raw.pub(f"{DEFAULT_BASE}/bridge/request/permit_join", {"value": True})
        raw.pub(f"{DEFAULT_BASE}/{LIGHT}/rename", {"x": 1})
        raw.pub(f"{DEFAULT_BASE}/{LIGHT}/set", {"state": "ON"})  # control: permitted by the ACL
        time.sleep(1.0)
        topics = [t for t, *_ in spy.got if not t.startswith(f"{DEFAULT_BASE}/bridge/") or "request" in t]
        assert f"{DEFAULT_BASE}/bridge/request/permit_join" not in topics
        assert f"{DEFAULT_BASE}/{LIGHT}/rename" not in topics
        assert f"{DEFAULT_BASE}/{LIGHT}/set" in topics
    finally:
        spy.close()
        raw.close()


def test_publish_door_property_over_a_real_broker(world: tuple[Broker, Client]) -> None:
    b, _ = world
    e, t = _engine(b)
    spy = Client(b, "z2m", sub=f"{DEFAULT_BASE}/+/+")
    try:
        assert _pump_until(e, lambda: e.gate() is None, 15), e.gate()
        ok = e.publisher.send(f"{DEFAULT_BASE}/{LIGHT}/set", {"state": "ON"})  # control: a permitted shape is sent
        assert ok == "ok", (ok, e.alerts[-3:], e.gate(), sorted(e.devices))
        rng = random.Random(1966)
        ieees = [LIGHT, DIMMER, "0x00178801000000ff", "bridge", "l8", f"{LIGHT}/x"]
        verbs = ["set", "get", "rename", "remove", "request/permit_join"]
        keys = sorted(Z2M_SET_KEYS) + ["foo", "child_lock", "permit_join"]
        sent_ok = [f"{DEFAULT_BASE}/{LIGHT}/set"]
        for _ in range(300):
            topic = f"{rng.choice([DEFAULT_BASE, DEFAULT_BASE, 'other'])}/{rng.choice(ieees)}/{rng.choice(verbs)}"
            body = {k: True for k in rng.sample(keys, rng.randint(1, 3))}
            if e.publisher.send(topic, body) == "ok":
                sent_ok.append(topic)
        assert e.publisher.send(f"{DEFAULT_BASE}/bridge/request/permit_join", {"value": True}) == "refused"
        assert any(k == "PUBLISH_REFUSED" and "permit_join" in d for k, d in e.alerts)
        time.sleep(1.0)
        seen = {tp for tp, _, retained, _ in spy.got if not retained}  # live publishes, not the seeded retained
        allowed = {f"{DEFAULT_BASE}/{LIGHT}/set", f"{DEFAULT_BASE}/{LIGHT}/get"}
        assert set(sent_ok) <= allowed and sent_ok, sent_ok[:5]
        assert seen - {f"{DEFAULT_BASE}/{LIGHT}"} <= allowed, sorted(seen)[:10]  # 0 refused shapes delivered
    finally:
        spy.close()
        t.close()


# ------------------------------------------------------------------ forged device publishes
@pytest.mark.parametrize("user", ["engine", "other"])
def test_forged_device_publishes_are_dropped(world: tuple[Broker, Client], user: str) -> None:
    b, z = world
    e, t = _engine(b)
    forger = Client(b, user)
    try:
        assert _pump_until(e, lambda: e.gate() is None, 15), e.gate()
        sw = e.store.meta["sensormap"][f"{DIMMER}/switch"]
        e.crud(e.test_web, "POST", "/rules", {
            "name": "p", "conditions": [{"address": f"/sensors/{sw}/state/buttonevent", "operator": "eq",
                                         "value": "1002"},
                                        {"address": f"/sensors/{sw}/state/lastupdated", "operator": "dx"}],
            "actions": [{"address": "/lights/8/state", "method": "PUT", "body": {"on": True}}]})
        n = len(e.fires.records)
        forger.pub(f"{DEFAULT_BASE}/{DIMMER}", {"action": "on_press_release"})
        forger.pub(f"{DEFAULT_BASE}/bridge/devices", [])
        forger.pub(f"{DEFAULT_BASE}/bridge/state", {"state": "offline"}, retain=True)
        _pump_until(e, lambda: False, 2.0)
        assert [x for x in e.fires.records[n:] if x["kind"] == "intent"] == []
        assert e.gate() is None, "transport stays up"
        assert DIMMER in e.devices  # bridge/devices not replaced
        z.pub(f"{DEFAULT_BASE}/{DIMMER}", {"action": "on_press_release"})  # control: z2m's publish fires
        assert _pump_until(e, lambda: any(x["kind"] == "intent" for x in e.fires.records[n:]), 5)
    finally:
        forger.close()
        t.close()


# ------------------------------------------------------------------ clean session + DUP
def test_engine_session_is_clean(world: tuple[Broker, Client]) -> None:
    b, z = world
    cid = f"hue-bridge-ui-engine-{uuid.uuid4().hex[:6]}"
    # a persistent session under the engine's client id with a queued QoS1 message ...
    p = Client(b, "engine", sub=f"{DEFAULT_BASE}/#", clean=False, cid=cid)
    p.close()
    z.pub(f"{DEFAULT_BASE}/{DIMMER}", {"action": "on_press_release"})
    # ... is never delivered to the engine, which connects clean under that id
    from hue_bridge_ui.engine.mqtt import Message, PahoTransport
    got: list[Message] = []
    up = threading.Event()
    t = PahoTransport(b.host, b.port, username="engine", password=PW["engine"], base=DEFAULT_BASE, client_id=cid)
    t.connect(got.append, lambda s: up.set() if s else None)
    try:
        assert up.wait(10)
        time.sleep(1.0)
        assert not [m for m in got if m.topic.endswith(DIMMER) and not m.retain], got
    finally:
        t.close()


def test_dup_redelivery_fires_once_over_mqtt(world: tuple[Broker, Client]) -> None:
    """The broker does not set DUP on a fresh publish; the engine's DUP rule is fed the frame paho surfaces."""
    b, z = world
    e, t = _engine(b)
    try:
        assert _pump_until(e, lambda: e.gate() is None, 15)
        sw = e.store.meta["sensormap"][f"{DIMMER}/switch"]
        e.crud(e.test_web, "POST", "/rules", {
            "name": "d", "conditions": [{"address": f"/sensors/{sw}/state/buttonevent", "operator": "eq",
                                         "value": "1002"},
                                        {"address": f"/sensors/{sw}/state/lastupdated", "operator": "dx"}],
            "actions": [{"address": "/lights/8/state", "method": "PUT", "body": {"on": True}}]})
        n = len(e.fires.records)
        z.pub(f"{DEFAULT_BASE}/{DIMMER}", {"action": "on_press_release"})
        assert _pump_until(e, lambda: len([x for x in e.fires.records[n:] if x["kind"] == "intent"]) == 1, 5)
        from hue_bridge_ui.engine.mqtt import Message
        e.submit(Message(f"{DEFAULT_BASE}/{DIMMER}", json.dumps({"action": "on_press_release"}).encode(), False, True, 1))
        _pump_until(e, lambda: False, 1.0)
        assert len([x for x in e.fires.records[n:] if x["kind"] == "intent"]) == 1
        assert e.counters["mqtt_dup_dropped"] == 1
    finally:
        t.close()


def test_floor_ran_against_a_real_broker(broker: Broker) -> None:
    """Make the run's provenance visible in the output (`-rA`): the broker answered on loopback."""
    s = socket.create_connection((broker.host, broker.port), timeout=2)
    s.close()
    assert Path("/").exists()
