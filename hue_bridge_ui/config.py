"""Runtime configuration, from environment only (no file the app writes).

    HUE_BRIDGE_UI_BRIDGES        "BRIDGEID@HOST[:PORT][#engine],..."  (live mode; required unless --offline;
                          grammar: `hue_bridge_ui.core.bridges`). A `#engine` entry needs HUE_BRIDGE_UI_CA_<ID>
    HUE_BRIDGE_UI_CA_<ID>        the engine CA a `#engine` entry is pinned to (that entry only)
    HUE_BRIDGE_UI_KEYFILE_<ID>   path of the file holding that bridge's v1 key (read by the client only)
    HUE_BRIDGE_UI_CA             pinned CA bundle (default: the packaged Signify roots)
    HUE_BRIDGE_UI_TOKEN_SALT_FILE  HMAC salt for foreign-key tokens (optional; sha256 when absent)
    HUE_BRIDGE_UI_LISTEN         where the app listens: "127.0.0.1:8791" (loopback TCP; the
                          production transport) or "unix:/path.sock" (tests). A non-loopback
                          TCP host is refused unless HUE_BRIDGE_UI_CONTAINER=1 (inside the container's
                          own netns, where compose publishes the port on 127.0.0.1 only).
    HUE_BRIDGE_UI_SOCKET         unix socket path when HUE_BRIDGE_UI_LISTEN is unset (default /run/hue_bridge_ui/hue_bridge_ui.sock)
    HUE_BRIDGE_UI_CONTAINER      "1" only in the image (permits binding 0.0.0.0 in the container netns)
    HUE_BRIDGE_UI_DB             SQLite cache file (default /data/state.db)
    HUE_BRIDGE_UI_SECRET_FILE    shared secret Caddy sends in X-Hue-Bridge-UI-Secret (required)
    HUE_BRIDGE_UI_OWNER          the principal that owns the house: installs, imports, cleanup deletes (default "owner")
    HUE_BRIDGE_UI_PRINCIPALS     authorised principals (default: HUE_BRIDGE_UI_OWNER alone)
    HUE_BRIDGE_UI_ALLOWED_HOSTS  Host header allowlist (default "localhost,127.0.0.1")
    HUE_BRIDGE_UI_API_PIN        apiversion the `kind=hue` bridges must report: a prefix ("1.78." pins 1.78.x), or
                          ">=1.78.0" (the default: any 1.x at or above 1.78.0, the lowest the fixtures prove);
                          a `kind=engine` entry pins `hue-bridge-ui-engine-1` exactly
    HUE_BRIDGE_UI_POLL_S         v1 poll interval (default 30)
    HUE_BRIDGE_UI_SSE            "0" disables the eventstream consumer (liveness mutation check only)
    HUE_BRIDGE_UI_OFFLINE        fixture root; same as --offline DIR
    HUE_BRIDGE_UI_LIVENESS_LIGHT dedicated test light "BRIDGEID/lights/N" (harness only)
    HUE_BRIDGE_UI_WRITABLE_BRIDGES  bridge ids Hue Bridge UI may write. UNSET = every bridge in HUE_BRIDGE_UI_BRIDGES;
                          a list narrows it; `none` = read-only, no write routes (the off switch). An id not in
                          HUE_BRIDGE_UI_BRIDGES refuses startup (`hue_bridge_ui.writer.allowlist`)
    HUE_BRIDGE_UI_EFFECTS_BRIDGES  bridges that stream effects. UNSET = every writable bridge; a list narrows; `none` = off
    HUE_BRIDGE_UI_FOREIGN_DELETE_BRIDGES  bridges where the cleanup door may delete another app's resources (no default:
                          opt-in per bridge, `hue_bridge_ui.cleanup`)
    HUE_BRIDGE_UI_JOURNAL_DIR    per-bridge write journal + receipts db (default /data/journal)
    HUE_BRIDGE_UI_STREAM_ENDPOINT_<ID>  "HOST:PORT" the effects DTLS stream dials (a UDP relay; unset = the bridge
                          address, port 2100; malformed refuses startup; `hue_bridge_ui.stream.service.stream_endpoints`)
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from hue_bridge_ui.core.bridges import BridgesError, BridgeSpec
from hue_bridge_ui.core.bridges import parse_bridges as _parse_bridges

__all__ = ["BridgeSpec", "ConfigError", "Listen", "Settings", "DEFAULT_OWNER", "DEFAULT_PORT", "load", "owner",
           "parse_bridges", "parse_listen", "principals"]

# Hue Bridge UI's default port.
DEFAULT_PORT = 8791
_LOOPBACK = frozenset({"127.0.0.1", "::1", "localhost"})
DEFAULT_OWNER = "owner"


def owner(env: Mapping[str, str] | None = None) -> str:
    """`HUE_BRIDGE_UI_OWNER`, re-read on every call (default "owner"): the one principal owner-only actions accept."""
    e = os.environ if env is None else env
    return (e.get("HUE_BRIDGE_UI_OWNER") or "").strip() or DEFAULT_OWNER


def principals(env: Mapping[str, str] | None = None) -> frozenset[str]:
    """`HUE_BRIDGE_UI_PRINCIPALS`, re-read on every call; unset or empty = the owner alone."""
    e = os.environ if env is None else env
    return _csv(e.get("HUE_BRIDGE_UI_PRINCIPALS") or "") or frozenset({owner(e)})


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class Listen:
    """Exactly one listener: a unix socket path, or a TCP (host, port)."""

    unix: Path | None = None
    host: str = ""
    port: int = 0

    @property
    def is_tcp(self) -> bool:
        return self.unix is None

    def __str__(self) -> str:
        return f"unix:{self.unix}" if self.unix is not None else f"{self.host}:{self.port}"


def parse_listen(v: str, *, in_container: bool = False) -> Listen:
    v = v.strip()
    if v.startswith("unix:"):
        if not v[5:]:
            raise ConfigError("HUE_BRIDGE_UI_LISTEN unix: needs a path")
        return Listen(unix=Path(v[5:]))
    if v.startswith("/"):
        return Listen(unix=Path(v))
    host, sep, port = v.rpartition(":")
    host = host.strip("[]")
    if not sep or not host or not port.isdigit() or not 0 < int(port) < 65536:
        raise ConfigError(f"HUE_BRIDGE_UI_LISTEN {v!r} is not HOST:PORT or unix:/path")
    if host not in _LOOPBACK and not (in_container and host in ("0.0.0.0", "::")):
        raise ConfigError(f"HUE_BRIDGE_UI_LISTEN host {host!r} is not loopback (no LAN listener)")
    return Listen(host=host, port=int(port))


@dataclass(frozen=True)
class Settings:
    bridges: tuple[BridgeSpec, ...] = ()
    listen: Listen = Listen(unix=Path("/run/hue_bridge_ui/hue_bridge_ui.sock"))
    db_path: Path = Path("/data/state.db")
    secret_file: Path | None = None
    ca_path: Path | None = None
    salt_file: Path | None = None
    principals: frozenset[str] = frozenset({DEFAULT_OWNER})
    allowed_hosts: frozenset[str] = frozenset({"localhost", "127.0.0.1"})
    api_pin: str = ">=1.78.0"
    poll_s: float = 30.0
    sse: bool = True
    offline: Path | None = None
    journal_dir: Path = Path("/data/journal")
    env: Mapping[str, str] = field(default_factory=dict, repr=False)
    # True when `load()` read the process environment: `live_env()` then re-reads `os.environ` each call
    from_process: bool = field(default=False, repr=False)

    def live_env(self) -> Mapping[str, str]:
        """The environment as it is NOW (the foreign-delete kill switch): `os.environ`
        when loaded from the process, else the explicit mapping `load()` was given."""
        return os.environ if self.from_process else self.env

    def secret(self) -> bytes:
        if self.secret_file is None:
            raise ConfigError("HUE_BRIDGE_UI_SECRET_FILE not set (the app refuses to serve without it)")
        val = self.secret_file.read_bytes().strip()
        if len(val) < 16:
            raise ConfigError("shared secret shorter than 16 bytes")
        return val

    def salt(self) -> bytes:
        return self.salt_file.read_bytes().strip() if self.salt_file else b""


def _csv(v: str) -> frozenset[str]:
    return frozenset(x.strip() for x in v.split(",") if x.strip())


def parse_bridges(v: str) -> tuple[BridgeSpec, ...]:
    """Re-export of `hue_bridge_ui.core.bridges.parse_bridges` (one parser), raising `ConfigError`."""
    try:
        return _parse_bridges(v)
    except BridgesError as e:
        raise ConfigError(str(e)) from None


def load(env: Mapping[str, str] | None = None, *, offline: Path | None = None) -> Settings:
    e = dict(os.environ if env is None else env)

    def p(name: str) -> Path | None:
        return Path(e[name]) if e.get(name) else None

    off = offline or p("HUE_BRIDGE_UI_OFFLINE")
    bridges = parse_bridges(e.get("HUE_BRIDGE_UI_BRIDGES", ""))
    if off is None and not bridges:
        raise ConfigError("HUE_BRIDGE_UI_BRIDGES not set and not --offline")
    return Settings(
        bridges=bridges,
        listen=(parse_listen(e["HUE_BRIDGE_UI_LISTEN"], in_container=e.get("HUE_BRIDGE_UI_CONTAINER") == "1")
                if e.get("HUE_BRIDGE_UI_LISTEN") else
                Listen(unix=p("HUE_BRIDGE_UI_SOCKET")) if e.get("HUE_BRIDGE_UI_SOCKET") else Settings.listen),
        db_path=p("HUE_BRIDGE_UI_DB") or Settings.db_path,
        secret_file=p("HUE_BRIDGE_UI_SECRET_FILE"),
        ca_path=p("HUE_BRIDGE_UI_CA"),
        salt_file=p("HUE_BRIDGE_UI_TOKEN_SALT_FILE"),
        principals=principals(e),
        allowed_hosts=_csv(e["HUE_BRIDGE_UI_ALLOWED_HOSTS"]) if e.get("HUE_BRIDGE_UI_ALLOWED_HOSTS") else Settings.allowed_hosts,
        api_pin=e.get("HUE_BRIDGE_UI_API_PIN", Settings.api_pin),
        poll_s=float(e.get("HUE_BRIDGE_UI_POLL_S", Settings.poll_s)),
        sse=e.get("HUE_BRIDGE_UI_SSE", "1") != "0",
        offline=off,
        journal_dir=p("HUE_BRIDGE_UI_JOURNAL_DIR") or Settings.journal_dir,
        env=e,
        from_process=env is None,
    )
