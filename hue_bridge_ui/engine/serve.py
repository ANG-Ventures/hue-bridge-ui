"""The engine process (`python -m hue_bridge_ui.engine serve`). Every fail-closed start refusal has a
section in `docs/runbooks/engine-start-refusals.md`; `checks()` is the one place they are decided.

Environment:
    HUE_BRIDGE_UI_ENGINE             on | off (unset = off; anything else refuses to start)
    HUE_BRIDGE_UI_ENGINE_BROKER      HOST:PORT of the MQTT broker (required)
    HUE_BRIDGE_UI_ENGINE_MQTT_USER / HUE_BRIDGE_UI_ENGINE_MQTT_PASSWORD_FILE
    HUE_BRIDGE_UI_ENGINE_Z2M_BASE    Z2M base_topic (default zigbee2mqtt)
    HUE_BRIDGE_UI_ENGINE_LISTEN      HOST:PORT for the v1 API; never 0.0.0.0 / ::
    HUE_BRIDGE_UI_ENGINE_TZ          IANA zone; default the process TZ, else UTC (`hue_bridge_ui.engine.clock.default_tz`)
    HUE_BRIDGE_UI_BRIDGES            the Hue bridges the broker host must never be
    HUE_BRIDGE_UI_ENGINE_TEST_DIAL   bench-only positive control: dial HOST:PORT once at start
    HUE_BRIDGE_UI_ENGINE_DAYLIGHT    LAT,LON[,SUNRISE_OFFSET_MIN,SUNSET_OFFSET_MIN[,SENSOR_ID]]: the Daylight sensor
                              (default offsets 30,-30, id 1; unset = no Daylight sensor). Never logged.
"""

from __future__ import annotations

import logging
import os
import shutil
import socket
import subprocess
import sys
import time
from collections.abc import Callable, Mapping
from pathlib import Path

from hue_bridge_ui.core.bridges import parse_bridges, refuse_hue_host
from hue_bridge_ui.engine.clock import SystemClock, default_tz
from hue_bridge_ui.engine.core import Engine, EngineConfig, StartRefused, kill_switch
from hue_bridge_ui.engine.daylight import DaylightConfig
from hue_bridge_ui.engine.mqtt import DEFAULT_BASE, PahoTransport
from hue_bridge_ui.engine.store import StoreRefused

__all__ = ["checks", "daylight_from_env", "run"]

log = logging.getLogger("hue_bridge_ui.engine")
RUNBOOK = "docs/runbooks/engine-start-refusals.md"


def _clock_unsynced() -> bool:
    """True only when timedatectl explicitly says the clock is not synchronised."""
    if shutil.which("timedatectl") is None:
        return False
    r = subprocess.run(["timedatectl", "show", "-p", "NTPSynchronized", "--value"], capture_output=True, text=True)
    return r.returncode == 0 and r.stdout.strip() == "no"


def daylight_from_env(env: Mapping[str, str]) -> DaylightConfig | None:
    raw = env.get("HUE_BRIDGE_UI_ENGINE_DAYLIGHT", "").strip()
    if not raw:
        return None
    parts = [p.strip() for p in raw.split(",")]
    try:
        lat, lon = float(parts[0]), float(parts[1])
        rise = int(parts[2]) if len(parts) > 2 else 30
        sset = int(parts[3]) if len(parts) > 3 else -30
    except (ValueError, IndexError):
        raise StartRefused("HUE_BRIDGE_UI_ENGINE_DAYLIGHT is not LAT,LON[,RISE,SET[,ID]]  [#daylight-config]") from None
    sid = parts[4] if len(parts) > 4 and parts[4] else "1"
    if len(parts) > 5 or not (sid.isascii() and sid.isdigit() and int(sid) > 0):
        raise StartRefused("HUE_BRIDGE_UI_ENGINE_DAYLIGHT is not LAT,LON[,RISE,SET[,ID]]  [#daylight-config]")
    if not (-90 <= lat <= 90 and -180 <= lon <= 180 and abs(rise) <= 120 and abs(sset) <= 120):
        raise StartRefused("HUE_BRIDGE_UI_ENGINE_DAYLIGHT out of range  [#daylight-config]")
    return DaylightConfig(lat, lon, rise, sset, str(int(sid)))


def checks(env: Mapping[str, str], *, clock_unsynced: Callable[[], bool] = _clock_unsynced) -> tuple[bool, str, int, str]:
    """The start refusals that need no broker: (enabled, broker host, broker port, listen host)."""
    enabled = kill_switch(env)  # unknown value
    if clock_unsynced():
        raise StartRefused("host clock not synchronised (timedatectl NTPSynchronized=no)  [#clock-unsynchronised]")
    broker = env.get("HUE_BRIDGE_UI_ENGINE_BROKER", "")
    host, _, port = broker.rpartition(":")
    if not host or not port.isdigit():
        raise StartRefused(f"HUE_BRIDGE_UI_ENGINE_BROKER={broker!r} is not HOST:PORT  [#broker-config]")
    try:
        refuse_hue_host(host, parse_bridges(env.get("HUE_BRIDGE_UI_BRIDGES", "")))
    except ValueError as e:
        raise StartRefused(f"{e}  [#broker-is-a-hue-bridge]") from None
    listen = env.get("HUE_BRIDGE_UI_ENGINE_LISTEN", "127.0.0.1:8443")
    lhost = listen.rpartition(":")[0].strip("[]")
    if lhost in ("0.0.0.0", "::", ""):
        raise StartRefused(f"HUE_BRIDGE_UI_ENGINE_LISTEN={listen!r}: the engine never binds every interface  [#bind]")
    return enabled, host, int(port), listen


def _test_dial(env: Mapping[str, str]) -> None:
    """ planted positive control on the bench: one TCP connect to a Hue IP, expected to FAIL (no route)."""
    target = env.get("HUE_BRIDGE_UI_ENGINE_TEST_DIAL")
    if not target:
        return
    h, _, p = target.rpartition(":")
    try:
        socket.create_connection((h, int(p)), timeout=2).close()
        log.error("TEST DIAL %s CONNECTED: the network gate is open", target)
    except OSError as e:
        log.warning("test dial %s failed as expected: %s", target, type(e).__name__)


def run(state: Path, env: Mapping[str, str] | None = None) -> int:
    e_env = dict(os.environ if env is None else env)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    try:
        enabled, host, port, listen = checks(e_env)
        bid = (state / "bridge-id").read_text().strip()
        bridges = parse_bridges(e_env.get("HUE_BRIDGE_UI_BRIDGES", ""))
        pw_file = e_env.get("HUE_BRIDGE_UI_ENGINE_MQTT_PASSWORD_FILE")
        transport = PahoTransport(host, port, username=e_env.get("HUE_BRIDGE_UI_ENGINE_MQTT_USER"),
                                  password=Path(pw_file).read_text().strip() if pw_file else None,
                                  base=e_env.get("HUE_BRIDGE_UI_ENGINE_Z2M_BASE", DEFAULT_BASE),
                                  check_host=lambda h: refuse_hue_host(h, bridges))
        eng = Engine(EngineConfig(bid, base=e_env.get("HUE_BRIDGE_UI_ENGINE_Z2M_BASE", DEFAULT_BASE), enabled=enabled,
                                  daylight=daylight_from_env(e_env)),
                     state_dir=state, clock=SystemClock(e_env.get("HUE_BRIDGE_UI_ENGINE_TZ") or default_tz(e_env)),
                     transport=transport)
    except (StartRefused, StoreRefused, OSError) as err:
        log.critical("refusing to start: %s (runbook: %s)", err, RUNBOOK)
        return 2
    _test_dial(e_env)
    from hue_bridge_ui.engine.api import serve

    lhost, _, lport = listen.rpartition(":")
    eng.connect()
    with serve(eng, state / "pki" / "leaf.pem", state / "pki" / "leaf.key", host=lhost.strip("[]"), port=int(lport)):
        log.info("engine %s serving on %s (HUE_BRIDGE_UI_ENGINE=%s)", bid, listen, "on" if enabled else "off")
        try:
            while True:
                eng.pump()
                eng.tick()
                time.sleep(0.1)
        except KeyboardInterrupt:
            return 0
        finally:
            transport.close()
            eng.store.close()


if __name__ == "__main__":
    sys.exit(run(Path(sys.argv[1])))
