"""The physical bridge the live rig drives: private rig configuration, never a literal in the tree.

The offline tests run on the invented fixture house (`tests/_fixtures.MIDDLE` @ 192.0.2.201). The live rig drives a
real bridge whose id and address stay out of the repository. They come from, in order:
  1. env `HUE_BRIDGE_UI_RIG_BRIDGE_ID` + `HUE_BRIDGE_UI_RIG_BRIDGE_HOST` (both, or neither);
  2. the JSON file `HUE_BRIDGE_UI_RIG_TARGET_FILE`, default `~/.config/hue_bridge_ui/rig-target.json`:
     {"bridge_id": "<16 hex>", "host": "<bridge IPv4>"}.
With neither, the target is the fixture identity and `configured` is False: the coordinator then refuses every
non-loopback run, so an unconfigured host can never point a live run at a TEST-NET address.
Stdlib only: `tests/harness/coordinator.py` imports this and must stay importable without the package.
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
from collections.abc import Mapping, MutableMapping, Sequence
from dataclasses import dataclass
from pathlib import Path

FIXTURE_BRIDGE, FIXTURE_HOST = "EC5EEDFFFEAF55DC", "192.0.2.201"  # tests/_fixtures.MIDDLE, IPS[2]
DEFAULT_FILE = Path("~/.config/hue_bridge_ui/rig-target.json")
_ID = re.compile(r"[0-9A-F]{16}")


class RigTargetError(ValueError):
    pass


@dataclass(frozen=True)
class RigTarget:
    bridge: str
    host: str
    configured: bool


def _checked(bridge: object, host: object, where: str) -> RigTarget:
    if not isinstance(bridge, str) or not _ID.fullmatch(bridge.upper()):
        raise RigTargetError(f"{where}: bridge id must be 16 hex digits")
    if not isinstance(host, str):
        raise RigTargetError(f"{where}: host must be an IPv4 address")
    try:
        addr = ipaddress.IPv4Address(host)
    except ValueError as e:
        raise RigTargetError(f"{where}: host must be an IPv4 address") from e
    if addr.is_loopback or addr.is_unspecified:
        # the coordinator exempts loopback as a fake bridge: a loopback live target would skip ownership
        raise RigTargetError(f"{where}: a live target is never a loopback address")
    return RigTarget(bridge.upper(), host, True)


def load(env: Mapping[str, str] | None = None) -> RigTarget:
    env = os.environ if env is None else env
    bid, host = env.get("HUE_BRIDGE_UI_RIG_BRIDGE_ID"), env.get("HUE_BRIDGE_UI_RIG_BRIDGE_HOST")
    if bid or host:
        if not (bid and host):
            raise RigTargetError("set both HUE_BRIDGE_UI_RIG_BRIDGE_ID and HUE_BRIDGE_UI_RIG_BRIDGE_HOST, or neither")
        return _checked(bid, host, "env")
    path = Path(env.get("HUE_BRIDGE_UI_RIG_TARGET_FILE") or DEFAULT_FILE).expanduser()
    if not path.is_file():
        return RigTarget(FIXTURE_BRIDGE, FIXTURE_HOST, False)
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise RigTargetError(f"{path}: expected a JSON object")
    return _checked(data.get("bridge_id"), data.get("host"), str(path))


@dataclass(frozen=True)
class Executor:
    ssh_alias: str  # what a client ssh-es to
    hostname: str  # the executor's own hostname (upper case)
    home: str  # the executor account's home: the coordinator's state and code live under it


# Unconfigured: a stand-in no live executor carries. The bridge target is then unconfigured too, so the coordinator
# refuses every live run whatever host it runs on.
FIXTURE_EXECUTOR = Executor("rig-executor", "RIG-EXECUTOR", "/var/lib/hue-bridge-ui-rig")


def target_file(env: Mapping[str, str] | None = None) -> Path:
    """The private rig file this process reads (env `HUE_BRIDGE_UI_RIG_TARGET_FILE`, else the default)."""
    env = os.environ if env is None else env
    return Path(env.get("HUE_BRIDGE_UI_RIG_TARGET_FILE") or DEFAULT_FILE).expanduser()


def _file(env: Mapping[str, str]) -> dict[str, object]:
    path = target_file(env)
    if not path.is_file():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise RigTargetError(f"{path}: expected a JSON object")
    return data


def executor(env: Mapping[str, str] | None = None) -> Executor:
    """The rig executor, from the rig-target file's optional object
    `"executor": {"ssh_alias": "<alias>", "hostname": "<hostname>", "home": "<absolute path>"}`. Read from the file
    only, never from env: the executor's state root must be one place per bridge whichever client asks."""
    data = _file(os.environ if env is None else env).get("executor")
    if data is None:
        return FIXTURE_EXECUTOR
    if not isinstance(data, dict):
        raise RigTargetError("executor: expected a JSON object")
    alias, host, home = data.get("ssh_alias"), data.get("hostname"), data.get("home")
    if not (isinstance(alias, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._@-]*", alias)):
        raise RigTargetError("executor.ssh_alias must be an ssh host alias")
    if not (isinstance(host, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]*", host)):
        raise RigTargetError("executor.hostname must be a host name")
    if not (isinstance(home, str) and Path(home).is_absolute()):
        raise RigTargetError("executor.home must be an absolute path")
    return Executor(alias, host.upper(), home)


def setting(name: str, env_var: str, env: Mapping[str, str] | None = None) -> str | None:
    """A private rig setting (a key file, a secret reference, a helper directory): env `env_var` first, then the
    rig-target file's top-level `name`, else None (the caller then refuses its live step)."""
    env = os.environ if env is None else env
    if env.get(env_var):
        return env[env_var]
    value = _file(env).get(name)
    if value is not None and not isinstance(value, str):
        raise RigTargetError(f"{name}: expected a string")
    return value


def fixture_stands_in(env: MutableMapping[str, str], argv: Sequence[str]) -> None:
    """pytest sessions (tests/conftest.py, before anything imports the harness or tests._fixtures). Offline (no
    `--mode=acceptance` in argv) the fixture house IS the target, whatever this host has configured: the offline rigs
    exercise the coordinator against `MIDDLE@192.0.2.201`. A live session keeps the configured target (env, which
    the coordinator executor sets explicitly, or the file). Outside pytest nothing calls this, so an unconfigured
    coordinator process still refuses every live run."""
    live = "--mode=acceptance" in argv or any(a == "--mode" and b == "acceptance" for a, b in zip(argv, argv[1:]))
    if live:
        return
    env["HUE_BRIDGE_UI_RIG_BRIDGE_ID"], env["HUE_BRIDGE_UI_RIG_BRIDGE_HOST"] = FIXTURE_BRIDGE, FIXTURE_HOST
