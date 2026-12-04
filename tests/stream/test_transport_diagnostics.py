"""Transport failures retain structural causes, never exception messages or PSKs."""
from __future__ import annotations

import errno
from types import SimpleNamespace
from typing import Any

import pytest

from hue_bridge_ui.stream.transport import DtlsStream, TransportError, failure_cause
from pathlib import Path
import subprocess


def test_preflight_selection_is_read_only(monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.harness import effects_ui_preflight as preflight, coordinator as c
    calls: list[bool] = []
    monkeypatch.setattr(preflight, "run_ui", lambda p, *, preflight=False: calls.append(preflight))
    preflight.test_ui_preflight(None)  # type: ignore[arg-type]
    assert calls == [True]
    assert c.validate_selection(["tests/harness/effects_ui_preflight.py", "--proxy"]).ids == ("ui-preflight",)


def test_supervisor_read_diagnostic_is_safe(monkeypatch: pytest.MonkeyPatch,
                                           caplog: pytest.LogCaptureFixture) -> None:
    from hue_bridge_ui.bridge.client import BridgeError
    from hue_bridge_ui.stream.engine import OpRun, StreamEngine
    from typing import cast

    engine = object.__new__(StreamEngine)
    error = BridgeError("private response body")
    error.diagnostic = "v2 GET entertainment_configuration: HTTP 503"

    def fail(*args: Any) -> Any:
        raise error

    monkeypatch.setattr(engine, "_slot_and_obs", fail)
    assert engine._judge(cast(OpRun, SimpleNamespace(op_id="op_test"))) is None
    assert error.diagnostic in caplog.text
    assert "private response body" not in caplog.text


def test_ui_start_timeout_keeps_failure_evidence(tmp_path: Path) -> None:
    from tests.harness.effects_ui_actions import drive

    class Page:
        def go(self, *args: Any, **kwargs: Any) -> None:
            pass

        def js(self, expression: str) -> Any:
            return '{"note":"Bridge unavailable","toast":"","path":"/effects"}' if "JSON.stringify" in expression else True

        def wait(self, *args: Any) -> None:
            raise TimeoutError("Running")

        def shot(self, path: Path) -> None:
            path.write_bytes(b"screenshot")

    observed: list[str] = []
    with pytest.raises(TimeoutError):
        drive(Page(), tmp_path, lambda: observed.append("running"), lambda: observed.append("restored"))
    assert observed == []
    assert "Bridge unavailable" in (tmp_path / "start-failure.json").read_text()
    assert (tmp_path / "start-failure.png").is_file()


def test_ui_binds_running_and_stop_to_start_identity(tmp_path: Path) -> None:
    from tests.harness.effects_ui_actions import drive

    class Page:
        console: list[str] = []

        def __init__(self) -> None:
            self.stopped: list[str] = []

        def go(self, *args: Any, **kwargs: Any) -> None:
            pass

        def js(self, expression: str) -> Any:
            if expression == "window.__fxStartedOp":
                return "op_current"
            if "JSON.stringify(window.__fxStartTrace)" in expression:
                return "[]"
            # Fixture order: historical stopped op first, active returned op second.
            import json
            selector = json.loads(expression.split("document.querySelector(", 1)[1].split(").", 1)[0]) if 'document.querySelector("' in expression else ""
            if "data-f=state" in expression:
                return "running" if 'data-op="op_current"' in selector else "stopped, lights restored"
            if "data-fx=stop" in expression:
                self.stopped.append("op_current" if 'data-op="op_current"' in selector else "op_history")
            if "fxbadge" in expression:
                return "Stored on bridge" if "fxseqs" in expression else "Runs on Hue Bridge UI"
            return True

        def wait(self, *args: Any) -> None:
            pass

        def overflow(self) -> dict[str, int]:
            return {"sw": 390, "iw": 390}

        def shot(self, path: Path) -> None:
            path.write_bytes(b"screenshot")

    page = Page()
    result = drive(page, tmp_path, lambda: None, lambda: None)
    assert page.stopped == ["op_current"]
    assert result["op_id"] == "op_current"


def test_container_log_redacts_secrets(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.harness.effects_ui_gate import retain_container_log
    def logs(*args: Any, **kwargs: Any) -> Any:
        return subprocess.CompletedProcess(args, 0, "TransportError errno=101 key-value", "token-value")
    monkeypatch.setattr(subprocess, "run", logs)
    retain_container_log("scratch", tmp_path, ["key-value", "token-value"])
    assert (tmp_path / "container.log").read_text() == "TransportError errno=101 [REDACTED][REDACTED]"
    assert (tmp_path / "container.log").stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("operation", ["connect", "send"])
def test_transport_failure_retains_safe_cause(operation: str) -> None:
    secret = "private-clientkey-and-identity"
    def fail(*args: Any) -> None:
        try:
            raise OSError(errno.ENETUNREACH, secret)
        except OSError as cause:
            raise RuntimeError(secret) from cause
    stream = object.__new__(DtlsStream)
    stream._addr = ("192.0.2.1", 2100)
    stream._tls = SimpleNamespace()
    stream._sock = SimpleNamespace(connect=fail, send=fail, settimeout=lambda _: None)
    with pytest.raises(TransportError) as caught:
        stream.connect() if operation == "connect" else stream.send(b"frame")
    text = str(caught.value)
    assert "RuntimeError" in text and "OSError" in text
    assert f"errno={errno.ENETUNREACH}" in text
    assert secret not in text and caught.value.__suppress_context__
    diagnostic = failure_cause(caught.value)
    assert "RuntimeError" in diagnostic and f"errno={errno.ENETUNREACH}" in diagnostic
    assert secret not in diagnostic
