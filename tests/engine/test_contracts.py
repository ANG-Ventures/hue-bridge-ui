"""The engine/Hue split offline, the per-kind apiversion pin, the one bridges parser, one home for the button
encodings, the rig target profiles; the publish door in-process.

The split offline = the import-linter contracts kept + a planted violation broken (the network-layer proof is
bench-only). The broker-host check refuses a `kind=hue` IP after resolution and ignores `#engine`.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from hue_bridge_ui.bridge.poll import ApiVersionError, check_apiversion
from hue_bridge_ui.config import ConfigError, parse_bridges
from hue_bridge_ui.core.bridges import ENGINE_API_VERSION, BridgesError, pin_for, refuse_hue_host
from hue_bridge_ui.core.bridges import parse_bridges as core_parse
from hue_bridge_ui.engine.mqtt import DEFAULT_BASE, Z2M_SET_KEYS, Publisher, acl_lines
from tests._fixtures import HOUSE_ENV, REPO
from tests.engine.conftest import Rig
from tests.engine.fake_z2m import DIMMER, LIGHT8

LINT = Path(sys.executable).with_name("lint-imports")


# ------------------------------------------------------------------ import contracts
def _lint(cfg: Path | None = None) -> subprocess.CompletedProcess[str]:
    args = [str(LINT)] + (["--config", str(cfg)] if cfg else [])
    return subprocess.run(args, cwd=REPO, capture_output=True, text=True, timeout=120)


@pytest.mark.skipif(not LINT.exists(), reason="import-linter not installed in this venv")
def test_import_contracts_kept() -> None:
    r = _lint()
    assert r.returncode == 0, r.stdout
    assert "Contracts: 5 kept, 0 broken." in r.stdout  # the five contracts in pyproject.toml


@pytest.mark.skipif(not LINT.exists(), reason="import-linter not installed in this venv")
def test_planted_violation_breaks_the_contract(tmp_path: Path) -> None:
    """A copy of the package with one engine module importing `hue_bridge_ui.bridge` must go red."""
    pkg = tmp_path / "hue_bridge_ui"
    shutil.copytree(REPO / "hue_bridge_ui", pkg, ignore=shutil.ignore_patterns("__pycache__"))
    (pkg / "engine" / "planted.py").write_text("from hue_bridge_ui.bridge.client import DEFAULT_CA  # planted engine/Hue split violation\n")
    cfg = tmp_path / "pyproject.toml"
    cfg.write_text((REPO / "pyproject.toml").read_text())
    r = subprocess.run([str(LINT), "--config", str(cfg)], cwd=tmp_path, capture_output=True, text=True, timeout=120,
                       env={"PYTHONPATH": str(tmp_path), "PATH": "/usr/bin:/bin"})
    assert r.returncode != 0, r.stdout
    assert "BROKEN" in r.stdout and "hue_bridge_ui.engine.planted" in r.stdout


# ------------------------------------------------------------------ one parser + the broker-host check
def test_bridges_grammar() -> None:
    got = core_parse("EC5EEDFFFEAF55DC@192.0.2.201, 02A1B2C3D4E5F601@engine.lan:8443#engine")
    assert [(b.bridge_id, b.host, b.port, b.kind) for b in got] == [
        ("EC5EEDFFFEAF55DC", "192.0.2.201", 443, "hue"), ("02A1B2C3D4E5F601", "engine.lan", 8443, "engine")]
    assert parse_bridges("a@b") == core_parse("a@b")  # hue_bridge_ui.config re-exports the core parser
    for bad in ("x", "a@", "@b", "a@b#bogus", "a@b:port"):
        with pytest.raises(BridgesError):
            core_parse(bad)
        with pytest.raises(ConfigError):
            parse_bridges(bad)


def test_broker_host_that_is_a_hue_bridge_is_refused() -> None:
    bridges = core_parse("EC5EEDFFFEAF55DC@192.0.2.201,02A1B2C3D4E5F601@192.0.2.50:8443#engine")
    names = {"middle.lan": {"192.0.2.201"}, "broker.lan": {"192.0.2.50"}}
    resolve = lambda h: names.get(h, set())  # noqa: E731
    with pytest.raises(BridgesError):
        refuse_hue_host("192.0.2.201", bridges, resolve)
    with pytest.raises(BridgesError):
        refuse_hue_host("middle.lan", bridges, resolve)  # after DNS resolution
    refuse_hue_host("broker.lan", bridges, resolve)  # beside the engine: an #engine entry is ignored
    refuse_hue_host("10.0.0.9", bridges, resolve)


def test_engine_rechecks_the_broker_on_every_connect() -> None:
    from hue_bridge_ui.engine.mqtt import PahoTransport
    seen: list[str] = []

    def check(h: str) -> None:
        seen.append(h)
        refuse_hue_host(h, core_parse("B@192.0.2.201"))
    t = PahoTransport("192.0.2.201", 1883, username=None, password=None, base=DEFAULT_BASE, check_host=check)
    with pytest.raises(BridgesError):
        t.connect(lambda m: None, lambda up: None)
    assert seen == ["192.0.2.201"]


# ------------------------------------------------------------------ per-kind apiversion pin
def test_pin_per_kind() -> None:
    assert pin_for("hue", "1.78.") == ("1.78.", False)
    assert pin_for("engine", "1.78.") == (ENGINE_API_VERSION, True)
    check_apiversion("E", ENGINE_API_VERSION, ENGINE_API_VERSION, exact=True)
    with pytest.raises(ApiVersionError):
        check_apiversion("E", ENGINE_API_VERSION + "x", ENGINE_API_VERSION, exact=True)
    with pytest.raises(ApiVersionError):
        check_apiversion("E", ENGINE_API_VERSION, "1.78.")  # the engine can never match the Hue prefix pin


def test_pin_failure_is_per_bridge(tmp_path: Path, pki_dir: Any) -> None:
    """One bridge reporting the wrong apiversion is refused; the other serves."""
    from hue_bridge_ui.config import load
    from hue_bridge_ui.runtime import Runtime
    from tests.conftest import raw_dump
    from tests.fakebridge import FakeBridge, serve, synthetic_key

    ours, foreign = synthetic_key(), synthetic_key()
    good, _ = raw_dump("192.0.2.201", ours, foreign)
    bad = json.loads(json.dumps(good))
    bad["config"]["apiversion"] = "1.77.0"  # below the default floor (>=1.78.0)
    (tmp_path / "k").write_text(ours)
    second = "0011223344556677"  # the test PKI's second leaf carries this CN
    bad["config"]["bridgeid"] = second
    with serve(FakeBridge(good, ours), pki_dir.leaf_cert, pki_dir.leaf_key) as p1, \
            serve(FakeBridge(bad, ours), pki_dir.wrong_cn_cert, pki_dir.wrong_cn_key) as p2:
        env = {"HUE_BRIDGE_UI_BRIDGES": f"EC5EEDFFFEAF55DC@127.0.0.1:{p1},{second}@127.0.0.1:{p2}",
               "HUE_BRIDGE_UI_CA": str(pki_dir.ca), "HUE_BRIDGE_UI_DB": str(tmp_path / "d.db"),
               "HUE_BRIDGE_UI_KEYFILE_EC5EEDFFFEAF55DC": str(tmp_path / "k"),
               f"HUE_BRIDGE_UI_KEYFILE_{second}": str(tmp_path / "k"), "HUE_BRIDGE_UI_SSE": "0"}
        # a previous run cached this bridge's resources: a refused bridge must not serve them
        from hue_bridge_ui.bridge.cache import ResourceCache
        pre = ResourceCache(tmp_path / "d.db")
        pre.rebuild(second, good)
        assert pre.items(second, "lights")
        pre.close()
        with Runtime(load({**HOUSE_ENV, **env})) as rt:
            rt.start_live(threads=False)  # one refused bridge does not stop the process
            assert "EC5EEDFFFEAF55DC" in rt.pollers and second not in rt.pollers
            assert rt.refused == {second: "apiversion"}
            assert [a["kind"] for a in rt.alerts if a["bridge_id"] == second] == ["refused_apiversion"]
            assert rt.items(second, "lights") == [] and rt.items("EC5EEDFFFEAF55DC", "lights")
            h = rt.health()["bridges"][second]
            assert h["refused"] == "apiversion" and h["reachable"] is False
            assert second not in rt.writers


def test_engine_entry_needs_its_own_ca(tmp_path: Path) -> None:
    from hue_bridge_ui.config import load
    from hue_bridge_ui.runtime import Runtime
    with Runtime(load({**HOUSE_ENV, "HUE_BRIDGE_UI_BRIDGES": "02A1B2C3D4E5F601@127.0.0.1:1#engine",
                       "HUE_BRIDGE_UI_DB": str(tmp_path / "d")})) as rt, \
            pytest.raises(ConfigError, match="HUE_BRIDGE_UI_CA_02A1B2C3D4E5F601"):
        rt.ca_for(rt.settings.bridges[0])
    with Runtime(load({**HOUSE_ENV, "HUE_BRIDGE_UI_BRIDGES": "02A1B2C3D4E5F601@127.0.0.1:1#engine", "HUE_BRIDGE_UI_DB": str(tmp_path / "e"),
                       "HUE_BRIDGE_UI_CA_02A1B2C3D4E5F601": "/x/ca.pem", "HUE_BRIDGE_UI_CA": "/hue/ca.pem"})) as rt2:
        assert str(rt2.ca_for(rt2.settings.bridges[0])) == "/x/ca.pem"  # never the Hue roots for an engine entry


# ------------------------------------------------------------------ one definition of the button encodings
def test_button_encodings_have_one_home() -> None:
    from hue_bridge_ui.backend.hue_v1_rules import compiler
    from hue_bridge_ui.core.buttons import TAP_CODES, buttonevent
    from hue_bridge_ui.engine.devices import SWITCH_ACTIONS
    from hue_bridge_ui.model.automation import Gesture
    assert compiler._TAP_CODES is TAP_CODES
    assert [g.code for g in Gesture] == [0, 1, 2, 3]
    assert SWITCH_ACTIONS["on_press_release"] == buttonevent(1, Gesture.short_release.code) == 1002
    assert SWITCH_ACTIONS["off_hold"] == 4001
    src = (REPO / "hue_bridge_ui/backend/hue_v1_rules/compiler.py").read_text()
    assert "* 1000" not in src and "34, 2: 16" not in src


# ------------------------------------------------------------------ rig target profiles
def test_rig_targets() -> None:
    from tests.harness.rig_guard import BENCH_ENGINE, MIDDLE, check_target
    assert check_target("middle", [f"--bridge={MIDDLE}"]).flags == (f"--bridge={MIDDLE}", "--mode=acceptance")
    assert check_target("bench-z2m", ["--target=bench-z2m"]).flags == ("--target=bench-z2m",)
    with pytest.raises(RuntimeError, match="refuses --bridge=EC5EEDFFFEAF55DC"):
        check_target("bench-z2m", ["--bridge=EC5EEDFFFEAF55DC"])
    with pytest.raises(RuntimeError, match="refuses"):
        check_target("middle", [f"--bridge={BENCH_ENGINE}"])
    with pytest.raises(RuntimeError):
        check_target("middle", ["--target=bench-z2m"])
    assert not check_target("bench-z2m", []).live  # no live bench target yet


# ------------------------------------------------------------------ the publish door, in-process
def test_publisher_constructor_guard() -> None:
    with pytest.raises(TypeError, match="hue_bridge_ui.engine"):
        Publisher(object(), base="z", allowed=lambda v: None, is_light=lambda i: True,  # type: ignore[arg-type]
                  alert=lambda k, d: None)


def test_publish_door_refuses_every_non_light_shape(rig: Rig) -> None:
    pub = rig.e.publisher
    n = len(pub.sent)
    bad: list[tuple[str, dict[str, Any]]] = [(f"{DEFAULT_BASE}/bridge/request/permit_join", {"value": True}),
           (f"{DEFAULT_BASE}/{DIMMER}/set", {"state": "ON"}),          # a switch, not a light
           (f"{DEFAULT_BASE}/{LIGHT8}/set", {"state": "ON", "foo": 1}),  # a key outside Z2M_SET_KEYS
           (f"{DEFAULT_BASE}/{LIGHT8}/rename", {"x": 1}),
           (f"{DEFAULT_BASE}/Sam's Closet Light/set", {"state": "ON"}),  # friendly name, not an IEEE topic
           ("other/0x0017880100000008/set", {"state": "ON"}),
           (f"{DEFAULT_BASE}/{LIGHT8}/set/extra", {"state": "ON"})]
    for topic, body in bad:
        assert pub.send(topic, body) == "refused", topic
    assert len(pub.sent) == n
    assert rig.e.counters["publish_refused"] == len(bad)
    assert any(k == "PUBLISH_REFUSED" and "permit_join" in d for k, d in rig.e.alerts)
    assert pub.send(f"{DEFAULT_BASE}/{LIGHT8}/set", {"state": "ON"}) == "ok"  # control


def test_acl_is_generated_from_the_door_constant() -> None:
    assert acl_lines("zigbee2mqtt") == ["user engine", "topic read zigbee2mqtt/#", "topic write zigbee2mqtt/+/set",
                                        "topic write zigbee2mqtt/+/get"]
    assert Z2M_SET_KEYS == frozenset({"state", "brightness", "color_temp", "color", "transition", "effect"})
    # the bench's committed ACL file is checked against the generator in tests/private/ (neither ships)


# ------------------------------------------------------------------ more contract cases
def _engine_publisher(base: str = DEFAULT_BASE, transport: Any = None) -> Any:
    from hue_bridge_ui.engine.core import Engine, EngineConfig
    e = Engine(EngineConfig("02A1B2C3D4E5F601", base=base, enabled=True), state_dir=None, transport=transport)
    e.publisher._allowed = lambda v: None
    e.publisher._is_light = lambda i: True
    return e.publisher


def test_publish_door_with_a_hierarchical_base() -> None:
    """`home/zigbee2mqtt` is a valid base; the device suffix is still enforced."""
    pub = _engine_publisher("home/zigbee2mqtt")
    assert pub._shape(f"home/zigbee2mqtt/{LIGHT8}/set", {"state": "ON"}) is None
    assert pub._shape(f"home/zigbee2mqtt/{LIGHT8}/set/x", {"state": "ON"}) == "topic_shape"
    assert pub._shape(f"zigbee2mqtt/{LIGHT8}/set", {"state": "ON"}) == "topic_shape"
    assert pub._shape("home/zigbee2mqtt/bridge/request", {"x": 1}) == "not_a_device_topic"


def test_sent_window_is_bounded() -> None:
    """The diagnostic send record is bounded; the total keeps counting."""
    from hue_bridge_ui.engine.mqtt import SENT_KEEP

    class T:
        def connect(self, *a: Any) -> None:
            return None

        def publish(self, topic: str, payload: bytes) -> bool:
            return True

        def close(self) -> None:
            return None
    pub = _engine_publisher(transport=T())
    for _ in range(SENT_KEEP + 5):
        pub.send(f"{DEFAULT_BASE}/{LIGHT8}/get", {"state": ""})
    assert len(pub.sent) == SENT_KEEP and pub.sent_total == SENT_KEEP + 5
