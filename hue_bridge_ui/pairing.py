"""Pairing a bridge from the page: the add-on's first run and "Pair another bridge" (add-on mode only).

An add-on user has no terminal, so `setup <address>` gets a page (`hue_bridge_ui.web.app`, GET /pair). The page posts
the typed address; `PairingJob.start` checks it and runs ONE background job, which is `hue_bridge_ui.setup.run` itself
with that one address (setup's own keyless config read, link-button pairing, key check and 0600 atomic writes into
settings.json and keys/; nothing is copied here). The page polls `status()` for the countdown and the result.

The address is the user's: it is resolved ONCE here and must be a local-network IPv4 address (a bridge is on the LAN):
public, loopback, unspecified, multicast, reserved and shared (CGNAT) addresses are refused, and so is Home Assistant's
own add-on network. setup then gets the resolved IP, so nothing resolves the name a second time. The certificate
check stays setup's (pinned Hue roots, TLS name = the bridge id).

After a successful pairing the server restarts itself into the live house (`restart`, see `runtime.main`: re-exec).
"""

from __future__ import annotations

import ipaddress
import re
import socket
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from hue_bridge_ui import setup

__all__ = ["AddressError", "PairingJob", "lan_address", "resolve_lan"]

# Home Assistant's internal add-on network (the Supervisor, Core, every add-on): never a bridge
_HASSIO_NET = ipaddress.ip_network("172.30.32.0/23")
_FOUND = re.compile(r"^found (.*) \(([0-9A-F]{16})\) at ")
_MOVED = re.compile(r"^moved [0-9A-F]{16} from \S+ to (\S+); ")
_CLI_HINT = re.compile(r";\s*run setup again.*$")
Address = ipaddress.IPv4Address | ipaddress.IPv6Address


class AddressError(ValueError):
    def __init__(self, detail: str, *, reason: str = "not_local") -> None:
        super().__init__(detail)
        self.reason = reason


def lan_address(ip: Address) -> bool:
    """True for an address a Hue bridge can have: private (RFC 1918, unique local) or link-local."""
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if ip.is_loopback or ip.is_unspecified or ip.is_multicast or ip.is_reserved or ip in _HASSIO_NET:
        return False
    return ip.is_private or ip.is_link_local


def resolve_lan(typed: str, *, allow: Callable[[Address], bool] = lan_address,
                getaddrinfo: Callable[..., Any] = socket.getaddrinfo) -> str:
    """The typed `HOST[:PORT]` resolved once, as the `IP[:PORT]` setup is given; `AddressError` when it is not one
    local address."""
    text = typed.strip()
    if not text or len(text) > 253 or any(c.isspace() or c in "/?#@\\" for c in text):
        raise AddressError("Type the bridge's address, like 192.168.0.20.")
    try:
        host, port = setup.parse_target(text)
    except setup.SetupError as e:
        raise AddressError(f"{e}.") from None
    try:
        ips = [ipaddress.ip_address(i[4][0]) for i in getaddrinfo(host, port, type=socket.SOCK_STREAM)]
        ip = ips[0]
    except (OSError, UnicodeError, ValueError, IndexError):
        raise AddressError(f"{host}: no such address on this network.") from None
    # IPv4 only: the live house reads a bridge as `IP[:PORT]` (runtime.start_live), which an IPv6 address breaks
    v4 = [a.ipv4_mapped or a if isinstance(a, ipaddress.IPv6Address) else a for a in ips]
    ip = next((a for a in v4 if a.version == 4), ip)
    if not allow(ip):
        raise AddressError(f"{host} is {ip}, which is not on your local network. A Hue bridge has a local address, "
                           "like 192.168.0.20 (Hue app: Settings, My Hue system, i).")
    if ip.version == 6:
        raise AddressError(f"{host} is {ip}, an IPv6 address. Type the bridge's IPv4 address, like 192.168.0.20 "
                           "(Hue app: Settings, My Hue system, i).", reason="ipv6")
    return str(ip) if port == 443 else f"{ip}:{port}"


class PairingJob:
    """At most one pairing at a time. `start` returns (HTTP status, body) at once; the wait for the link button runs
    in a thread and `status()` reports it: idle, checking, waiting (with seconds left), failed, restarting."""

    def __init__(self, data: Path, *, ca: Path, restart: Callable[[], None], boot: float, wait_s: float = 30.0,
                 restart_after_s: float = 1.5, allow: Callable[[Address], bool] = lan_address,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.data, self.ca, self.restart, self.boot = data, ca, restart, boot
        self.wait_s, self.restart_after_s, self.allow, self.clock = wait_s, restart_after_s, allow, clock
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._s: dict[str, Any] = {"state": "idle"}
        self._deadline = 0.0

    def busy(self) -> bool:
        with self._lock:
            return self._s["state"] in ("checking", "waiting", "restarting")

    def status(self) -> dict[str, Any]:
        with self._lock:
            out = dict(self._s)
            if out["state"] == "waiting":
                out["left_s"] = max(0, round(self._deadline - self.clock()))
        out["started_at"] = self.boot
        return out

    def start(self, typed: str) -> tuple[int, dict[str, Any]]:
        if self.busy():
            return 409, {"error": "refused", "code": "BUSY", "reason": "pairing_running",
                         "detail": "A pairing is already running. Wait for its result."}
        try:
            target = resolve_lan(typed, allow=self.allow)
        except AddressError as e:
            return 400, {"error": "refused", "code": "ADDRESS", "reason": e.reason, "detail": str(e)}
        with self._lock:
            if self._s["state"] in ("checking", "waiting", "restarting"):  # lost a race with another start
                return 409, {"error": "refused", "code": "BUSY", "reason": "pairing_running",
                             "detail": "A pairing is already running. Wait for its result."}
            self._s = {"state": "checking", "address": typed.strip()}
            self._thread = threading.Thread(target=self._run, args=(target,), name="pairing", daemon=True)
            self._thread.start()
        return 202, self.status()

    def _say(self, line: str) -> None:
        with self._lock:
            if m := _FOUND.match(line):
                self._s.update(bridge_id=m[2])
                if m[1] != "?":  # setup says "?" when the bridge's config carries no name
                    self._s["bridge"] = m[1]
            elif line.startswith("press the round link button"):
                self._s["state"] = "waiting"
                self._deadline = self.clock() + self.wait_s
            elif line.startswith("refused: "):
                msg = _CLI_HINT.sub("", line[len("refused: "):]).rstrip(".; ") + "."
                bid, name = self._s.get("bridge_id"), self._s.get("bridge")
                if bid and name and msg.startswith(f"{bid}:"):  # the page names the bridge as its countdown did
                    msg = name + msg[len(bid):]
                self._s["message"] = msg
            elif m := _MOVED.match(line):  # an already-paired bridge at a new address: its key is kept
                self._s["moved"] = m[1]
            elif line.startswith("exists ") and "still accepts it" in line:
                self._s["message"] = "This bridge was already paired."

    def _run(self, target: str) -> None:
        try:
            rc = setup.run(self.data, [target], ca=self.ca, wait_s=self.wait_s, say=self._say, ask=None,
                           discover=list)
        except Exception as e:  # noqa: BLE001 - a crash is a failed pairing on the page, never a dead thread
            rc = 1
            self._say(f"refused: pairing stopped ({type(e).__name__})")
        with self._lock:
            if rc == 0:
                self._s["state"] = "restarting"
            else:
                self._s["state"] = "failed"
                self._s.setdefault("message", "Pairing did not finish.")
        if rc == 0:
            t = threading.Timer(self.restart_after_s, self.restart)  # the page's next poll sees "restarting" first
            t.daemon = True
            t.start()
