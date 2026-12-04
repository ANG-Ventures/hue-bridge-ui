"""Coordinator effects-ui gate: browser -> scratch container -> recording proxy -> Middle.

Requires HUE_BRIDGE_UI_UI_IMAGE naming the image built from this exact checkout. Never uses the
production container. Recovery debts live under rig-state, not pytest's temporary directory.
"""
from __future__ import annotations

import json
import os
import secrets
import socket
import subprocess
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

from hue_bridge_ui.core.address import Class, Resource
from hue_bridge_ui.core.ownership import MappingView, OwnershipContext
from hue_bridge_ui.writer.writer import signature_matches
from tests.harness.foreign_diff import foreign_diff
from tests.e2e.probes_effects import B, RESULTS, Probe, probe, recover_probe  # noqa: F401
from tests.harness.effects_ui_recovery import recover_ui
from tests.fakebridge import make_pki
from tests.harness.p2c_ui_gate import caddy_shim, serve_tls
from tests.harness.p4c_recovery import normalise


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def retain_container_log(name: str, out: Path, secrets_to_hide: list[str]) -> None:
    result = subprocess.run(["docker", "logs", name], capture_output=True, text=True, check=False)
    text = result.stdout + result.stderr
    for value in sorted(filter(None, secrets_to_hide), key=len, reverse=True):
        text = text.replace(value, "[REDACTED]")
    target = out / "container.log"
    target.write_text(text)
    target.chmod(0o600)


def test_ui(probe: Probe) -> None:
    run_ui(probe)


def run_ui(probe: Probe, *, preflight: bool = False) -> None:
    p = probe
    # systemd-run does not carry the client's environment: default to the image built from the deployed
    # CODE dir (`docker build -t hue-bridge-ui-ui:<.deployed-sha[:12]> .` at deploy time).
    marker = Path(__file__).resolve().parents[2] / ".deployed-sha"
    image = os.environ.get("HUE_BRIDGE_UI_UI_IMAGE") or (
        f"hue-bridge-ui-ui:{marker.read_text().strip()[:12]}" if marker.exists() else None)
    assert image, "build exact-head scratch image, set HUE_BRIDGE_UI_UI_IMAGE before coordinator launch"
    assert subprocess.run(["docker", "image", "inspect", image], capture_output=True).returncode == 0, \
        f"scratch image {image} not built; nothing sent"
    assert not any(c.get("status") == "active" for c in p.configs()), "slot busy; nothing sent"
    state = p.evidence.parent / "ui-product"
    state.mkdir(parents=True, exist_ok=True)
    out = p.evidence.parent / "ui-live"
    out.mkdir(parents=True, exist_ok=True)
    def snapshot() -> dict[tuple[Class, str], Resource]:
        # Same versioned bridge-equality oracle as seq-uninstall: rule-driven interval schedule status
        # is live state, never a stored automation payload.
        full = normalise(p.reader.full())
        classes = (Class.lights, Class.groups, Class.scenes, Class.rules, Class.sensors, Class.schedules,
                   Class.resourcelinks)
        return {(cls, str(rid)): Resource(cls, str(rid), body)
                for cls in classes for rid, body in (full.get(cls.value) or {}).items()}

    before = snapshot()
    configs_before = p.configs()
    oracle = p.light("8")
    if not preflight:
        p.ledger.touch("8", p.light)
    web = Path(os.environ[f"HUE_BRIDGE_UI_KEYFILE_{B}"])
    clientkey = Path(os.environ[f"HUE_BRIDGE_UI_CLIENTKEYFILE_{B}"])
    secret = secrets.token_urlsafe(32)
    secret_file = state / "secret"
    secret_file.write_text(secret)
    secret_file.chmod(0o600)
    port = free_port()
    proxy_port = p.w._session._base.rsplit(":", 1)[1]
    ca = p.px.log_path.parent / "proxy-pki/test-root.pem"
    repo = Path(__file__).resolve().parents[2]
    name = "hue-bridge-ui-ui-" + os.environ["HUE_BRIDGE_UI_COORDINATOR_RUN"]
    env = {"HUE_BRIDGE_UI_BRIDGES": f"{B}@{p.ip}", "HUE_BRIDGE_UI_WRITABLE_BRIDGES": B, "HUE_BRIDGE_UI_EFFECTS_BRIDGES": B,
           f"HUE_BRIDGE_UI_KEYFILE_{B}": str(web), f"HUE_BRIDGE_UI_CLIENTKEYFILE_{B}": str(clientkey),
           "HUE_BRIDGE_UI_SECRET_FILE": str(secret_file), "HUE_BRIDGE_UI_DB": str(state / "cache.db"),
           "HUE_BRIDGE_UI_JOURNAL_DIR": str(state), "HUE_BRIDGE_UI_UI_PROXY_PORT": proxy_port,
           "HUE_BRIDGE_UI_UI_PROXY_CA": str(ca), "HUE_BRIDGE_UI_UI_PORT": str(port), "PYTHONPATH": "/src"}
    command = ["docker", "run", "--detach", "--name", name, "--network=host",
               "--user", f"{os.getuid()}:{os.getgid()}", "--entrypoint", "python"]
    for path, mode in ((repo, "ro"), (state, "rw"), (web.parent, "ro"), (ca.parent, "ro")):
        target = "/src" if path == repo else str(path)
        command += ["--mount", f"type=bind,source={path},target={target},readonly" if mode == "ro"
                    else f"type=bind,source={path},target={target}"]
    for key, value in env.items():
        command += ["--env", f"{key}={value}"]
    command += [image, "-m", "tests.harness.effects_ui_product"]
    report: dict[str, Any] = {}
    started = False
    try:
        (state / "container.json").write_text(json.dumps({"name": name}))
        subprocess.run(command, check=True, capture_output=True)
        started = True
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", headers={"Host": "ui.example",
                          "X-Hue-Bridge-UI-Secret": secret, "X-Hue-Bridge-UI-Principal": "ace"}) as client:
            deadline = time.monotonic() + 90
            while True:
                try:
                    if client.get("/health").status_code == 200:
                        break
                except httpx.HTTPError:
                    pass
                assert time.monotonic() < deadline, "scratch container failed readiness"
                time.sleep(0.2)

            started_at = time.monotonic()
            response = client.get("/effects?tab=run&room=middle/82", timeout=90)
            response.raise_for_status()
            assert 'id="fxrun"' in response.text, "effects preflight returned wrong page"
            print(f"scratch effects GET PASS in {time.monotonic() - started_at:.3f}s", flush=True)

            async def forward(scope: Any, receive: Any, send: Any) -> None:
                # The TLS front door injects identity, just as Caddy does. Forward bytes to
                # the actual container; no engine or Runtime lives in the browser harness.
                if preflight and scope["method"] not in ("GET", "HEAD") and scope["path"] != "/__ui/observe":
                    raise AssertionError("read-only preflight refused a UI write")
                if scope["path"] == "/__ui/observe":
                    message = await receive()
                    data = json.loads(message.get("body") or b"{}")
                    if data.get("stage") == "running":
                        running()
                    elif data.get("stage") == "restored":
                        restored()
                    elif data.get("stage") == "preflight" and preflight:
                        report["browser"] = {"preflight": True}
                    elif data.get("stage") == "done" and not preflight:
                        assert "start" in report and report.get("restore", {}).get("restored") is True
                        report["browser"] = data["result"]
                    else:
                        raise ValueError("unknown UI observation stage")
                    await send({"type": "http.response.start", "status": 200, "headers": []})
                    await send({"type": "http.response.body", "body": b"{}"})
                    return
                body = b""
                request_started = time.monotonic()
                while True:
                    message = await receive()
                    body += message.get("body", b"")
                    if not message.get("more_body"):
                        break
                if scope["path"] == "/api/write/effects/run":
                    with (out / "start-response.jsonl").open("a") as evidence:
                        evidence.write(json.dumps({"stage": "request_received", "at": time.time()}) + "\n")
                headers = [(k.decode(), v.decode()) for k, v in scope["headers"] if k not in (b"host", b"content-length")]
                path = scope["path"] + ("?" + scope["query_string"].decode() if scope["query_string"] else "")
                # read=None: /api/events is a long-lived SSE stream; a read timeout would end it mid-run
                async with httpx.AsyncClient(timeout=httpx.Timeout(90, read=None)) as upstream:
                    async with upstream.stream(scope["method"], f"http://127.0.0.1:{port}{path}",
                                               headers=[("Host", "ui.example"), *headers], content=body) as response:
                        if scope["path"] == "/api/write/effects/run":
                            with (out / "start-response.jsonl").open("a") as evidence:
                                evidence.write(json.dumps({"stage": "response_headers", "at": time.time(),
                                    "elapsed_s": time.monotonic() - request_started,
                                    "status": response.status_code}) + "\n")
                        await send({"type": "http.response.start", "status": response.status_code,
                                    "headers": [(k, v) for k, v in response.headers.raw
                                                if k.lower() not in (b"content-encoding", b"transfer-encoding",
                                                                     b"content-length")]})
                        response_body = b""
                        async for chunk in response.aiter_bytes():
                            if scope["path"] == "/api/write/effects/run":
                                response_body += chunk
                            await send({"type": "http.response.body", "body": chunk, "more_body": True})
                        await send({"type": "http.response.body", "body": b""})
                        if scope["path"] == "/api/write/effects/run":
                            try:
                                payload = json.loads(response_body)
                                state = (payload.get("op") or {}).get("state")
                            except (ValueError, AttributeError, TypeError):
                                state = None
                            with (out / "start-response.jsonl").open("a") as evidence:
                                evidence.write(json.dumps({"stage": "response_complete", "at": time.time(),
                                    "elapsed_s": time.monotonic() - request_started,
                                    "status": response.status_code,
                                    "op_state": state if state in ("activating", "running", "closed", "reconnecting") else None,
                                    "bytes": len(response_body)}) + "\n")

            def running() -> None:
                active = [c for c in p.configs() if c.get("status") == "active"]
                assert len(active) == 1 and (active[0].get("active_streamer") or {}).get("rid") == p.web_id
                report["start"] = {"configuration": active[0]["id"], "active_streamer": p.web_id}

            def restored() -> None:
                readback = p.light("8")
                assert signature_matches(oracle, readback), "product stop did not restore harness oracle"
                report["restore"] = {"oracle": oracle, "readback": readback, "restored": True}

            pki = make_pki(state / "app-pki", "Hue Bridge UI")
            with serve_tls(caddy_shim(forward, secret), pki.leaf_cert, pki.leaf_key) as tls_port:
                ready = state / "ui-ready.json"
                ready.write_text(json.dumps({"run": os.environ["HUE_BRIDGE_UI_COORDINATOR_RUN"], "port": tls_port}))
                try:
                    deadline = time.monotonic() + 300
                    while "browser" not in report:
                        assert time.monotonic() < deadline, "browser-host UI driver did not complete within 300s"
                        time.sleep(0.2)
                finally:
                    ready.unlink(missing_ok=True)
    finally:
        stop_error: subprocess.CalledProcessError | None = None
        try:
            if started:
                try:
                    subprocess.run(["docker", "stop", "--time", "30", name], check=True, capture_output=True)
                except subprocess.CalledProcessError as e:
                    stop_error = e
                retain_container_log(name, out, [secret, web.read_text().strip(), clientkey.read_text().strip()])
        finally:
            try:
                recover_ui(p)
                recover_probe(p)
            finally:
                if started:
                    subprocess.run(["docker", "rm", name], capture_output=True, check=False)
        if stop_error is not None:
            raise stop_error
    after = snapshot()
    ctx = OwnershipContext(frozenset({"key:web"}), p.px.index, B, MappingView(after))
    changes = foreign_diff(before, after, ctx, skip=frozenset())
    report["bridge_diff"] = [str(change) for change in changes]
    report["configurations_equal"] = p.configs() == configs_before
    assert not changes and report["configurations_equal"], report
    assert RESULTS.get("e9") is True
    p.save("ui", report)
    selection = "effects-ui-preflight" if preflight else "effects-ui"
    if preflight:
        assert not p.px.lines, "read-only preflight sent a bridge write"
    record = Path(os.environ["HUE_BRIDGE_UI_RIG_COMPLETION_RECORD"])
    record.write_text(json.dumps({"run": os.environ["HUE_BRIDGE_UI_COORDINATOR_RUN"], "selection": selection,
                                  "ids": ["ui-preflight" if preflight else "ui"], "e9": True}))
    record.chmod(0o600)
    print("ui gate PASS; restored 1/1")
