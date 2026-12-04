"""The real entrypoint: `python -m hue_bridge_ui serve --offline <four fixtures>` as a subprocess, every
route over its ONE listener: loopback TCP (production) and a unix socket (tests). On
Linux the process's sockets are read from /proc: exactly one LISTEN socket, bound to loopback."""

from __future__ import annotations

import os
import secrets
import signal
import socket
import stat
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest

from hue_bridge_ui.web.app import PRINCIPAL_HEADER, SECRET_HEADER
from tests._fixtures import FIXTURES, HOUSE_ENV, REPO
from tests.web.test_web import ROUTES


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _listen_addrs() -> dict[str, str]:
    """inode -> local address hex of every TCP LISTEN socket on the host."""
    out = {}
    for f in ("/proc/net/tcp", "/proc/net/tcp6"):
        for line in Path(f).read_text().splitlines()[1:]:
            parts = line.split()
            if parts[3] == "0A":  # LISTEN
                out[parts[9]] = parts[1].split(":")[0]
    return out


def _proc_socket_inodes(pid: int) -> set[str]:
    out = set()
    for fd in os.listdir(f"/proc/{pid}/fd"):
        try:
            link = os.readlink(f"/proc/{pid}/fd/{fd}")
        except FileNotFoundError:  # fd closed between listdir and readlink
            continue
        if link.startswith("socket:["):
            out.add(link[len("socket:["):-1])
    return out


LOOPBACK_HEX = {"0100007F", "00000000000000000000000001000000"}  # 127.0.0.1, ::1 (/proc byte order)


@pytest.mark.parametrize("kind", ["tcp", "unix"])
def test_offline_entrypoint_serves_every_route(tmp_path: Path, kind: str) -> None:
    secret = secrets.token_urlsafe(32)
    (tmp_path / "secret").write_text(secret)
    sock = tmp_path / "run" / "hue_bridge_ui.sock"
    port = free_port()
    env = {**{k: v for k, v in os.environ.items() if not k.startswith("HUE_BRIDGE_UI_")}, **HOUSE_ENV}
    env.update(HUE_BRIDGE_UI_SECRET_FILE=str(tmp_path / "secret"), HUE_BRIDGE_UI_DB=str(tmp_path / "state.db"),
               PYTHONPATH=str(REPO))
    if kind == "tcp":
        env["HUE_BRIDGE_UI_LISTEN"] = f"127.0.0.1:{port}"
        transport = httpx.HTTPTransport()
        base = f"http://127.0.0.1:{port}"
    else:
        env["HUE_BRIDGE_UI_LISTEN"] = f"unix:{sock}"
        transport = httpx.HTTPTransport(uds=str(sock))
        base = "http://ui.example"
    p = subprocess.Popen([sys.executable, "-m", "hue_bridge_ui", "serve", "--offline", str(FIXTURES)], env=env,
                         cwd=tmp_path, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        h = {"host": "ui.example", SECRET_HEADER: secret, PRINCIPAL_HEADER: "ace"}
        with httpx.Client(transport=transport, timeout=10, trust_env=False) as c:
            for _ in range(300):
                if p.poll() is not None:
                    pytest.fail(p.stdout.read() if p.stdout else "exited")
                try:
                    c.get(f"{base}/health", headers=h)
                    break
                except httpx.TransportError:
                    time.sleep(0.05)
            else:
                pytest.fail("app never answered")
            if kind == "unix":
                assert stat.S_IMODE(sock.stat().st_mode) == 0o660
            else:
                assert not sock.exists()
            for path in ROUTES:
                r = c.get(f"{base}{path}", headers=h)
                assert r.status_code == 200, (path, r.text[:200])
            assert c.get(f"{base}/health", headers={"host": "ui.example"}).status_code == 401
            assert c.get(f"{base}/health", headers={**h, SECRET_HEADER: "x" * 32}).status_code == 401
            assert c.get(f"{base}/health", headers=h).json()["mode"] == "offline"
        if Path("/proc/net/tcp").exists():
            mine = _proc_socket_inodes(p.pid)
            assert mine, "process holds no sockets at all?"
            listening = {i: a for i, a in _listen_addrs().items() if i in mine}
            if kind == "unix":
                assert not listening, f"unix mode has a TCP listener: {listening}"
            else:
                assert len(listening) == 1, listening
                assert set(listening.values()) <= LOOPBACK_HEX, f"non-loopback bind: {listening}"
    finally:
        p.send_signal(signal.SIGTERM)
        try:
            p.wait(10)
        except subprocess.TimeoutExpired:
            p.kill()


def test_entrypoint_refuses_lan_listen(tmp_path: Path) -> None:
    (tmp_path / "secret").write_text(secrets.token_urlsafe(32))
    env = {k: v for k, v in os.environ.items() if not k.startswith("HUE_BRIDGE_UI_")}
    env.update(PYTHONPATH=str(REPO), HUE_BRIDGE_UI_SECRET_FILE=str(tmp_path / "secret"),
               HUE_BRIDGE_UI_DB=str(tmp_path / "d.db"), HUE_BRIDGE_UI_LISTEN="0.0.0.0:8791")
    r = subprocess.run([sys.executable, "-m", "hue_bridge_ui", "serve", "--offline", str(FIXTURES)], env=env,
                       cwd=tmp_path, capture_output=True, text=True, timeout=60)
    assert r.returncode == 2 and "not loopback" in r.stderr, r.stderr[-400:]


def test_live_mode_without_bridges_refuses(tmp_path: Path) -> None:
    env = {k: v for k, v in os.environ.items() if not k.startswith("HUE_BRIDGE_UI_")}
    env["PYTHONPATH"] = str(REPO)
    r = subprocess.run([sys.executable, "-m", "hue_bridge_ui", "serve"], env=env, cwd=tmp_path,
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 2 and "refusing to start" in r.stderr
