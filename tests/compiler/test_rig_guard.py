"""The live goldens rig always puts the bridge back, including when it is killed.

Each drill runs the REAL live branch of the rig (`pytest tests/compiler/test_goldens.py --mode
acceptance`) in a child process against a `RuleBridge` this process serves (so SIGKILL of the child
does not take the bridge with it), then kills the child mid-golden at a chosen point:

  * SIGTERM / SIGINT mid-golden: the trap turns it into a KeyboardInterrupt, the teardown restores
    light 8 from its persisted pre-state and removes every install + stand-in: 0 tagged resources;
  * SIGKILL mid-golden: nothing can run; the leftovers and the pre-state file stay. The NEXT launch's
    preflight restores the light and removes them BEFORE the first golden writes anything;
  * the pre-state file is consumed exactly once, and an unreadable one restores RESTING.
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
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from hue_bridge_ui.core.address import Class, Resource
from hue_bridge_ui.core.tag import tag_of
from tests._fixtures import REPO
from tests.compiler.conftest import offline_rule_bridge
from tests.compiler.rulesim import RuleBridge
from tests.fakebridge import PKI, serve, synthetic_key
from tests.harness.canary import CanaryError, CanaryPlanter
from tests.harness.rig_guard import RESTING, LightGuard, SignalTrap

B = "EC5EEDFFFEAF55DC"
PRE = {"on": False, "bri": 254, "ct": 350, "colormode": "ct"}


@dataclass
class Drill:
    rb: RuleBridge
    port: int
    env: dict[str, str]
    sdir: Path
    tmp: Path


@pytest.fixture
def drill(tmp_path: Path, pki_dir: PKI) -> Iterator[Drill]:
    ours, canary = synthetic_key(), synthetic_key()
    rb = offline_rule_bridge(ours, synthetic_key())
    rb.extra_keys[canary] = "canary"
    rb.dump["config"]["whitelist"][canary] = {"name": "hue_bridge_ui#canary"}
    rb.dump["lights"]["8"]["state"].update(PRE)
    (tmp_path / "web.key").write_text(ours + "\n")
    (tmp_path / "canary.key").write_text(canary + "\n")
    sdir = tmp_path / "rig-state"
    with serve(rb, pki_dir.leaf_cert, pki_dir.leaf_key) as port:
        env = {**os.environ, "HUE_BRIDGE_UI_BRIDGES": f"{B}@127.0.0.1", "HUE_BRIDGE_UI_BRIDGE_PORT": str(port),
               "HUE_BRIDGE_UI_CA": str(pki_dir.ca), "HUE_BRIDGE_UI_WRITABLE_BRIDGES": B, "HUE_BRIDGE_UI_TEST_DESTRUCTIVE_BRIDGES": B,
               f"HUE_BRIDGE_UI_KEYFILE_{B}": str(tmp_path / "web.key"),
               f"HUE_BRIDGE_UI_CANARY_KEYFILE_{B}": str(tmp_path / "canary.key"), "HUE_BRIDGE_UI_RIG_STATE_DIR": str(sdir)}
        env.pop("HUE_BRIDGE_UI_TOKEN_SALT_FILE", None)
        yield Drill(rb, port, env, sdir, tmp_path)


def _launch(d: Drill, k: str, name: str) -> tuple[subprocess.Popen[bytes], Path]:
    out = d.tmp / f"{name}.log"
    p = subprocess.Popen([sys.executable, "-m", "pytest", "-q", "-s", "-p", "no:cacheprovider",
                          "tests/compiler/test_goldens.py", "-k", k, "--mode=acceptance"],
                         cwd=REPO, env=d.env, stdout=out.open("wb"), stderr=subprocess.STDOUT)
    return p, out


def _wait(cond: Callable[[], bool], what: str, p: subprocess.Popen[bytes], log: Path, s: float = 60) -> None:
    end = time.monotonic() + s
    while time.monotonic() < end:
        if cond():
            return
        if p.poll() is not None:
            pytest.fail(f"child exited {p.returncode} before {what}:\n{log.read_text()[-3000:]}")
        time.sleep(0.02)
    p.kill()
    pytest.fail(f"timed out waiting for {what}:\n{log.read_text()[-3000:]}")


def _tagged(rb: RuleBridge) -> list[str]:
    return [f"{c.value}/{i}" for c in (Class.rules, Class.sensors, Class.scenes)
            for i, b in list(rb.dump.get(c.value, {}).items()) if tag_of(Resource(c, str(i), b)) is not None]


def _standins(rb: RuleBridge) -> list[str]:
    return [i for i, b in list(rb.dump["sensors"].items()) if b.get("modelid") == "HueBridgeUIStandIn"]


def _light(rb: RuleBridge) -> dict[str, Any]:
    st = rb.dump["lights"]["8"]["state"]
    return {k: st.get(k) for k in PRE}


def _mid_golden(rb: RuleBridge) -> bool:
    """Golden 24's rules are on the bridge and its setup PUT has written light 8 (bri 100)."""
    return len(_tagged(rb)) >= 3 and rb.dump["lights"]["8"]["state"].get("bri") != PRE["bri"]


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT], ids=["SIGTERM", "SIGINT"])
def test_signal_mid_golden_restores_light_and_leaves_zero_tagged(drill: Drill, sig: signal.Signals) -> None:
    base = _tagged(drill.rb)
    p, log = _launch(drill, "24_warn", sig.name)
    _wait(lambda: _mid_golden(drill.rb), "golden 24 mid-run", p, log)
    dirty = (_light(drill.rb), sorted(set(_tagged(drill.rb)) - set(base)), _standins(drill.rb))
    os.kill(p.pid, sig)
    rc = p.wait(60)
    text = log.read_text()
    assert dirty[1] and dirty[2] and dirty[0] != PRE, dirty  # the kill really landed mid-golden
    assert f"{sig.name}: stopping the run" in text, text[-3000:]
    assert _light(drill.rb) == PRE, (_light(drill.rb), text[-3000:])
    assert sorted(set(_tagged(drill.rb)) - set(base)) == [], text[-3000:]
    assert _standins(drill.rb) == [], text[-3000:]
    assert not (drill.sdir / "light-8.json").exists(), "pre-state not consumed"
    assert rc != 0  # an interrupted run is never green
    print(f"\n{sig.name} drill: mid-golden light {dirty[0]}, tagged {dirty[1]}, standins {dirty[2]}; "
          f"after exit rc={rc}: light {_light(drill.rb)}, tagged 0, standins 0")


def test_sigkill_mid_golden_next_launch_restores_before_any_golden(drill: Drill) -> None:
    base = _tagged(drill.rb)
    p, log = _launch(drill, "24_warn", "kill9")
    _wait(lambda: _mid_golden(drill.rb), "golden 24 mid-run", p, log)
    os.kill(p.pid, signal.SIGKILL)
    p.wait(30)
    left, light = sorted(set(_tagged(drill.rb)) - set(base)), _light(drill.rb)
    assert left and light != PRE, (left, light)  # SIGKILL: nothing ran
    assert (drill.sdir / "light-8.json").exists(), "pre-state must survive a SIGKILL"
    assert json.loads((drill.sdir / "light-8.json").read_text())["state"]["bri"] == PRE["bri"]

    # the next launch: its first golden's first write is a stand-in POST by the canary key. Every
    # write before that one is the preflight's; it must restore the light and remove the leftovers
    mark = len(drill.rb.writes)
    p2, log2 = _launch(drill, "01_button", "relaunch")
    rc = p2.wait(120)
    text = log2.read_text()
    w2 = drill.rb.writes[mark:]
    first_golden = next(i for i, (m, path, body, key) in enumerate(w2)
                        if m == "POST" and path == "/sensors" and (body or {}).get("modelid") == "HueBridgeUIStandIn")
    pre_golden = w2[:first_golden]
    assert any(m == "PUT" and path == "/lights/8/state" and (body or {}).get("bri") == PRE["bri"]
               for m, path, body, _ in pre_golden), pre_golden
    deleted = {path.strip("/") for m, path, _, _ in pre_golden if m == "DELETE"}
    assert set(left) <= deleted, (left, deleted)
    assert "first restore from pre-state" in text, text[-3000:]
    assert "1 passed" in text, text[-3000:]  # rc is 1: the session verdict wants every golden
    assert _light(drill.rb) == PRE
    assert sorted(set(_tagged(drill.rb)) - set(base)) == [] and _standins(drill.rb) == []
    assert not (drill.sdir / "light-8.json").exists()
    print(f"\nSIGKILL drill: left {left}, light {light}; relaunch preflight wrote {len(pre_golden)} "
          f"request(s) before golden 01's first write; relaunch rc={rc}")


def _recorder(calls: list[Any]) -> Callable[[Any], bool]:
    def put(st: Any) -> bool:
        calls.append(dict(st))
        return True
    return put


def test_prestate_file_consumed_exactly_once(tmp_path: Path) -> None:
    g = LightGuard(tmp_path, "8")
    g.arm(PRE)
    calls: list[dict[str, Any]] = []
    assert g.restore(_recorder(calls)) is not None
    assert g.restore(_recorder(calls)) is None  # idempotent
    assert calls == [PRE]
    assert not g.armed()


def test_prestate_kept_when_restore_fails_then_consumed_by_next(tmp_path: Path) -> None:
    g = LightGuard(tmp_path, "8")
    g.arm(PRE)

    def boom(st: Any) -> bool:
        raise RuntimeError("readback differs")
    with pytest.raises(RuntimeError):
        g.restore(boom)
    assert g.armed(), "a failed restore must leave the file for the next launch"
    calls: list[Any] = []
    g.restore(_recorder(calls))
    assert calls == [PRE] and not g.armed()


def test_unreadable_prestate_restores_resting_state(tmp_path: Path) -> None:
    g = LightGuard(tmp_path, "8")
    g.path.write_text("{torn")
    calls: list[Any] = []
    msg = g.restore(_recorder(calls))
    assert calls == [RESTING] and RESTING["on"] is False and "RESTING" in str(msg)


def test_arm_refuses_over_an_unconsumed_prestate(tmp_path: Path) -> None:
    g = LightGuard(tmp_path, "8")
    g.arm(PRE)
    with pytest.raises(RuntimeError, match="already armed"):
        g.arm({"on": True, "bri": 1})
    assert json.loads(g.path.read_text())["state"] == PRE


# ======================================================================== ledger recovery
def test_signal_inside_teardown_recovery_still_ends_at_baseline(drill: Drill) -> None:
    """The FIRST SIGTERM lands while the normal exit recovery runs
    (golden finished, recovery's light PUT in flight). It must be deferred, not abort the cleanup."""
    base = _tagged(drill.rb)
    child: list[subprocess.Popen[bytes]] = []
    sent: list[str] = []
    orig = drill.rb.v1_write

    def hooked(method: str, path: str, body: Any) -> tuple[int, Any]:
        _, rest = drill.rb._key_of(path)
        # the exit recovery's first light restore: PRE's bri. Golden 24 itself never writes it
        if not sent and child and method == "PUT" and rest == "lights/8/state" and \
                isinstance(body, dict) and body.get("bri") == PRE["bri"]:
            sent.append(path)
            os.kill(child[0].pid, signal.SIGTERM)
            time.sleep(0.3)  # the handler runs in the child while this request is still open
        return orig(method, path, body)
    drill.rb.v1_write = hooked  # type: ignore[method-assign]
    p, log = _launch(drill, "24_warn", "term-in-teardown")
    child.append(p)
    rc = p.wait(120)
    text = log.read_text()
    assert sent, f"recovery never wrote the light:\n{text[-3000:]}"
    assert "SIGTERM deferred: a recovery is running" in text, text[-3000:]
    assert _light(drill.rb) == PRE, (_light(drill.rb), text[-3000:])
    assert sorted(set(_tagged(drill.rb)) - set(base)) == [] and _standins(drill.rb) == [], text[-3000:]
    assert not (drill.sdir / "light-8.json").exists(), "pre-state not consumed"
    assert rc != 0, text[-3000:]  # a signalled run is never green
    print(f"\nSIGTERM-in-teardown drill: rc={rc}, light {_light(drill.rb)}, tagged 0, standins 0")


def test_standin_delete_fails_preflight_aborts_and_keeps_prestate(drill: Drill) -> None:
    """Light restore OK but a stand-in will not delete ->
    the preflight aborts before any golden, light 8 is put back, and its pre-state stays armed."""
    p, log = _launch(drill, "24_warn", "kill9b")
    _wait(lambda: _mid_golden(drill.rb), "golden 24 mid-run", p, log)
    os.kill(p.pid, signal.SIGKILL)
    p.wait(30)
    stuck = _standins(drill.rb)
    assert stuck and (drill.sdir / "light-8.json").exists()
    drill.rb.reject_next = lambda m, path, body: (
        [{"error": {"type": 901, "address": path, "description": "internal error"}}]
        if m == "DELETE" and path.strip("/") in {f"sensors/{s}" for s in stuck} else None)
    mark = len(drill.rb.writes)
    p2, log2 = _launch(drill, "01_button", "relaunch-dirty")
    rc = p2.wait(120)
    text = log2.read_text()
    assert rc != 0 and "preflight could not clean" in text, text[-3000:]
    assert "stand-in FAILED" in text, text[-3000:]
    golden = [x for x in drill.rb.writes[mark:] if x[0] == "POST" and (x[2] or {}).get("modelid") == "HueBridgeUIStandIn"]
    assert golden == [], "a golden ran after a dirty preflight"
    assert _light(drill.rb) == PRE, "the light is still put back"
    assert (drill.sdir / "light-8.json").exists(), "pre-state consumed while resources were dirty"
    assert (drill.sdir / "canary.jsonl").exists(), "ledger archived while a stand-in was left"
    # the bridge heals: the next launch finishes the job and consumes the file exactly then
    drill.rb.reject_next = None
    p3, log3 = _launch(drill, "01_button", "relaunch-clean")
    p3.wait(120)
    t3 = log3.read_text()
    assert "1 passed" in t3 and _standins(drill.rb) == [], t3[-3000:]
    assert not (drill.sdir / "light-8.json").exists()


@pytest.fixture
def planter_rb(tmp_path: Path, pki_dir: PKI) -> Iterator[tuple[RuleBridge, str, Path, int]]:
    ours, canary = synthetic_key(), synthetic_key()
    rb = offline_rule_bridge(ours, synthetic_key())
    rb.extra_keys[canary] = "canary"
    (tmp_path / "canary.key").write_text(canary + "\n")
    with serve(rb, pki_dir.leaf_cert, pki_dir.leaf_key) as port:
        yield rb, canary, tmp_path, port


def _planter(env: tuple[RuleBridge, str, Path, int], pki: PKI) -> CanaryPlanter:
    _, _, tmp, port = env
    return CanaryPlanter("127.0.0.1", B, tmp / "canary.key", ca=pki.ca, port=port, ledger=tmp / "canary.jsonl")


def test_adopt_never_takes_a_same_owner_same_name_rule(planter_rb: Any, pki_dir: PKI) -> None:
    """Identity is the per-intent nonce, never owner+name."""
    rb, canary, tmp, _ = planter_rb
    rb.dump["rules"]["7"] = {"name": "stand-in", "owner": canary, "status": "disabled", "conditions": [],
                             "actions": [], "created": "2026-10-31T00:00:00", "recycle": False}
    # a killed planter's intent with no POST behind it, and one whose POST landed (no `created` line)
    p0 = _planter(planter_rb, pki_dir)
    p0._note({"op": "intent", "n": 1, "cls": "rules", "nonce": "0badc0de", "name": "stand-in-0badc0de"})
    real = p0.create("rules", {"name": "stand-in", "status": "disabled", "conditions": [], "actions": []})
    assert rb.dump["rules"][real]["name"].startswith("stand-in-")
    p0.created.clear()  # as if killed after the POST: only the ledger knows it
    p = _planter(planter_rb, pki_dir)
    assert p.adopt() == [("rules", real)]
    assert p.cleanup() == []
    assert "7" in rb.dump["rules"] and real not in rb.dump["rules"]


def test_adopt_fails_closed_on_error_array_and_legacy_intent(planter_rb: Any, pki_dir: PKI) -> None:
    """A Hue error array (or no nonce to prove identity) raises; nothing is
    treated as cleaned, so recover() keeps the ledger."""
    rb, _, tmp, _ = planter_rb
    p0 = _planter(planter_rb, pki_dir)
    sid = p0.create("sensors", {"name": "s", "type": "CLIPGenericStatus", "modelid": "HueBridgeUIStandIn",
                                "swversion": "1", "manufacturername": "t", "uniqueid": "hue-bridge-ui-x"})
    orig = rb._v1
    rb._v1 = lambda path: (200, [{"error": {"type": 1, "address": "/", "description": "unauthorized user"}}]) \
        if path.endswith("/sensors") else orig(path)
    with pytest.raises(CanaryError, match="list /sensors"):
        _planter(planter_rb, pki_dir).adopt()
    rb._v1 = orig
    assert sid in rb.dump["sensors"]
    with (tmp / "canary.jsonl").open("a") as f:
        f.write(json.dumps({"op": "intent", "n": 2, "cls": "rules", "name": "old"}) + "\n")
    with pytest.raises(CanaryError, match="no nonce"):
        _planter(planter_rb, pki_dir).adopt()


def test_restore_fsyncs_the_dir_after_unlink(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Consumption is durable before restore() reports success."""
    import tests.harness.rig_guard as rg
    g = LightGuard(tmp_path, "8")
    g.arm(PRE)
    seen: list[bool] = []
    monkeypatch.setattr(rg, "_fsync_dir", lambda d: seen.append(g.path.exists()))
    g.restore(_recorder([]))
    assert seen == [False], "dir fsync must follow the unlink"


def test_signal_trap_defers_inside_recovery_and_propagates_after() -> None:
    trap = SignalTrap().install()
    try:
        with pytest.raises(KeyboardInterrupt):
            with trap.recovering(propagate=True):
                os.kill(os.getpid(), signal.SIGTERM)
                time.sleep(0.05)
                finished = True  # not cut short
        assert finished and trap.fired == "SIGTERM"
    finally:
        trap.uninstall()


# ---- bridge probe helpers: the canary key slot, the whitelist-delete probe, links first ----

def test_canary_key_slot_is_filled_at_the_wire_only(planter_rb: Any, pki_dir: PKI) -> None:
    from tests.harness.canary import CANARY_KEY_SLOT
    rb, canary, tmp, _ = planter_rb
    p = _planter(planter_rb, pki_dir)
    body: dict[str, Any] = {"name": "p4 sched", "description": "p4", "localtime": "W127/T10:00:00", "status": "enabled",
            "command": {"address": f"{CANARY_KEY_SLOT}/sensors/9/state", "method": "PUT", "body": {"status": 1}}}
    sid = p.create("schedules", body)
    try:
        assert rb.dump["schedules"][sid]["command"]["address"] == f"/api/{canary}/sensors/9/state"
        assert canary not in (tmp / "canary.jsonl").read_text()  # the ledger never holds the key
        assert body["command"]["address"].startswith(CANARY_KEY_SLOT)  # the caller's body is not mutated
    finally:
        p.remove("schedules", sid)


def test_whitelist_delete_probe_refuses_a_present_username(planter_rb: Any, pki_dir: PKI) -> None:
    rb, canary, _, _ = planter_rb
    p = _planter(planter_rb, pki_dir)
    # a well-formed present username (the dump's `key:<hash>` placeholders fail the component check first)
    present = next(u for u in rb.dump["config"]["whitelist"] if len(u) == 40 and u != canary)
    for user in (present, canary):
        with pytest.raises(CanaryError, match="provably absent"):
            p.probe_whitelist_delete(user)
    assert not [w for w in rb.writes if "whitelist" in w[1]]


@pytest.mark.parametrize("user", ["unused/../victim", "..", ".", "", "a/b", "a.b", "a%2Fb", "a?b", "a#b"])
def test_whitelist_delete_probe_refuses_a_non_component_username(planter_rb: Any, pki_dir: PKI, user: str) -> None:
    """The username goes into a URL path, so it must be one plain key component."""
    rb, _, _, _ = planter_rb
    with pytest.raises(CanaryError, match="one plain key component"):
        _planter(planter_rb, pki_dir).probe_whitelist_delete(user)
    assert not [w for w in rb.writes if "whitelist" in w[1]]


def test_whitelist_delete_probe_masks_the_username(planter_rb: Any, pki_dir: PKI) -> None:
    rb, canary, _, _ = planter_rb
    absent = "A" * 40
    out = _planter(planter_rb, pki_dir).probe_whitelist_delete(absent)
    assert absent not in json.dumps(out) and canary not in json.dumps(out)
    # the fake answers like the bridge's v1 surface for a non-PUT on config (error 4); the live answer is the probe's
    assert out["status"] == 200 and out["reply"][0]["error"]["type"] == 4


def test_remove_referrers_deletes_this_planters_readers_and_links_first(planter_rb: Any, pki_dir: PKI) -> None:
    rb, _, _, _ = planter_rb
    p = _planter(planter_rb, pki_dir)
    s = p.create("sensors", {"name": "p4 s", "type": "CLIPGenericStatus", "modelid": "x", "manufacturername": "x",
                             "swversion": "1", "recycle": False})
    rule = p.create("rules", {"name": "p4 r", "status": "disabled", "conditions": [], "actions": []})
    lid = p.create("resourcelinks", {"name": "p4 l", "description": "p4", "type": "Link", "classid": 10500,
                                     "links": [f"/sensors/{s}"]})
    fresh = _planter(planter_rb, pki_dir)  # a later process: knows the ledger only
    assert sorted(fresh.remove_referrers()) == sorted([f"/resourcelinks/{lid}", f"/rules/{rule}"])
    assert lid not in rb.dump["resourcelinks"] and rule not in rb.dump["rules"] and s in rb.dump["sensors"]
    assert fresh.cleanup() == [] and s not in rb.dump["sensors"]


def _probe_link(p: CanaryPlanter) -> tuple[str, str]:
    s = p.create("sensors", {"name": "p4 s", "type": "CLIPGenericStatus", "modelid": "x", "manufacturername": "x",
                             "swversion": "1"})
    lid = p.create("resourcelinks", {"name": "p4 l", "description": "p4", "type": "Link", "classid": 10500,
                                     "recycle": False, "links": [f"/sensors/{s}"]})
    return s, lid


@pytest.mark.parametrize("fresh", [False, True], ids=["same-planter", "adopted-from-ledger"])
def test_resourcelink_delete_refused_when_its_links_changed(planter_rb: Any, pki_dir: PKI, fresh: bool) -> None:
    """A foreign edit added an entry to a canary link. Deleting it would let the bridge GC
    that (real, recycle:true) target, so the delete is refused, nothing is sent, and the link stays ours."""
    rb, _, _, _ = planter_rb
    p = _planter(planter_rb, pki_dir)
    s, lid = _probe_link(p)
    rb.dump["resourcelinks"][lid]["links"].append("/scenes/realScene01")  # the foreign edit
    if fresh:
        p = _planter(planter_rb, pki_dir)
        p.adopt()
    with pytest.raises(CanaryError, match="links changed since create"):
        p.remove("resourcelinks", lid)
    assert lid in rb.dump["resourcelinks"] and ("resourcelinks", lid) in p.created
    assert not [w for w in rb.writes if w[0] == "DELETE" and w[1] == f"/resourcelinks/{lid}"]


def test_resourcelink_delete_allowed_when_the_bridge_dropped_an_entry(planter_rb: Any, pki_dir: PKI) -> None:
    """A dangling entry dropped by the bridge itself (rlink_dangling) is fewer links, never a foreign one: allowed."""
    rb, _, _, _ = planter_rb
    p = _planter(planter_rb, pki_dir)
    _, lid = _probe_link(p)
    rb.dump["resourcelinks"][lid]["links"] = []
    p.remove("resourcelinks", lid)
    assert lid not in rb.dump["resourcelinks"]


def test_forget_is_ledger_only_and_refuses_a_resource_still_present(planter_rb: Any, pki_dir: PKI) -> None:
    """`forget` sends no DELETE; it records a bridge-side removal only when a GET proves it."""
    rb, _, _, _ = planter_rb
    p = _planter(planter_rb, pki_dir)
    s, _ = _probe_link(p)
    with pytest.raises(CanaryError, match="still on the bridge"):
        p.forget("sensors", s)
    assert ("sensors", s) in p.created
    del rb.dump["sensors"][s]  # the bridge removed it itself (a cascade)
    n = len(rb.writes)
    p.forget("sensors", s)
    assert rb.writes[n:] == [] and ("sensors", s) not in p.created
    assert _planter(planter_rb, pki_dir).adopt() == [x for x in p.created]


# ---- consolidation: ONE identity predicate, ONE retention rule, ONE ledger reconcile -----------

_BODIES: dict[str, dict[str, Any]] = {
    "sensors": {"name": "p4 s", "type": "CLIPGenericStatus", "modelid": "x", "manufacturername": "x", "swversion": "1"},
    "rules": {"name": "p4 r", "status": "disabled", "conditions": [], "actions": []},
    "schedules": {"name": "p4 sch", "description": "p4", "localtime": "PT01:00:00", "status": "disabled",
                  "command": {"address": "/api/0/sensors/1/state", "method": "PUT", "body": {"status": 4}}},
    "scenes": {"name": "p4 sc", "type": "LightScene", "lights": [], "recycle": True},
    "groups": {"name": "p4 g", "type": "LightGroup", "lights": []},
    "resourcelinks": {"name": "p4 l", "description": "p4", "type": "Link", "classid": 10500, "links": []},
}


def _ledger_how(tmp: Path, cls: str, rid: str) -> str | None:
    rows = [json.loads(x) for x in (tmp / "canary.jsonl").read_text().splitlines()]
    done = [r for r in rows if r.get("op") == "deleted" and r.get("cls") == cls and str(r.get("id")) == rid]
    return str(done[-1].get("how")) if done else None


@pytest.mark.parametrize("cls", sorted(_BODIES))
@pytest.mark.parametrize("state", ["present-ours", "present-foreign-same-id", "present-foreign-owner", "absent"])
@pytest.mark.parametrize("verb", ["delete", "settle"])
def test_every_canary_delete_and_settle_reads_identity_first(planter_rb: Any, pki_dir: PKI, cls: str, state: str,
                                                            verb: str) -> None:
    """The id alone never authorizes.
    One fresh GET right before EVERY delete and settle, judged by `is_ours()`; ours -> the verb runs; another
    resource at our id -> no DELETE, ledger `foreign_at_id`; absent -> no DELETE, ledger `gone`."""
    from tests.harness.canary import _OWNED, id_field
    rb, canary, tmp, _ = planter_rb
    if state == "present-foreign-owner" and cls not in _OWNED:
        pytest.skip(f"{cls} carries no owner")
    p = _planter(planter_rb, pki_dir)
    rid = p.create(cls, dict(_BODIES[cls]))
    ours = dict(rb.dump[cls][rid])
    if state == "absent":
        del rb.dump[cls][rid]
    elif state == "present-foreign-same-id":  # the bridge reused our id for another client's resource
        rb.dump[cls][rid] = {**ours, id_field(cls): "theirs", "owner": "someone-else"}
    elif state == "present-foreign-owner":  # same stamped value, created by another key
        rb.dump[cls][rid] = {**ours, "owner": "someone-else"}
    n = len(rb.writes)
    if verb == "delete":
        p.remove(cls, rid)
    elif state == "present-ours":
        with pytest.raises(CanaryError, match="still on the bridge"):
            p.forget(cls, rid)
    else:
        p.forget(cls, rid)
    sent = [w for w in rb.writes[n:] if w[0] == "DELETE"]
    if state == "present-ours":
        assert sent == ([("DELETE", f"/{cls}/{rid}", None, canary)] if verb == "delete" else [])
        assert (rid in rb.dump[cls]) is (verb == "settle") and ((cls, rid) in p.created) is (verb == "settle")
        assert _ledger_how(tmp, cls, rid) == ("delete" if verb == "delete" else None)
    else:
        assert sent == [], "a DELETE was sent at an id that no longer holds our resource"
        assert (cls, rid) not in p.created
        assert _ledger_how(tmp, cls, rid) == ("gone" if state == "absent" else "foreign_at_id")
        assert (rid in rb.dump[cls]) is (state != "absent"), "the foreign resource at our id was touched"
    # the ledger agrees: a later process adopts exactly what is still ours
    assert _planter(planter_rb, pki_dir).adopt() == p.created


def test_cascaded_targets_are_reconciled_from_the_ledger_never_re_deleted(planter_rb: Any, pki_dir: PKI) -> None:
    """A link delete makes the bridge GC its unshared recycle:true targets. Those stay owned
    until a read settles them; a later cleanup (or a fresh process over the ledger) sends no DELETE for them, even
    when another client has taken the freed id."""
    rb, _, tmp, _ = planter_rb
    p = _planter(planter_rb, pki_dir)
    solo = p.create("scenes", dict(_BODIES["scenes"]))
    taken = p.create("scenes", dict(_BODIES["scenes"]))
    lid = p.create("resourcelinks", {**_BODIES["resourcelinks"], "links": [f"/scenes/{solo}", f"/scenes/{taken}"]})
    p.remove("resourcelinks", lid)
    del rb.dump["scenes"][solo]  # the cascade
    rb.dump["scenes"][taken] = {"name": "theirs", "owner": "someone-else", "recycle": True, "lights": []}  # id reused
    n = len(rb.writes)
    fresh = _planter(planter_rb, pki_dir)  # a killed run: only the ledger knows the scenes
    assert fresh.adopt() == []
    assert fresh.cleanup() == [] and p.cleanup() == []
    assert [w for w in rb.writes[n:] if w[0] == "DELETE"] == []
    assert taken in rb.dump["scenes"] and rb.dump["scenes"][taken]["name"] == "theirs"
    assert _ledger_how(tmp, "scenes", solo) == "gone" and _ledger_how(tmp, "scenes", taken) == "foreign_at_id"


@pytest.mark.parametrize("reader", ["rules", "schedules"])
def test_failed_reader_delete_keeps_its_links_and_everything_they_could_cascade(planter_rb: Any, pki_dir: PKI,
                                                                              reader: str) -> None:
    """After a reader's delete fails, its resourcelinks stay too (a link
    delete would GC the recycle:true scene the surviving reader still targets), and so does every class it may
    reference; the leftovers are reported, the ledger keeps them, nothing else is sent for them."""
    from tests.harness.canary import REFERENCES
    rb, _, tmp, _ = planter_rb
    p = _planter(planter_rb, pki_dir)
    sc = p.create("scenes", dict(_BODIES["scenes"]))
    s = p.create("sensors", dict(_BODIES["sensors"]))
    other_cls = "schedules" if reader == "rules" else "rules"
    other = p.create(other_cls, dict(_BODIES[other_cls]))  # older than the reader: deleted after it, if at all
    r = p.create(reader, dict(_BODIES[reader]))
    lid = p.create("resourcelinks", {**_BODIES["resourcelinks"], "links": [f"/scenes/{sc}", f"/{reader}/{r}"]})
    rb.reject_next = lambda m, path, b: [{"error": {"type": 1, "address": path, "description": "unauthorized user"}}] \
        if m == "DELETE" and path == f"/{reader}/{r}" else None
    errors = p.cleanup()
    rb.reject_next = None
    kept = {("scenes", sc), ("sensors", s), (reader, r), ("resourcelinks", lid)}
    if other_cls in REFERENCES[reader]:  # a rule can target a schedule; a schedule never names a rule
        kept.add((other_cls, other))
    assert set(p.created) == kept, (p.created, errors)
    assert all(rid in rb.dump[cls] for cls, rid in kept)
    assert any(f"kept /resourcelinks/{lid}" in e for e in errors) and any(f"kept /scenes/{sc}" in e for e in errors)
    assert not [w for w in rb.writes if w[0] == "DELETE" and w[1] in {f"/resourcelinks/{lid}", f"/scenes/{sc}"}]
    assert sorted(_planter(planter_rb, pki_dir).adopt()) == sorted(kept)


# ---- ONE identity predicate before every act -----------------

def _hook_get(rb: Any, suffix: str, reply: Callable[[], tuple[int, Any]] | None = None,
              before: Callable[[], None] | None = None) -> Callable[[], None]:
    """Intercept the planter's GETs ending in `suffix`: run `before` (a state change landing while the read is in
    flight), then answer `reply()` or the real body. Returns the undo."""
    orig = rb._v1

    def v1(path: str) -> tuple[int, Any]:
        if path.split("?")[0].endswith(suffix):
            if before is not None:
                before()
            if reply is not None:
                return reply()
        out: tuple[int, Any] = orig(path)
        return out
    rb._v1 = v1
    return lambda: setattr(rb, "_v1", orig)


def _deletes(rb: Any, n: int = 0) -> list[str]:
    return [w[1] for w in rb.writes[n:] if w[0] == "DELETE"]


@pytest.mark.parametrize("reply", [{}, {"name": "x"}, {"links": []},
                                       {"conditions": None, "actions": None},
                                       {"name": "foreign", "owner": "other", "conditions": {}, "actions": []},
                                       {"name": None, "owner": "other", "conditions": [], "actions": []},
                                       {"name": "foreign", "owner": None, "conditions": [], "actions": []}],
                         ids=["empty", "unstamped", "links-only", "null-fields", "wrong-type", "null-name", "null-owner"])
@pytest.mark.parametrize("identity", ["unreadable", "ours"])
def test_unrecognizable_200_is_unreadable_never_foreign(planter_rb: Any, pki_dir: PKI, reply: dict[str, Any],
                                                       identity: str) -> None:
    """An HTTP 200 dict that is not a recognizable resource of the class is no proof that our id
    was reused; it is an unreadable read: the reader's row is kept, and so is the sensor it still references."""
    rb, _, _, _ = planter_rb
    p = _planter(planter_rb, pki_dir)
    s = p.create("sensors", dict(_BODIES["sensors"]))
    rule = p.create("rules", {**_BODIES["rules"], "conditions": [
        {"address": f"/sensors/{s}/state/status", "operator": "eq", "value": "9"}]})
    reply = dict(reply)
    if identity == "ours":
        reply.setdefault("name", rb.dump["rules"][rule]["name"])
        reply.setdefault("owner", rb.dump["rules"][rule]["owner"])
    undo = _hook_get(rb, f"/rules/{rule}", reply=lambda: (200, dict(reply)))
    n = len(rb.writes)
    try:
        errors = p.cleanup()
    finally:
        undo()
    assert errors and any("unreadable" in e for e in errors), errors
    assert ("rules", rule) in p.created and ("sensors", s) in p.created
    assert _deletes(rb, n) == [], "a DELETE was sent while the reader's identity read was unreadable"
    assert sorted(_planter(planter_rb, pki_dir).adopt()) == sorted(p.created)


@pytest.mark.parametrize("reply", [{}, {"conditions": None, "actions": None}])
@pytest.mark.parametrize("operation", ["adopt", "recover", "read"])
def test_unreadable_recorded_rule_retains_recovery_obligations(planter_rb: Any, pki_dir: PKI,
                                                              reply: dict[str, Any], operation: str,
                                                              monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.compiler import conftest as cc
    from hue_bridge_ui.writer.allowlist import Allowlist
    from hue_bridge_ui.writer.writer import BridgeWriter
    rb, _, tmp, port = planter_rb
    p = _planter(planter_rb, pki_dir)
    s = p.create("sensors", dict(_BODIES["sensors"]))
    r = p.create("rules", {**_BODIES["rules"], "conditions": [
        {"address": f"/sensors/{s}/state/status", "operator": "eq", "value": "9"}]})
    ledger = tmp / "canary.jsonl"
    before = ledger.read_bytes()
    body = dict(reply)
    if operation == "read":
        body.update({k: rb.dump["rules"][r][k] for k in ("name", "owner")})
    undo = _hook_get(rb, f"/rules/{r}" if operation == "read" else "/rules",
                     reply=lambda: (200, body if operation == "read" else {r: body}))
    n = len(rb.writes)
    q = p if operation == "read" else _planter(planter_rb, pki_dir)
    try:
        if operation == "recover":
            swept: list[bool] = []
            original_sweep = cc._sweep
            def sweep(writer: Any) -> list[str]:
                swept.append(True)
                return original_sweep(writer)
            monkeypatch.setattr(cc, "_sweep", sweep)
            def open_writer() -> BridgeWriter:
                return BridgeWriter.open("127.0.0.1", B, tmp / "canary.key", journal=tmp / "journal" / "j.jsonl",
                                         db=tmp / "state.db", allowlist=Allowlist(frozenset({B}), frozenset({B})),
                                         ca_path=pki_dir.ca, port=port)
            result = cc.recover(open_writer, tmp, lambda: q, settle=lambda: None)
            assert not result.ok and not result.resources_ok, result.lines
            assert any("unreadable" in x for x in result.lines), result.lines
            assert swept == [], "resource sweep ran after incomplete adoption"
        else:
            with pytest.raises(CanaryError, match="unreadable"):
                q.adopt() if operation == "adopt" else q.read("rules", r)
        assert set(q.created) == {("rules", r), ("sensors", s)}
        assert _deletes(rb, n) == []
        assert ledger.read_bytes() == before and not (tmp / "archive").exists()
    finally:
        undo()
        q._http.close()
        if q is not p:
            p._http.close()


@pytest.mark.parametrize("recycle", [True, False])
def test_nested_recyclable_link_is_unsupported(planter_rb: Any, pki_dir: PKI, recycle: bool) -> None:
    rb, _, tmp, _ = planter_rb
    p = _planter(planter_rb, pki_dir)
    rb.dump["scenes"]["foreign"] = {"name": "foreign", "owner": "other", "recycle": True, "lights": []}
    child = p.create("resourcelinks", {**_BODIES["resourcelinks"], "recycle": recycle,
                                      "links": ["/scenes/foreign"]})
    parent = p.create("resourcelinks", {**_BODIES["resourcelinks"], "links": [f"/resourcelinks/{child}"]})
    n = len(rb.writes)
    try:
        if recycle:
            with pytest.raises(CanaryError, match="unsupported_nested_cascade"):
                p.remove("resourcelinks", parent)
            assert set(p.created) == {("resourcelinks", parent), ("resourcelinks", child)}
            assert _deletes(rb, n) == []
            assert _ledger_how(tmp, "resourcelinks", parent) is None
            assert _ledger_how(tmp, "resourcelinks", child) is None
        else:
            p.remove("resourcelinks", parent)
            assert _deletes(rb, n) == [f"/resourcelinks/{parent}"]
        assert child in rb.dump["resourcelinks"] and "foreign" in rb.dump["scenes"]
    finally:
        p._http.close()


@pytest.mark.parametrize("cls", ["sensors", "resourcelinks"])
def test_fence_is_rechecked_after_the_identity_read(planter_rb: Any, pki_dir: PKI, cls: str) -> None:
    """The lease is lost while the identity GET is in flight: no DELETE."""
    rb, _, tmp, port = planter_rb
    why: list[str | None] = [None]
    p = CanaryPlanter("127.0.0.1", B, tmp / "canary.key", ca=pki_dir.ca, port=port, ledger=tmp / "canary.jsonl",
                      fence=lambda: why[0])
    rid = p.create(cls, dict(_BODIES[cls]))
    undo = _hook_get(rb, f"/{cls}/{rid}", before=lambda: why.__setitem__(0, "lease lost"))
    n = len(rb.writes)
    try:
        with pytest.raises(CanaryError, match="lease lost"):
            p.remove(cls, rid)
    finally:
        undo()
    assert _deletes(rb, n) == [] and (cls, rid) in p.created and rid in rb.dump[cls]


def test_whitelist_probe_rechecks_the_fence_after_its_config_read(planter_rb: Any, pki_dir: PKI) -> None:
    """Same fence recheck after `probe_whitelist_delete()`'s config read."""
    rb, _, tmp, port = planter_rb
    why: list[str | None] = [None]
    p = CanaryPlanter("127.0.0.1", B, tmp / "canary.key", ca=pki_dir.ca, port=port, fence=lambda: why[0])
    undo = _hook_get(rb, "/config", before=lambda: why.__setitem__(0, "lease lost"))
    try:
        with pytest.raises(CanaryError, match="lease lost"):
            p.probe_whitelist_delete("A" * 40)
    finally:
        undo()
    assert not [w for w in rb.writes if "whitelist" in w[1]]


@pytest.mark.parametrize("target", ["sensors", "rules"])
def test_link_delete_refused_when_a_recyclable_target_is_no_longer_ours(planter_rb: Any, pki_dir: PKI,
                                                                       target: str) -> None:
    """The link's entries did not change, but a target id now holds another
    client's unshared recycle:true resource. Deleting the link would let the bridge GC it: refused, nothing sent.
    Checked for this planter and for a fresh one that adopted the ledger."""
    rb, _, _, _ = planter_rb
    p = _planter(planter_rb, pki_dir)
    tid = p.create(target, dict(_BODIES[target]))
    lid = p.create("resourcelinks", {**_BODIES["resourcelinks"], "links": [f"/{target}/{tid}"]})
    # the target id now holds another client's resource while the entry stands (a swap between the harness's read
    # and its act; a DELETE through the bridge would drop the entry instead, as Middle does: rlink_dangling.json)
    rb.dump[target][tid] = {**rb.dump[target][tid], "name": "theirs", "owner": "someone-else", "recycle": True,
                            "uniqueid": "theirs"}
    n = len(rb.writes)
    for q in (_planter(planter_rb, pki_dir), p):
        if q is not p:
            q.adopt()
        with pytest.raises(CanaryError, match="not ours"):
            q.remove("resourcelinks", lid)
    assert _deletes(rb, n) == [] and lid in rb.dump["resourcelinks"] and rb.dump[target][tid]["name"] == "theirs"


@pytest.mark.parametrize("recycle", [None, 0, 1, "false", [], {}])
@pytest.mark.parametrize("identity", ["ours", "foreign"])
def test_link_delete_refuses_unreadable_target_recycle(planter_rb: Any, pki_dir: PKI,
                                                       recycle: Any, identity: str) -> None:
    """Unknown recycle state never authorizes cascade deletion, even with an unchanged identity."""
    rb, _, tmp, _ = planter_rb
    p = _planter(planter_rb, pki_dir)
    sc = p.create("scenes", dict(_BODIES["scenes"]))
    lid = p.create("resourcelinks", {**_BODIES["resourcelinks"], "links": [f"/scenes/{sc}"]})
    if identity == "foreign":
        rb.dump["scenes"][sc] = {**rb.dump["scenes"][sc], "name": "theirs", "owner": "other"}
    body = {**rb.dump["scenes"][sc], "recycle": recycle}
    if recycle is None:
        body = {}  # the exact listing failure: a live foreign recycle:true scene hidden by an empty body
    undo = _hook_get(rb, "/scenes", reply=lambda: (200, {sc: body}))
    n = len(rb.writes)
    try:
        errors = p.cleanup(lambda x: x[0] == "resourcelinks")
    finally:
        undo()
    assert errors and any("unreadable" in e for e in errors), errors
    assert _deletes(rb, n) == [] and ("resourcelinks", lid) in p.created
    assert lid in rb.dump["resourcelinks"] and sc in rb.dump["scenes"]
    assert _ledger_how(tmp, "resourcelinks", lid) is None


def test_link_delete_allowed_over_our_own_and_non_recyclable_targets(planter_rb: Any, pki_dir: PKI) -> None:
    """The check refuses only a FOREIGN recycle:true target: our own recycle:true scene (the cascade probe), a
    foreign recycle:false target (the cross-key probe) and an absent one leave the link deletable."""
    rb, _, _, _ = planter_rb
    p = _planter(planter_rb, pki_dir)
    sc = p.create("scenes", dict(_BODIES["scenes"]))
    gone = p.create("sensors", dict(_BODIES["sensors"]))
    keep = rb.add_sensor({"name": "Hue Bridge UI memory", "type": "CLIPGenericStatus", "uniqueid": "xk", "modelid": "x",
                          "swversion": "1", "manufacturername": "x", "recycle": False})
    lid = p.create("resourcelinks", {**_BODIES["resourcelinks"],
                                     "links": [f"/scenes/{sc}", f"/sensors/{gone}", f"/sensors/{keep}"]})
    del rb.dump["sensors"][gone]  # absent: nothing to GC
    p.remove("resourcelinks", lid)
    assert lid not in rb.dump["resourcelinks"]


def test_rules_are_deleted_before_a_newer_schedule_they_target(planter_rb: Any, pki_dir: PKI) -> None:
    """Rule (older) targets schedule (newer); the rule DELETE is refused. The schedule must
    still be there and kept, not deleted first because both shared tier 0 (newest first)."""
    rb, _, _, _ = planter_rb
    p = _planter(planter_rb, pki_dir)
    s = p.create("sensors", dict(_BODIES["sensors"]))
    rule = p.create("rules", {**_BODIES["rules"], "conditions": [
        {"address": f"/sensors/{s}/state/status", "operator": "eq", "value": "9"}]})
    sch = p.create("schedules", dict(_BODIES["schedules"]))
    p.mutate("rules", rule, "", {"actions": [{"address": f"/schedules/{sch}", "method": "PUT",
                                              "body": {"status": "enabled"}}]})
    rb.reject_next = lambda m, path, b: [{"error": {"type": 1, "address": path, "description": "unauthorized user"}}] \
        if m == "DELETE" and path == f"/rules/{rule}" else None
    try:
        errors = p.cleanup()
    finally:
        rb.reject_next = None
    assert sch in rb.dump["schedules"] and ("schedules", sch) in p.created, errors
    assert f"/schedules/{sch}" not in _deletes(rb)


def test_adopt_refuses_a_ledger_value_that_does_not_carry_its_nonce(planter_rb: Any, pki_dir: PKI) -> None:
    """A damaged/imported intent whose value matches a REAL sensor's uniqueid but not its own
    nonce cannot prove identity: adopt fails closed, nothing is deleted."""
    rb, _, tmp, _ = planter_rb
    real = rb.add_sensor({"name": "real", "type": "CLIPGenericStatus", "uniqueid": "real-sensor-uid", "modelid": "x",
                          "swversion": "1", "manufacturername": "x"})
    with (tmp / "canary.jsonl").open("a") as f:
        f.write(json.dumps({"op": "intent", "n": 1, "cls": "sensors", "field": "uniqueid",
                            "value": "real-sensor-uid", "nonce": "0badc0de", "links": None}) + "\n")
        f.write(json.dumps({"op": "created", "n": 1, "cls": "sensors", "id": real}) + "\n")
    p = _planter(planter_rb, pki_dir)
    with pytest.raises(CanaryError, match="nonce"):
        p.adopt()
    assert p.cleanup() == [] and real in rb.dump["sensors"]


# ---- the bridge probe harness (tests/e2e/test_p4_probes.py) ---------------------------------------------

class _P4Bridge:
    """The `Bridge` surface `Installed`/`Poller` use, over the served RuleBridge's dump (copies, as a GET returns)."""

    def __init__(self, rb: Any) -> None:
        self.rb = rb
        self.lock = threading.Lock()
        self.full_hook: Callable[[], None] | None = None
        rb.dump["config"].setdefault("UTC", "2026-11-03T12:00:00")

    def get(self, path: str) -> Any:
        node: Any = self.rb.dump
        for part in path.split("/"):
            node = node[part]
        return json.loads(json.dumps(node))

    def full(self) -> dict[str, Any]:
        out: dict[str, Any] = json.loads(json.dumps(self.rb.dump))
        if self.full_hook is not None:
            self.full_hook()  # what changes while the read is in flight
        return out

    def local_now(self) -> Any:
        from datetime import datetime
        return datetime(2026, 11, 3, 12, 0, 0)


@pytest.fixture
def p4(planter_rb: Any, pki_dir: PKI, monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[Any, Any, Any]]:
    import tests.e2e.test_p4_probes as t4
    from tests.compiler.harness import RESULTS as CRESULTS
    monkeypatch.setitem(CRESULTS, "p4_created", [])
    monkeypatch.setitem(CRESULTS, "p4", {})
    monkeypatch.setattr(t4, "PACE_S", 0.0)
    monkeypatch.setattr(t4, "write_evidence", lambda name, data: None)
    made = t4.Made(_planter(planter_rb, pki_dir))
    yield t4, made, _P4Bridge(planter_rb[0])


def test_schedule_baseline_is_read_right_after_its_own_post(p4: Any, planter_rb: Any) -> None:
    """`created` is each schedule's readback taken right after its own POST, before the next
    install; a value the bridge writes later (a fire) never becomes the baseline."""
    t4, made, br = p4
    rb = planter_rb[0]
    clocks = {k: t4._sensor(made, k) for k in ("f1", "f2")}
    inst = t4.Installed()
    inst.install(br, made, "f1", clocks["f1"])
    before = rb.dump["schedules"][inst.schedules["f1"]].get("starttime")
    rb.dump["schedules"][inst.schedules["f1"]]["starttime"] = "POST-FIRE"  # f1 fires while f2 installs
    inst.install(br, made, "f2", clocks["f2"])
    assert inst.created["f1"].get("starttime") == before != "POST-FIRE"
    made.close()


def test_schedule_baseline_carries_no_key_into_evidence(p4: Any, planter_rb: Any) -> None:
    """The baseline readback is probe evidence: the planter's raw key (`owner`, the command address) never leaves
    `read()` (: `f2_oneshot: key-shaped string in evidence, not written`)."""
    from hue_bridge_ui.bridge.client import KEY_SHAPE
    t4, made, br = p4
    canary = planter_rb[1]
    clock = t4._sensor(made, "f2")
    inst = t4.Installed()
    inst.install(br, made, "f2", clock)
    blob = json.dumps(inst.created["f2"])
    assert canary not in blob and not KEY_SHAPE.search(blob), blob
    assert inst.created["f2"]["command"]["address"].startswith("/api/<canary>/")
    absent = "A" * 40  # the removed-key probe's never-whitelisted username
    inst.install(br, made, "nokey", t4._sensor(made, "nokey"), user=f"/api/{absent}")
    blob = json.dumps(inst.created["nokey"])
    assert absent not in blob and not KEY_SHAPE.search(blob), blob
    made.close()


@pytest.mark.parametrize("failure", ["identity", "unreadable", "listing", "refusal"])
def test_canary_diagnostics_mask_resource_credentials(p4: Any, planter_rb: Any,
                                                    monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    t4, made, br = p4
    key = planter_rb[1]
    other = synthetic_key()
    clock = t4._sensor(made, "f1")
    sid = t4._schedule(made, "f1", clock, "W127/T12:01:00")
    payload = {"owner": key, "command": {"address": f"/api/{other}/sensors/{clock}/state"},
               "description": "not our nonce"}
    real_get = made.p._get
    monkeypatch.setattr(made.p, "_get", lambda path: (200, payload))
    with pytest.raises(CanaryError) as caught:
        if failure == "identity":
            made.p.read("schedules", sid)
        elif failure == "unreadable":
            made.p._own("sensors", clock)
        elif failure == "listing":
            made.p._listing("schedules")
        else:
            made.p._check([{"error": payload}], "create schedules")
    from urllib.parse import quote
    text = str(caught.value)
    assert all(value not in text for value in (key, other, quote(key, safe=""), quote(other, safe="")))
    monkeypatch.setattr(made.p, "_get", real_get)
    made.close()


@pytest.mark.parametrize("failure", ["readback", "post"])
def test_absent_key_probe_only_accepts_definite_post_refusal(p4: Any, planter_rb: Any,
                                                           monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    t4, made, br = p4
    rb = planter_rb[0]
    evidence: dict[str, Any] = {}
    monkeypatch.setattr(t4, "write_evidence", lambda name, data: evidence.__setitem__(name, data))
    monkeypatch.setattr(t4.Poller, "__enter__", lambda self: self)
    monkeypatch.setattr(t4.Poller, "__exit__", lambda *args: None)
    real_get = br.get
    br.to_utc = lambda d: d
    br.utc_minus_local = t4.timedelta(0)
    tick = [t4.datetime(2026, 11, 3, 12, 0, 0)]
    def get(path: str) -> Any:
        if path == "config":
            tick[0] += t4.timedelta(seconds=400)
            return {"UTC": tick[0].strftime(t4.LT)}
        return real_get(path)
    monkeypatch.setattr(br, "get", get)
    real_get_resource = made.p._get
    seen: list[str] = []
    def get_resource(path: str) -> Any:
        if path.startswith("/schedules/") and "nokey" in rb.dump["schedules"].get(path.split("/")[-1], {}).get("name", "") and not seen:
            seen.append(path)
            return 200, [{"error": {"type": 1, "address": path, "description": "unauthorized user"}}]
        return real_get_resource(path)
    monkeypatch.setattr(made.p, "_get", get_resource)
    if failure == "post":
        rb.reject_next = lambda method, path, body: [{"error": {"type": 1, "address": path,
            "description": "unauthorized user"}}] if method == "POST" and path == "/schedules" and \
            "nokey" in body.get("name", "") else None
    try:
        if failure == "readback":
            with pytest.raises(CanaryError, match="not ours.*unauthorized user"):
                t4.test_schedule_forms(br, made.p)
            assert seen and "removed_key_schedule" not in evidence
        else:
            t4.test_schedule_forms(br, made.p)
            assert evidence["removed_key_schedule"]["create_refused"] and not seen
        assert made.p.created == [], "cleanup must run even after a failed readback"
    finally:
        rb.reject_next = None
        made.close()


def test_schedule_baseline_refuses_a_readback_that_is_not_ours(p4: Any, planter_rb: Any,
                                                              monkeypatch: pytest.MonkeyPatch) -> None:
    """The baseline read goes through the planter's identity predicate: another resource at the id raises."""
    t4, made, br = p4
    rb = planter_rb[0]
    real = made.p.create

    def create(cls: str, body: dict[str, Any]) -> str:
        rid: str = real(cls, body)
        if cls == "schedules":
            rb.dump["schedules"][rid]["description"] = "theirs"  # autodeleted; the id reused before our read
        return rid
    monkeypatch.setattr(made.p, "create", create)
    clock = t4._sensor(made, "f1")
    with pytest.raises(CanaryError, match="not ours"):
        t4.Installed().install(br, made, "f1", clock)
    made.close()


def test_poller_traces_only_schedules_registered_before_its_read(p4: Any) -> None:
    """A schedule registered while `full()` is in flight is not in that read: no false
    `present: false` row stamped before it existed."""
    t4, _, br = p4
    schedules: dict[str, str] = {}
    poll = t4.Poller(br, {}, schedules)
    br.full_hook = lambda: schedules.__setitem__("f4", "999")  # an install completes during the read
    poll.poll()
    assert "f4" not in poll.trace, poll.trace


def test_probe_success_is_recorded_only_after_its_cleanup(p4: Any, planter_rb: Any) -> None:
    """A refused cleanup DELETE leaves the probe NOT successful in the results the session
    grades, so `byte_equal`'s `all(_results().values())` sees it."""
    t4, made, _ = p4
    rb = planter_rb[0]
    rule = made.create("rules", dict(_BODIES["rules"]))
    rb.reject_next = lambda m, path, b: [{"error": {"type": 1, "address": path, "description": "unauthorized user"}}] \
        if m == "DELETE" and path == f"/rules/{rule}" else None
    t4._ok("rlink_cap", lambda: {"x": 1}, made)
    try:
        with pytest.raises(AssertionError):
            made.close()
    finally:
        rb.reject_next = None
    assert t4._results()["rlink_cap"] is False, "success recorded before its cleanup"
    made.close()
    assert t4._results()["rlink_cap"] is True
