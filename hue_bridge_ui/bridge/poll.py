"""v1 poll loop + startup: every 30 s re-read rules/sensors/schedules/
resourcelinks/groups/scenes, refresh the whitelist (tokeniser input), and on
startup / resync rebuild every class incl. lights from one full read.

`check_apiversion()` refuses to start unless every bridge reports the pinned
API version (default `>=1.78.0`; `HUE_BRIDGE_UI_API_PIN`).
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Mapping
from typing import Any, Protocol

from hue_bridge_ui.bridge import scenestates
from hue_bridge_ui.bridge.cache import V1_CLASSES, BridgeMeta, ResourceCache
from hue_bridge_ui.bridge.client import AlertHook, BridgeError

__all__ = ["POLL_CLASSES", "ApiVersionError", "BridgeReader", "Poller", "check_apiversion"]

POLL_CLASSES = ("rules", "sensors", "schedules", "resourcelinks", "groups", "scenes")
POLL_FAIL_ALERT_AFTER = 3


class ApiVersionError(RuntimeError):
    """A bridge's apiversion is not the pinned one: refuse to start."""


def _version(v: str) -> tuple[int, ...] | None:
    try:  # "²" passes isdigit() and int() refuses it: unparseable, so the pin refuses it
        return tuple(int(x) for x in v.split(".")) if all(x.isdigit() for x in v.split(".")) else None
    except ValueError:
        return None


def pin_ok(apiversion: object, pin: str, exact: bool = False) -> bool:
    """`pin` is a prefix ("1.78."), or ">=FLOOR" (">=1.78.0": the same major version, at or above FLOOR)."""
    v = str(apiversion or "")
    if exact or not pin.startswith(">="):
        return bool(pin) and (v == pin if exact else v.startswith(pin))
    have, floor = _version(v), _version(pin[2:].strip())
    return have is not None and floor is not None and have[0] == floor[0] and have >= floor


def check_apiversion(bridge_id: str, apiversion: object, pin: str, exact: bool = False) -> str:
    """`exact` (a `kind=engine` entry) pins the whole string; otherwise `pin` is a prefix."""
    v = str(apiversion or "")
    if not pin_ok(v, pin, exact):
        x = "" if exact or pin.startswith(">=") else "x"
        raise ApiVersionError(f"{bridge_id}: apiversion {v!r} is not pinned {pin!r}{x}; "
                              f"refusing to start")
    return v


class BridgeReader(Protocol):
    bridge_id: str
    ip: str

    def refresh_whitelist(self) -> Mapping[str, Any]: ...

    def full(self) -> dict[str, Any]: ...

    def get_class(self, cls: str) -> dict[str, Any]: ...

    def capabilities(self) -> dict[str, Any]: ...


def _noop_alert(kind: str, bridge_id: str, detail: str) -> None:
    return None


class Poller:
    def __init__(self, reader: BridgeReader, cache: ResourceCache, *, pin: str = ">=1.78.0",
                 interval: float = 30.0, alert: AlertHook = _noop_alert,
                 clock: Callable[[], float] = time.time, exact: bool = False,
                 scene_reads: int = scenestates.SCENE_READS_PER_PASS) -> None:
        self.reader = reader
        self.scene_reads = scene_reads
        self.scene_misses: dict[str, scenestates.Miss] = {}  # scenes whose own read failed, backed off
        self.exact = exact
        self.bridge_id = reader.bridge_id
        self.cache = cache
        self.pin = pin
        self.interval = interval
        self.alert = alert
        self.clock = clock
        self._stop = threading.Event()
        self._resync = threading.Event()
        self._thread: threading.Thread | None = None
        # the bridge has not started yet (unreachable at start, e.g. it got a new address): `run` retries
        # `retry_startup` every interval, and `on_up(bridge_id)` runs once it has started; a late ApiVersionError goes
        # to `on_refused(bridge_id, error)` (the runtime's boot-time refusal path)
        self.pending = False
        self.on_up: Callable[[str], None] | None = None
        self.on_refused: Callable[[str, ApiVersionError], None] | None = None

    def startup(self) -> None:
        """Full read -> apiversion check -> rebuild every class. Raises ApiVersionError."""
        dump = self.reader.full()
        check_apiversion(self.bridge_id, (dump.get("config") or {}).get("apiversion"), self.pin, self.exact)
        self.cache.rebuild(self.bridge_id, dump, classes=V1_CLASSES)
        m = self.cache.meta[self.bridge_id]
        m.ip = self.reader.ip
        m.reachable = True
        m.last_poll_at = m.last_poll_ok_at = self.clock()
        self._read_caps()

    def retry_startup(self) -> bool:
        """Whitelist + `startup` for a pending bridge. False (recorded as a failed poll: unreachable, alerted as at
        runtime) when it cannot be read; raises ApiVersionError like `startup`."""
        try:
            self.reader.refresh_whitelist()
            self.startup()
        except BridgeError as e:
            self._failed(e)
            return False
        self.pending = False
        m = self.cache.meta[self.bridge_id]
        m.poll_failures, m.last_error = 0, ""
        self.cache.save_meta(self.bridge_id)
        if self.on_up is not None:
            self.on_up(self.bridge_id)
        return True

    def _failed(self, e: BridgeError) -> None:
        m = self.cache.meta.setdefault(self.bridge_id, BridgeMeta(self.bridge_id))
        m.ip = self.reader.ip
        m.poll_failures += 1
        m.reachable = False
        m.last_error = str(e)
        self.cache.save_meta(self.bridge_id)
        if m.poll_failures == POLL_FAIL_ALERT_AFTER:
            self.alert("poll_failing", self.bridge_id, f"{m.poll_failures} consecutive failures")
        if m.poll_failures == 1:
            self.alert("bridge_unreachable", self.bridge_id, str(e))

    def _read_caps(self) -> None:
        try:
            self.cache.meta[self.bridge_id].capabilities = self.reader.capabilities()
        except BridgeError as e:
            self.cache.meta[self.bridge_id].last_error = str(e)

    def request_resync(self, bridge_id: str = "", reason: str = "") -> None:
        self._resync.set()

    def poll_once(self, *, full: bool = False) -> bool:
        """One poll. `full`: read every class now, whatever the resync flag says (a caller that needs the full read
        to have happened before it returns cannot rely on the shared flag, which the poll thread may take first)."""
        m = self.cache.meta.setdefault(self.bridge_id, BridgeMeta(self.bridge_id))
        m.last_poll_at = self.clock()
        try:
            if full or self._resync.is_set():
                self._resync.clear()
                dump = self.reader.full()
                classes: tuple[str, ...] = V1_CLASSES
            else:
                cfg = self.reader.refresh_whitelist()  # whitelist on every poll
                dump = {"config": cfg, **{c: self.reader.get_class(c) for c in POLL_CLASSES}}
                classes = POLL_CLASSES
            ver = (dump.get("config") or {}).get("apiversion")
            if not pin_ok(ver, self.pin, self.exact):
                self.alert("apiversion_drift", self.bridge_id, f"apiversion now {ver!r}, pinned {self.pin}x")
            self.cache.rebuild(self.bridge_id, dump, classes=classes)
            self._read_caps()
        except BridgeError as e:
            self._failed(e)
            return False
        m.poll_failures = 0
        m.reachable = True
        m.last_error = ""
        m.last_poll_ok_at = self.clock()
        self.cache.save_meta(self.bridge_id)
        return True

    def start(self) -> None:
        self._thread = threading.Thread(target=self.run, name=f"poll-{self.bridge_id}", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def scene_pass(self) -> int:
        """Read scene light-states the cache lacks (`hue_bridge_ui.bridge.scenestates`). Background thread only:
        a page load or the refresh after a write never waits on these GETs."""
        return scenestates.fill(self.reader, self.cache, self.bridge_id, self.scene_reads, self.scene_misses,
                                self.clock)

    def run(self) -> None:
        if not self.pending:
            self.scene_pass()
        while not self._stop.is_set():
            # a resync request wakes the loop early
            self._resync.wait(self.interval)
            if self._stop.is_set():
                break
            if self.pending:
                self._resync.clear()
                try:
                    if self.retry_startup():
                        self.scene_pass()
                except ApiVersionError as e:  # as at start: this bridge serves nothing
                    if self.on_refused is not None:
                        self.on_refused(self.bridge_id, e)
                    else:
                        m = self.cache.meta.setdefault(self.bridge_id, BridgeMeta(self.bridge_id))
                        m.reachable, m.last_error = False, "refused(apiversion)"
                        self.cache.save_meta(self.bridge_id)
                        self.alert("refused_apiversion", self.bridge_id, str(e))
                    break
                continue
            if self.poll_once():
                self.scene_pass()
