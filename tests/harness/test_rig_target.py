"""The live rig target is private configuration.

Every value here is synthetic: `0123456789ABCDEF` @ 198.51.100.7 (RFC 5737 TEST-NET-2) stands for the private
target. Each case runs the coordinator in a fresh interpreter, so the offline session's stand-in (tests/conftest.py)
does not apply.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests._fixtures import IPS, MIDDLE
from tests.harness import rig_target

REPO = Path(__file__).resolve().parents[2]
LIVE_ID, LIVE_HOST = "0123456789ABCDEF", "198.51.100.7"
PROBE = """
import json, sys
from tests.harness import coordinator as c
out = {"bridge": c.BRIDGE, "root": c.ROOT.name, "configured": c.TARGET.configured}
for name, host, bridge in json.loads(sys.argv[1]):
    try:
        out[name] = repr(c.require_owner(host, bridge))
    except c.CoordinatorRefused as e:
        out[name] = "refused: " + str(e)
print(json.dumps(out))
"""
CALLS = [["fixture", IPS[2], MIDDLE], ["live", LIVE_HOST, LIVE_ID], ["loopback", "127.0.0.1", MIDDLE]]


def _probe(tmp_path: Path, **extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("HUE_BRIDGE_UI_")}
    env.update({"PYTHONPATH": str(REPO), "HOME": str(tmp_path),
                "HUE_BRIDGE_UI_RIG_TARGET_FILE": str(tmp_path / "absent.json"), **extra})
    r = subprocess.run([sys.executable, "-c", PROBE, json.dumps(CALLS)], cwd=REPO, env=env, capture_output=True,
                       text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    out: dict[str, str] = json.loads(r.stdout)
    return out


def test_configured_target_is_accepted_and_the_fixture_refused(tmp_path: Path) -> None:
    out = _probe(tmp_path, HUE_BRIDGE_UI_RIG_BRIDGE_ID=LIVE_ID.lower(), HUE_BRIDGE_UI_RIG_BRIDGE_HOST=LIVE_HOST)
    assert (out["bridge"], out["root"], out["configured"]) == (LIVE_ID, LIVE_ID, True)
    assert out["fixture"] == f"refused: live rig executor is authorized only for Middle {LIVE_ID} (the configured target)"
    # past the identity check: refused only because this is not the executor holding the ownership lock
    assert out["live"] == "refused: live rig must run in the coordinator executor"
    assert out["loopback"] == "None"


def test_target_file_is_read(tmp_path: Path) -> None:
    f = tmp_path / "rig-target.json"
    f.write_text(json.dumps({"bridge_id": LIVE_ID, "host": LIVE_HOST}))
    out = _probe(tmp_path, HUE_BRIDGE_UI_RIG_TARGET_FILE=str(f))
    assert out["bridge"] == LIVE_ID and out["live"] == "refused: live rig must run in the coordinator executor"
    assert out["fixture"].startswith("refused: live rig executor is authorized only")


def test_unconfigured_refuses_every_live_host(tmp_path: Path) -> None:
    out = _probe(tmp_path)
    assert (out["bridge"], out["configured"]) == (MIDDLE, False)
    for name in ("fixture", "live"):
        assert out[name].startswith("refused: no live rig target configured"), out[name]
    assert out["loopback"] == "None"


@pytest.mark.parametrize("env", [{"HUE_BRIDGE_UI_RIG_BRIDGE_ID": LIVE_ID}, {"HUE_BRIDGE_UI_RIG_BRIDGE_HOST": LIVE_HOST},
                                 {"HUE_BRIDGE_UI_RIG_BRIDGE_ID": "XYZ", "HUE_BRIDGE_UI_RIG_BRIDGE_HOST": LIVE_HOST},
                                 {"HUE_BRIDGE_UI_RIG_BRIDGE_ID": LIVE_ID, "HUE_BRIDGE_UI_RIG_BRIDGE_HOST": "rig-host; rm"},
                                 {"HUE_BRIDGE_UI_RIG_BRIDGE_ID": LIVE_ID, "HUE_BRIDGE_UI_RIG_BRIDGE_HOST": "127.0.0.1"},
                                 {"HUE_BRIDGE_UI_RIG_BRIDGE_ID": LIVE_ID, "HUE_BRIDGE_UI_RIG_BRIDGE_HOST": "0.0.0.0"}])
def test_half_or_malformed_config_is_an_error(env: dict[str, str]) -> None:
    with pytest.raises(rig_target.RigTargetError):
        rig_target.load(env)


def test_offline_sessions_always_target_the_fixture_and_live_ones_keep_theirs(tmp_path: Path) -> None:
    """a host with the private target configured still runs the offline suite on the fixture."""
    f = tmp_path / "t.json"
    f.write_text(json.dumps({"bridge_id": LIVE_ID, "host": LIVE_HOST}))
    fixture = rig_target.RigTarget(MIDDLE, IPS[2], True)
    for env in ({"HUE_BRIDGE_UI_RIG_TARGET_FILE": str(tmp_path / "absent.json")}, {"HUE_BRIDGE_UI_RIG_TARGET_FILE": str(f)},
                {"HUE_BRIDGE_UI_RIG_BRIDGE_ID": LIVE_ID, "HUE_BRIDGE_UI_RIG_BRIDGE_HOST": LIVE_HOST}):
        offline = dict(env)
        rig_target.fixture_stands_in(offline, ["pytest", "tests/compiler", "-q"])
        assert rig_target.load(offline) == fixture
        for argv in (["pytest", "--mode=acceptance"], ["pytest", "--mode", "acceptance"]):
            live = dict(env)
            rig_target.fixture_stands_in(live, argv)
            assert live == env
    assert rig_target.load({"HUE_BRIDGE_UI_RIG_TARGET_FILE": str(f)}).bridge == LIVE_ID
    assert (rig_target.FIXTURE_BRIDGE, rig_target.FIXTURE_HOST) == (MIDDLE, IPS[2])


def test_the_offline_session_runs_on_the_fixture() -> None:
    from tests import _fixtures
    from tests.harness import coordinator as c
    assert (c.BRIDGE, c.BRIDGE_HOST, c.TARGET.configured) == (MIDDLE, IPS[2], True)
    assert _fixtures.DEV_BRIDGE == MIDDLE


EXECUTOR_PROBE = """
import json, socket
from pathlib import Path
from tests.harness import coordinator as c
print(json.dumps([c.RIG_HOST, str(c.ROOT), str(c.CODE), str(c.LEGACY), sorted(c.EXECUTOR_HOSTS), c.executor_host()]))
"""


def _executor_probe(tmp_path: Path, **extra: str) -> list[object]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("HUE_BRIDGE_UI_")}
    env.update({"PYTHONPATH": str(REPO), "HOME": str(tmp_path), **extra})
    r = subprocess.run([sys.executable, "-c", EXECUTOR_PROBE], cwd=REPO, env=env, capture_output=True, text=True,
                       timeout=60)
    assert r.returncode == 0, r.stderr
    out: list[object] = json.loads(r.stdout)
    return out


def test_the_executor_comes_from_the_private_file(tmp_path: Path) -> None:
    f = tmp_path / "rig-target.json"
    f.write_text(json.dumps({"bridge_id": LIVE_ID, "host": LIVE_HOST,
                             "executor": {"ssh_alias": "rig-a", "hostname": "box-a", "home": "/srv/rig-a"}}))
    out = _executor_probe(tmp_path, HUE_BRIDGE_UI_RIG_TARGET_FILE=str(f))
    assert out == ["rig-a", f"/srv/rig-a/.local/state/hue-bridge-ui-rig-coordinator/{LIVE_ID}",
                   "/srv/rig-a/.local/share/hue-bridge-ui-rig-coordinator", f"/srv/rig-a/.local/state/hue-bridge-ui-rig/{LIVE_ID}",
                   ["BOX-A"], False]
    # the client's env picks the ssh alias only, never the executor's state root
    out = _executor_probe(tmp_path, HUE_BRIDGE_UI_RIG_TARGET_FILE=str(f), HUE_BRIDGE_UI_RIG_HOST="rig-b")
    assert out[:2] == ["rig-b", f"/srv/rig-a/.local/state/hue-bridge-ui-rig-coordinator/{LIVE_ID}"]


def test_an_unconfigured_executor_is_the_neutral_stand_in(tmp_path: Path) -> None:
    fx = rig_target.FIXTURE_EXECUTOR
    out = _executor_probe(tmp_path, HUE_BRIDGE_UI_RIG_TARGET_FILE=str(tmp_path / "absent.json"))
    assert out == [fx.ssh_alias, f"{fx.home}/.local/state/hue-bridge-ui-rig-coordinator/{MIDDLE}",
                   f"{fx.home}/.local/share/hue-bridge-ui-rig-coordinator", f"{fx.home}/.local/state/hue-bridge-ui-rig/{MIDDLE}",
                   [fx.hostname], False]


@pytest.mark.parametrize("executor", [
    "rig-a", {"ssh_alias": "-oProxyCommand=x", "hostname": "box-a", "home": "/srv/rig-a"},
    {"ssh_alias": "rig-a", "hostname": "box a", "home": "/srv/rig-a"},
    {"ssh_alias": "rig-a", "hostname": "box-a", "home": "relative/home"}, {"ssh_alias": "rig-a"},
])
def test_a_malformed_executor_is_an_error(tmp_path: Path, executor: object) -> None:
    f = tmp_path / "rig-target.json"
    f.write_text(json.dumps({"executor": executor}))
    with pytest.raises(rig_target.RigTargetError):
        rig_target.executor({"HUE_BRIDGE_UI_RIG_TARGET_FILE": str(f)})


def test_a_setting_is_env_then_file_then_unset(tmp_path: Path) -> None:
    f = tmp_path / "rig-target.json"
    f.write_text(json.dumps({"front_ca": "/srv/ca.crt", "bad": 3}))
    env = {"HUE_BRIDGE_UI_RIG_TARGET_FILE": str(f)}
    assert rig_target.setting("front_ca", "HUE_BRIDGE_UI_FRONT_CA", env) == "/srv/ca.crt"
    assert rig_target.setting("front_ca", "HUE_BRIDGE_UI_FRONT_CA", {**env, "HUE_BRIDGE_UI_FRONT_CA": "/x.crt"}) == "/x.crt"
    assert rig_target.setting("browser_lib", "HUE_BRIDGE_UI_BROWSER_LIB", env) is None
    assert rig_target.setting("front_ca", "HUE_BRIDGE_UI_FRONT_CA", {"HUE_BRIDGE_UI_RIG_TARGET_FILE": str(tmp_path / "no")}) is None
    with pytest.raises(rig_target.RigTargetError):
        rig_target.setting("bad", "HUE_BRIDGE_UI_BAD", env)


def test_the_supervised_child_reads_the_executors_own_rig_file(tmp_path: Path) -> None:
    """execute() hands the child the rig file the executor itself resolved, and run_owned keeps it, so the child
    sees the same executor (an executor started with a non-default file is not refused by its own child)."""
    f = tmp_path / "rig-target.json"
    f.write_text(json.dumps({"bridge_id": LIVE_ID, "host": LIVE_HOST,
                             "executor": {"ssh_alias": "rig-a", "hostname": "box-a", "home": "/srv/rig-a"}}))
    probe = ("import json; from tests.harness import coordinator as c; "
             "print(json.dumps([str(c.TARGET_FILE), str(c.ROOT)]))")
    env = {k: v for k, v in os.environ.items() if not k.startswith("HUE_BRIDGE_UI_")}
    env.update({"PYTHONPATH": str(REPO), "HOME": str(tmp_path), "HUE_BRIDGE_UI_RIG_TARGET_FILE": str(f)})
    r = subprocess.run([sys.executable, "-c", probe], cwd=REPO, env=env, capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout) == [str(f), f"/srv/rig-a/.local/state/hue-bridge-ui-rig-coordinator/{LIVE_ID}"]
    from tests.harness import coordinator as c
    assert "HUE_BRIDGE_UI_RIG_TARGET_FILE" in c.supervised_env({"HUE_BRIDGE_UI_RIG_TARGET_FILE": str(f)},
                                                        keep=frozenset({"HUE_BRIDGE_UI_RIG_TARGET_FILE"}))
    import inspect
    assert "HUE_BRIDGE_UI_RIG_TARGET_FILE=str(TARGET_FILE)" in inspect.getsource(c.execute)
    assert '"HUE_BRIDGE_UI_RIG_TARGET_FILE"' in inspect.getsource(c.run_owned)
