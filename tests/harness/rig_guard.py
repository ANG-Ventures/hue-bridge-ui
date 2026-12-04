"""Crash-safe exit for the live goldens rig.

The rig writes light 8 (a real closet light) and installs rules/sensors on the dev bridge. Its
`finally` puts everything back, but a `finally` does not run on SIGTERM (default action: die) and
cannot run on SIGKILL. Measured 2026-10-31: earlier runs left light 8 ON (bri 177), and an interrupted
run left golden 10's install (rules 128/130/131, sensors/111) because the in-flight install plan was
still open in a journal that lived in pytest's tmp dir, so nothing ever saw it again.

What this module adds, all of it in a PERSISTENT per-bridge state dir (`state_dir()`):

  * `RigLock`       one rig run per bridge at a time (flock; released by the kernel on any death)
  * `LightGuard`    the light's pre-state, fsynced to `light-<id>.json` BEFORE the first write.
                    `restore()` puts it back and deletes the file only after a verified readback,
                    so it is idempotent and consumed exactly once. An unreadable file restores the
                    documented resting state (`RESTING`), never "leave as is".
  * `SignalTrap`    SIGTERM/SIGINT -> ONE KeyboardInterrupt (pytest then runs the session teardown);
                    any signal that lands while a recovery runs is deferred until it is done.

The writer's journal + receipt store live in the same dir, so an install a killed run left open is
reconciled (`BridgeWriter` reopen) and swept by the NEXT launch's preflight. The canary planter's
ledger (`canary.jsonl`) does the same for stand-ins. This file sends no request itself: every light
write goes through the `restore` callable the rig hands it (BridgeWriter).
"""

from __future__ import annotations

import fcntl
import json
import os
import signal
import sys
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from types import FrameType
from typing import Any

from tests.harness import rig_target

__all__ = ["RESTING", "TARGETS", "LightGuard", "RigLock", "RigTarget", "SignalTrap", "check_target", "state_dir"]

# The light's documented resting state (2026-10-31 11:58: off, ct 350, bri 254). The
# fallback when the persisted pre-state is missing or unreadable: never leave the light on.
RESTING: dict[str, Any] = {"on": False, "bri": 254, "ct": 350, "colormode": "ct"}


class RigTarget:
    """One rig target's executor profile: the flags its executor appends and the bridge ids
    it may ever touch. Each target's executor appends only its own flags."""

    def __init__(self, name: str, flags: tuple[str, ...], allow: frozenset[str], require_prefix: str = "",
                 live: bool = True) -> None:
        self.name, self.flags, self.allow, self.require_prefix, self.live = name, flags, allow, require_prefix, live


MIDDLE = rig_target.load().bridge  # private rig configuration (fixture id when unconfigured)
# the engine bridge id the bench mints (`hue-bridge-ui-engine init`): `02` + 14 hex, never a Hue bridge id. Pinned
# here when the bench exists; until then `bench-z2m` has no live target.
BENCH_ENGINE = os.environ.get("HUE_BRIDGE_UI_BENCH_ENGINE_ID", "02A1B2C3D4E5F601").upper()
TARGETS: dict[str, RigTarget] = {
    "middle": RigTarget("middle", (f"--bridge={MIDDLE}", "--mode=acceptance"), frozenset({MIDDLE})),
    "bench-z2m": RigTarget("bench-z2m", ("--target=bench-z2m",), frozenset({BENCH_ENGINE}), require_prefix="02",
                           live=False),
}


def check_target(target: str, args: list[str]) -> RigTarget:
    """Refuse a run whose argv names a bridge outside its target's allowlist (the negatives)."""
    t = TARGETS.get(target)
    if t is None:
        raise RuntimeError(f"unknown rig target {target!r}; known: {sorted(TARGETS)}")
    for a in args:
        if a.startswith("--bridge="):
            bid = a.split("=", 1)[1].upper()
            if bid not in t.allow or (t.require_prefix and not bid.startswith(t.require_prefix)):
                raise RuntimeError(f"rig target {target} refuses --bridge={bid} (allowed: {sorted(t.allow)})")
        if a.startswith("--target=") and a.split("=", 1)[1] != target:
            raise RuntimeError(f"rig target {target} refuses {a}")
    return t


def state_dir(bridge_id: str) -> Path:
    """`$HUE_BRIDGE_UI_RIG_STATE_DIR` or `~/.local/state/hue-bridge-ui-rig/<BRIDGE>`: survives the run (pytest's
    tmp dir does not), so the next launch finds what a killed one left."""
    base = os.environ.get("HUE_BRIDGE_UI_RIG_STATE_DIR")
    d = Path(base) if base else Path.home() / ".local" / "state" / "hue-bridge-ui-rig" / bridge_id.upper()
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    return d


def _fsync_dir(d: Path) -> None:
    dfd = os.open(d, os.O_RDONLY)
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)


def _log(msg: str) -> None:
    print(f"[rig-guard {time.strftime('%H:%M:%S')}] {msg}", file=sys.stderr, flush=True)


class RigLock:
    def __init__(self, d: Path) -> None:
        self.path = d / "rig.lock"
        self._fd: int | None = None

    def __enter__(self) -> RigLock:
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            raise RuntimeError(f"another rig run holds {self.path}: refusing to run") from None
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode())
        self._fd = fd
        return self

    @property
    def held(self) -> bool:
        return self._fd is not None

    def release(self) -> None:
        """Idempotent. The rig calls it only after a fully ok recovery: a failed one
        keeps the lock until a retry succeeds or the process ends (the kernel drops it then)."""
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None

    def __exit__(self, *exc: object) -> None:
        self.release()


class LightGuard:
    def __init__(self, d: Path, light: str) -> None:
        self.light = light
        self.path = d / f"light-{light}.json"

    def armed(self) -> bool:
        return self.path.exists()

    def arm(self, pre: Mapping[str, Any]) -> None:
        """Persist the pre-state (write tmp, fsync, rename, fsync dir). Call BEFORE the first write."""
        if self.armed():
            raise RuntimeError(f"{self.path} already armed: preflight must consume it first")
        tmp = self.path.with_suffix(".tmp")
        with tmp.open("w", encoding="utf-8") as f:
            json.dump({"state": dict(pre), "pid": os.getpid(), "ts": time.time()}, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.path)
        _fsync_dir(self.path.parent)

    def load(self) -> tuple[dict[str, Any], str]:
        """(state to restore, where it came from). Unreadable -> `RESTING`."""
        try:
            rec = json.loads(self.path.read_text(encoding="utf-8"))
            st = rec["state"]
            if not isinstance(st, dict) or "on" not in st:
                raise ValueError("no light state")
            return dict(st), f"pre-state of pid {rec.get('pid')}"
        except (OSError, ValueError, KeyError, TypeError) as e:
            return dict(RESTING), f"RESTING (pre-state unreadable: {type(e).__name__})"

    def restore(self, put_back: Callable[[Mapping[str, Any]], bool]) -> str | None:
        """Restore from the file and consume it; None if nothing was armed (idempotent). `put_back`
        writes the light and RAISES unless the readback matches; the file is deleted only after."""
        if not self.armed():
            return None
        st, src = self.load()
        wrote = put_back(st)
        self.path.unlink()
        _fsync_dir(self.path.parent)  # durable consumption, symmetric with arm()
        msg = f"light {self.light} restored from {src} ({'write' if wrote else 'already there'})"
        _log(msg)
        return msg


class SignalTrap:
    """SIGTERM and SIGINT both become ONE KeyboardInterrupt in the main thread. While a recovery
    runs (`recovering()`) EVERY signal is deferred, the first one included: it
    is recorded in `fired` and, with `propagate=True`, raised as the KeyboardInterrupt only after the
    recovery finished. After a first signal, later ones are logged and ignored."""

    def __init__(self) -> None:
        self.fired: str | None = None
        self._old: dict[int, Any] = {}
        self._depth = 0
        self._deferred: str | None = None

    def _handle(self, signum: int, frame: FrameType | None) -> None:
        name = signal.Signals(signum).name
        if self._depth:
            if self.fired is None:
                self.fired = self._deferred = name
            _log(f"{name} deferred: a recovery is running; it finishes first")
            return
        if self.fired is not None:
            _log(f"{name} ignored: cleanup after {self.fired} in progress")
            return
        self.fired = name
        _log(f"{name}: stopping the run; teardown restores the bridge")
        raise KeyboardInterrupt(name)

    @contextmanager
    def recovering(self, *, propagate: bool) -> Iterator[None]:
        self._depth += 1
        try:
            yield
        finally:
            self._depth -= 1
        if propagate and self._depth == 0 and self._deferred is not None:
            name, self._deferred = self._deferred, None
            _log(f"{name}: recovery done; stopping the run")
            raise KeyboardInterrupt(name)

    def install(self) -> SignalTrap:
        for s in (signal.SIGTERM, signal.SIGINT):
            self._old[s] = signal.signal(s, self._handle)
        return self

    def uninstall(self) -> None:
        for s, h in self._old.items():
            signal.signal(s, h)
        self._old.clear()
