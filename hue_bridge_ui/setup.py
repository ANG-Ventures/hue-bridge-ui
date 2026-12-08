"""First run: pair Hue Bridge UI with a bridge using only its link button, and write what `serve` needs.

    python -m hue_bridge_ui setup [IP[:PORT] ...] [--data DIR] [--wait S] [--ca PEM]
    python -m hue_bridge_ui setup --offline DIR              (no bridge: serve the fixture house under DIR, the Demo house)
    docker compose run --rm hue_bridge_ui setup [IP]          (the image's /data volume)

1. Find bridges: the addresses given, else the ones hue_bridge_ui.env already names, else an mDNS query for
   `_hue._tcp.local` (no cloud lookup), else ask.
   Each one is confirmed by the keyless `GET /api/0/config` (bridgeid, name, apiversion).
2. Unless DIR/keys/<ID>.key holds a key the bridge still accepts, ask for the round link button and poll
   `POST /api {"devicetype": "hue_bridge_ui#web", "generateclientkey": true}` for up to --wait seconds. This and
   every later request is pinned to the Hue roots with the bridge id as the TLS name, as the app does.
3. Write, 0600 and atomically, only what is missing or changed: DIR/keys/<ID>.key and <ID>.clientkey, a random
   shared secret DIR/frontdoor.secret, a front-door password DIR/frontdoor.password (printed once, when made),
   and DIR/hue_bridge_ui.env (HUE_BRIDGE_UI_BRIDGES, HUE_BRIDGE_UI_KEYFILE_<ID>, HUE_BRIDGE_UI_CLIENTKEYFILE_<ID>, HUE_BRIDGE_UI_SECRET_FILE).
   With HUE_BRIDGE_UI_HOME set (the add-on; it must name DIR) the same settings go to DIR/settings.json instead, the
   file `serve` reads there, and hue_bridge_ui.env is neither read nor written. One settings file per install.
   The add-on writes no frontdoor.secret and no frontdoor.password (Home Assistant is its door; nothing reads them).
   A key, client key or secret is never printed. A second run with nothing new writes nothing ("exists").

EXEMPT MUTATOR (`hue_bridge_ui.exemptions`): the only bridge write is the pairing `POST /api`.
Exit 0 done, 1 refused (no bridge, button not pressed, wrong certificate), 2 usage.
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import secrets
import shlex
import socket
import ssl
import sys
import tempfile
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from hue_bridge_ui.appname import devicetype
from hue_bridge_ui.bridge.client import DEFAULT_CA, bridge_ssl_context
from hue_bridge_ui.config import SETTINGS_FILE, ConfigError, read_settings_file

__all__ = ["DEVICETYPE", "Bridge", "SetupError", "main", "mdns_find", "public_config", "read_env", "run",
           "write_secret"]

DEVICETYPE = devicetype("web")
MDNS = ("224.0.0.251", 5353)
_HUE_SERVICE = b"\x04_hue\x04_tcp\x05local\x00"
LINK_BUTTON_NOT_PRESSED = 101


class SetupError(RuntimeError):
    pass


def write_secret(path: Path, text: str) -> None:
    """Atomic 0600 write. The temp file is created fresh and exclusively in the destination's own
    directory (`mkstemp`: O_CREAT|O_EXCL, mode 0600, unpredictable name), so a pre-planted
    `.tmp` (wrong mode, or a symlink) is never reused or followed."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        data = text.encode()
        while data:
            data = data[os.write(fd, data):]
        os.fchmod(fd, 0o600)
        os.fsync(fd)
        os.close(fd)
        fd = -1
        os.replace(tmp, path)
        # the rename is durable only once the directory entry is
        dfd = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    except BaseException:
        if fd >= 0:
            os.close(fd)
        if os.path.lexists(tmp):
            os.unlink(tmp)
        raise


# ---------------------------------------------------------------- discovery
def _mdns_query() -> bytes:
    """One PTR question for `_hue._tcp.local`, unicast-response bit set so answers come straight back."""
    return b"\x00\x00\x00\x00\x00\x01\x00\x00\x00\x00\x00\x00" + _HUE_SERVICE + b"\x00\x0c\x80\x01"


def mdns_find(timeout: float = 3.0, addr: tuple[str, int] = MDNS) -> list[str]:
    """Addresses that answered the `_hue._tcp.local` query (a bridge answers from its own address). Best effort:
    a container on a bridge network usually hears nothing, and the caller then asks for the address."""
    found: list[str] = []
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 255)
        s.settimeout(0.25)
        s.sendto(_mdns_query(), addr)
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            try:
                data, (host, _port) = s.recvfrom(9000)
            except TimeoutError:
                continue
            if _HUE_SERVICE in data.lower() and host not in found:
                found.append(host)
    except OSError:
        pass  # no multicast route: fall through to the typed address
    finally:
        s.close()
    return found


def parse_target(v: str) -> tuple[str, int]:
    """`HOST[:PORT]` as (host, port), 443 by default. SetupError for a port that is digits but not an ASCII number
    from 1 to 65535: "²" passes str.isdigit() and int() then raises, and getaddrinfo wraps 99999 to another port."""
    host, sep, port = v.strip().rpartition(":")
    if sep and port.isdigit() and host and not host.endswith(":"):
        if not (port.isascii() and 1 <= int(port) <= 65535):
            raise SetupError(f"{v.strip()}: the port must be a number from 1 to 65535")
        return host.strip("[]"), int(port)
    return v.strip().strip("[]"), 443


def _https(host: str, port: int, ctx: ssl.SSLContext, sni: str | None, method: str, path: str,
           body: Any = None, timeout: float = 10.0) -> Any:
    raw = socket.create_connection((host, port), timeout=timeout)
    c = http.client.HTTPSConnection(host, port, context=ctx, timeout=timeout)
    try:
        c.sock = ctx.wrap_socket(raw, server_hostname=sni)
        c.request(method, path, body=None if body is None else json.dumps(body),
                  headers={"Content-Type": "application/json"})
        return json.loads(c.getresponse().read() or b"null")
    finally:
        c.close()


def public_config(host: str, port: int = 443, timeout: float = 10.0) -> dict[str, Any]:
    """The keyless `GET /api/0/config`. Not certificate-checked: the bridge id it names is what the pinned
    connection then checks the certificate against, and nothing secret travels on this one."""
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    cfg = _https(host, port, ctx, None, "GET", "/api/0/config", timeout=timeout)
    if not isinstance(cfg, dict) or not str(cfg.get("bridgeid", "")).strip():
        raise SetupError(f"{host}: not a Hue bridge (no bridgeid in /api/0/config)")
    return cfg


@dataclass(frozen=True)
class Bridge:
    """A bridge reached over TLS pinned to the Hue roots, SNI and certificate name = the bridge id."""

    host: str
    port: int
    bridge_id: str
    ca: Path = DEFAULT_CA

    def _req(self, method: str, path: str, body: Any = None) -> Any:
        try:
            return _https(self.host, self.port, bridge_ssl_context(self.ca), self.bridge_id.lower(), method, path,
                          body)
        except ssl.SSLError as e:
            raise SetupError(f"{self.host}: its certificate is not a Hue bridge certificate for {self.bridge_id} "
                             f"({e.reason or e})") from None

    @property
    def address(self) -> str:
        return self.host if self.port == 443 else f"{self.host}:{self.port}"

    def key_valid(self, key: str) -> bool:
        cfg = self._req("GET", f"/api/{key}/config")
        return isinstance(cfg, dict) and "whitelist" in cfg

    def pair(self, *, wait_s: float = 30.0, interval: float = 1.0, sleep: Callable[[float], None] = time.sleep,
             clock: Callable[[], float] = time.monotonic) -> tuple[str, str | None]:
        """(key, clientkey) once the link button is pressed; SetupError after `wait_s` or on any other error."""
        end = clock() + wait_s
        while True:
            out = self._req("POST", "/api", {"devicetype": DEVICETYPE, "generateclientkey": True})
            first = out[0] if isinstance(out, list) and out and isinstance(out[0], dict) else {}
            ok = first.get("success")
            if isinstance(ok, dict) and isinstance(ok.get("username"), str) and ok["username"]:
                ck = ok.get("clientkey")
                return ok["username"], ck if isinstance(ck, str) and ck else None
            e = first.get("error")
            err: dict[str, Any] = e if isinstance(e, dict) else {}
            if err.get("type") != LINK_BUTTON_NOT_PRESSED:
                raise SetupError(f"{self.bridge_id}: pairing refused: error {err.get('type')} "
                                 f"{err.get('description', '')}".rstrip())
            if clock() >= end:
                raise SetupError(f"{self.bridge_id}: the link button was not pressed within {wait_s:.0f} s; "
                                 "run setup again")
            sleep(interval)


# ---------------------------------------------------------------- env file
def read_env(path: Path) -> dict[str, str]:
    """KEY=VALUE lines (values shell-quoted, as `write_env` writes them); blank lines and # comments skipped."""
    out: dict[str, str] = {}
    if not path.exists():
        return out
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        parts = shlex.split(v)
        out[k.strip()] = parts[0] if parts else ""
    return out


def _env_text(env: dict[str, str]) -> str:
    head = "# written by `hue_bridge_ui setup`; sourced by compose.example.yaml's entrypoint. No secrets in here.\n"
    return head + "".join(f"{k}={shlex.quote(v)}\n" for k, v in env.items())


def _bridges(v: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for item in v.split(","):
        bid, sep, addr = item.strip().partition("@")
        if sep:
            out[bid.upper()] = addr
    return out


def _write_env(data: Path, env: dict[str, str], bridges: dict[str, str], say: Callable[[str], None],
               wrote: list[str], addon: bool = False) -> None:
    """DIR/hue_bridge_ui.env (Compose), or DIR/settings.json when `addon`, from `env` plus `bridges`, rewritten only
    when its text changes. Never both."""
    if bridges:
        env["HUE_BRIDGE_UI_BRIDGES"] = ",".join(f"{b}@{a}" for b, a in bridges.items())
    order = [k for k in ("HUE_BRIDGE_UI_BRIDGES", "HUE_BRIDGE_UI_OFFLINE", "HUE_BRIDGE_UI_DB", "HUE_BRIDGE_UI_SECRET_FILE") if k in env]
    ordered = {k: env[k] for k in order} | {k: v for k, v in sorted(env.items()) if k not in order}
    text = json.dumps(ordered, indent=2) + "\n" if addon else _env_text(ordered)
    envfile = data / (SETTINGS_FILE if addon else "hue_bridge_ui.env")
    if envfile.exists() and envfile.read_text(encoding="utf-8") == text:
        say(f"exists {envfile}")
    else:
        write_secret(envfile, text)
        wrote.append(str(envfile))
        say(f"wrote {envfile}")


def _front_door(data: Path, env: dict[str, str], say: Callable[[str], None], wrote: list[str]) -> None:
    """The Caddy front door's shared secret and sign-in password (Compose only), each made once."""
    secret = data / "frontdoor.secret"
    if secret.exists() and len(secret.read_bytes().strip()) >= 16:
        say(f"exists {secret}")
    else:
        write_secret(secret, secrets.token_hex(32) + "\n")
        wrote.append(str(secret))
        say(f"wrote {secret} (the shared secret the front door sends)")
    password = data / "frontdoor.password"
    if password.exists() and password.read_text(encoding="utf-8").strip():
        say(f"exists {password}")
    else:
        pw = secrets.token_urlsafe(12)
        write_secret(password, pw + "\n")
        wrote.append(str(password))
        say(f"front-door sign-in: user owner, password {pw} (shown once; saved in {password})")
    env["HUE_BRIDGE_UI_SECRET_FILE"] = str(secret)


# ---------------------------------------------------------------- run
def run(data: Path, targets: Sequence[str], *, ca: Path = DEFAULT_CA, wait_s: float = 30.0,
        say: Callable[[str], None] = print, ask: Callable[[str], str] | None = None,
        discover: Callable[[], list[str]] = mdns_find, sleep: Callable[[float], None] = time.sleep,
        offline: Path | None = None) -> int:
    """Pair `targets` (or the bridges already set up) and write the install's one settings file.

    HUE_BRIDGE_UI_HOME unset (Compose): read and write DIR/hue_bridge_ui.env only. Set (the add-on): read and write
    DIR/settings.json only, keeping every key setup does not change (owner, the writable/effects fences, a hand edit);
    it must name DIR, else refuse. No file is ever written from the other."""
    data = data.resolve()
    keys = data / "keys"
    hosts = list(targets)
    home = os.environ.get("HUE_BRIDGE_UI_HOME")
    addon = bool(home)
    if home and Path(home).resolve() != data:
        say(f"refused: HUE_BRIDGE_UI_HOME is {home} but the data directory is {data}; they must be the same folder")
        return 2
    if addon:
        try:
            env = read_settings_file({"HUE_BRIDGE_UI_HOME": str(data)})
        except ConfigError as e:
            say(f"refused: {e}; fix or remove it, then run setup again")
            return 2
    else:
        env = read_env(data / "hue_bridge_ui.env")
    if offline is not None:
        if hosts:
            say("refused: --offline takes no bridge address")
            return 2
    elif not hosts and env.get("HUE_BRIDGE_UI_BRIDGES"):
        hosts = list(_bridges(env["HUE_BRIDGE_UI_BRIDGES"]).values())  # a re-run: check the bridges already set up
    elif not hosts:
        say("looking for Hue bridges on this network (mDNS) ...")
        hosts = discover()
        if not hosts and ask is not None:
            typed = ask("No bridge answered. Bridge IP address (Hue app: Settings > My Hue system > i): ").strip()
            hosts = [typed] if typed else []
        if not hosts:
            say("refused: no bridge found. Give its address: hue_bridge_ui setup 192.168.0.50")
            return 1
    env.pop("HUE_BRIDGE_UI_OFFLINE", None)
    demo_db = str(data / "demo.db")
    if env.get("HUE_BRIDGE_UI_DB") == demo_db:
        del env["HUE_BRIDGE_UI_DB"]  # the demo's cache only: a live house never reloads the demo's bridges
    if offline is not None:
        env["HUE_BRIDGE_UI_OFFLINE"] = str(offline)
        env["HUE_BRIDGE_UI_DB"] = demo_db
        say(f"demo: serve the fixture house in {offline} (Demo house: no bridge, nothing is changed)")
    bridges = _bridges(env.get("HUE_BRIDGE_UI_BRIDGES", ""))
    wrote: list[str] = []
    paired: list[str] = []

    def refuse(why: str) -> int:
        say(f"refused: {why}")
        if paired:  # an earlier bridge did pair: name its key in hue_bridge_ui.env, or nothing would ever use it
            _write_env(data, env, bridges, say, wrote, addon)
            say(f"kept {', '.join(paired)}; run setup again with the address of the bridge that failed")
        return 1

    for target in hosts:
        try:
            host, port = parse_target(target)
        except SetupError as e:
            return refuse(str(e))
        try:
            cfg = public_config(host, port)
        except (OSError, ValueError, SetupError) as e:
            return refuse(f"{host}: no Hue bridge answered ({e})")
        br = Bridge(host, port, str(cfg["bridgeid"]).upper(), ca)
        say(f"found {cfg.get('name', '?')} ({br.bridge_id}) at {br.address}, API version {cfg.get('apiversion', '?')}")
        keyfile, ckfile = keys / f"{br.bridge_id}.key", keys / f"{br.bridge_id}.clientkey"
        try:
            old = keyfile.read_text(encoding="utf-8").strip() if keyfile.exists() else ""
            if old and br.key_valid(old):
                say(f"exists {keyfile} (the bridge still accepts it)")
                was = bridges.get(br.bridge_id)
                if was and was != br.address:
                    say(f"moved {br.bridge_id} from {was} to {br.address}; its key is kept")
            else:
                say(f"press the round link button on {cfg.get('name', 'the bridge')} now; "
                    f"waiting up to {wait_s:.0f} s ...")
                key, clientkey = br.pair(wait_s=wait_s, sleep=sleep)
                write_secret(keyfile, key + "\n")
                wrote.append(str(keyfile))
                if clientkey:
                    write_secret(ckfile, clientkey + "\n")
                    wrote.append(str(ckfile))
                say(f"paired: wrote {keyfile}" + (f" and {ckfile}" if clientkey else ""))
                paired.append(br.bridge_id)
        except (OSError, ValueError, SetupError) as e:
            return refuse(str(e))
        bridges[br.bridge_id] = br.address
        env[f"HUE_BRIDGE_UI_KEYFILE_{br.bridge_id}"] = str(keyfile)
        if ckfile.exists():
            env[f"HUE_BRIDGE_UI_CLIENTKEYFILE_{br.bridge_id}"] = str(ckfile)
    if addon:  # Home Assistant is the door: no Caddy secret and no password, nothing reads them there
        env.pop("HUE_BRIDGE_UI_SECRET_FILE", None)
    else:
        _front_door(data, env, say, wrote)
    _write_env(data, env, bridges, say, wrote, addon)
    say(f"done: {len(wrote)} file(s) written" if wrote else "done: everything exists, nothing written")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="hue_bridge_ui setup", description=__doc__.split("\n\n", 1)[0] if __doc__ else None)
    ap.add_argument("bridge", nargs="*", help="bridge address IP[:PORT] (default: find it with mDNS, else ask)")
    ap.add_argument("--data", type=Path, default=Path("/data"),
                    help="where keys, secret and hue_bridge_ui.env go (default /data, the image's volume)")
    ap.add_argument("--offline", type=Path, default=None, metavar="DIR",
                    help="no bridge: serve the fixture house under DIR read-only (the image: /app/fixtures/house-a)")
    ap.add_argument("--wait", type=float, default=30.0, help="seconds to wait for the link button (default 30)")
    ap.add_argument("--ca", type=Path, default=Path(os.environ["HUE_BRIDGE_UI_CA"]) if os.environ.get("HUE_BRIDGE_UI_CA")
                    else DEFAULT_CA, help="pinned CA bundle (default: HUE_BRIDGE_UI_CA, else the packaged Hue roots)")
    a = ap.parse_args(argv)
    interactive = sys.stdin.isatty()
    return run(a.data, a.bridge, ca=a.ca, wait_s=a.wait, ask=input if interactive else None, offline=a.offline)
