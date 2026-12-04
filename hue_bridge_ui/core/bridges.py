"""`HUE_BRIDGE_UI_BRIDGES` grammar, one parser: `BRIDGEID@HOST[:PORT][#engine]`, comma-separated.

`hue_bridge_ui.config` re-exports it for Hue Bridge UI; the engine imports it from here for its broker check
(`refuse_hue_host`), which refuses a broker host that resolves to a `kind=hue` entry's address and
ignores `#engine` entries. The check runs on every MQTT (re)connect, after DNS resolution.
"""

from __future__ import annotations

import re
import socket
from collections.abc import Callable, Iterable
from dataclasses import dataclass

__all__ = ["ENGINE_API_VERSION", "BridgeSpec", "BridgesError", "bridge_ids", "parse_bridges", "pin_for",
           "refuse_hue_host"]

KINDS = ("hue", "engine")
_BRIDGE_ID = re.compile(r"^[0-9A-F]{16}$")


def bridge_ids(raw: str | None, name: str) -> frozenset[str]:
    """THE bridge-id list parser (every `HUE_BRIDGE_UI_*_BRIDGES` fence): comma-separated, each item stripped and
    upper-cased, empty items skipped, anything but an exact 16-hex id raises `ValueError` naming `name`.
    The writer allowlist and the foreign-delete fences both call this one function."""
    out = set()
    for item in (raw or "").split(","):
        item = item.strip().upper()
        if not item:
            continue
        if not _BRIDGE_ID.match(item):
            raise ValueError(f"{name}: {item!r} is not a 16-hex bridge id")
        out.add(item)
    return frozenset(out)
# what the engine reports as `config.apiversion`; it can never match the Hue prefix pin `1.78.`
ENGINE_API_VERSION = "hue-bridge-ui-engine-1"


def pin_for(kind: str, hue_pin: str) -> tuple[str, bool]:
    """(pin, exact) for a bridge entry's kind: `kind=hue` keeps the prefix pin; `kind=engine` pins exactly."""
    return (ENGINE_API_VERSION, True) if kind == "engine" else (hue_pin, False)


class BridgesError(ValueError):
    pass


@dataclass(frozen=True)
class BridgeSpec:
    bridge_id: str
    ip: str  # HOST[:PORT] as written (the runtime splits the port; unchanged from v0.1)
    kind: str = "hue"

    @property
    def host(self) -> str:
        return self.ip.rsplit(":", 1)[0] if self.ip.count(":") == 1 else self.ip

    @property
    def port(self) -> int:
        if self.ip.count(":") == 1:
            return int(self.ip.rsplit(":", 1)[1])
        return 443


def parse_bridges(v: str) -> tuple[BridgeSpec, ...]:
    out = []
    for item in (x.strip() for x in v.split(",") if x.strip()):
        item, hsh, kind = item.partition("#")
        bid, sep, ip = item.partition("@")
        if not sep or not bid or not ip or (hsh and kind not in KINDS[1:]):
            raise BridgesError(f"HUE_BRIDGE_UI_BRIDGES entry {item + hsh + kind!r} is not BRIDGEID@HOST[:PORT][#engine]")
        if ip.count(":") == 1 and not ip.rsplit(":", 1)[1].isdigit():
            raise BridgesError(f"HUE_BRIDGE_UI_BRIDGES entry {item!r}: port is not a number")
        out.append(BridgeSpec(bid.upper(), ip, kind or "hue"))
    return tuple(out)


def _resolve(host: str) -> set[str]:
    try:
        return {str(a[4][0]) for a in socket.getaddrinfo(host, None)}
    except OSError:
        return set()


def refuse_hue_host(broker_host: str, bridges: Iterable[BridgeSpec],
                    resolve: Callable[[str], set[str]] = _resolve) -> None:
    """Raise if `broker_host` resolves to any `kind=hue` bridge's address. `#engine` entries are ignored."""
    hue = set()
    for b in bridges:
        if b.kind == "hue":
            hue |= {b.host} | resolve(b.host)
    got = {broker_host} | resolve(broker_host)
    hit = sorted(got & hue)
    if hit:
        raise BridgesError(f"broker host {broker_host!r} resolves to a Hue bridge address {hit}: refused")
