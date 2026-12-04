"""ReadOnlyBridgeClient: parsing, tokenisation boundary, TLS pin, GET-only shape."""

from __future__ import annotations

import inspect
import json
import logging
import ssl
import time
from pathlib import Path

import pytest

import hue_bridge_ui.bridge.client as client_mod
from hue_bridge_ui.bridge.client import (
    KEY_SHAPE,
    PinError,
    ReadOnlyBridgeClient,
    RedactingFilter,
    bridge_ssl_context,
    keyfile_from_env,
)
from hue_bridge_ui.core.address import Class, Resource
from hue_bridge_ui.core.refs import refs
from tests._fixtures import IPS, load_v1
from tests.conftest import Live, raw_dump
from tests.fakebridge import PKI, FakeBridge, serve, synthetic_key

MUTATORS = ("put", "post", "delete", "patch", "request", "send", "write", "set_state", "stream")


def _client(lv: Live, **kw: object) -> ReadOnlyBridgeClient:
    return ReadOnlyBridgeClient("127.0.0.1", lv.bridge_id, lv.keyfile, ca_path=lv.pki.ca, port=lv.port,
                                **kw)  # type: ignore[arg-type]


def test_no_mutating_attribute_exists() -> None:
    names = {n.lower() for n in dir(ReadOnlyBridgeClient)}
    for bad in ("put", "post", "delete"):
        assert bad not in names
        assert not any(n == bad or n.startswith(bad + "_") or n.endswith("_" + bad) for n in names), bad
    # and no public method name that suggests a verb other than GET
    assert not {n for n in names if not n.startswith("_")} & set(MUTATORS)


def test_client_source_sends_get_only() -> None:
    src = inspect.getsource(client_mod)
    for verb in ("PUT", "POST", "DELETE", "PATCH", ".put(", ".post(", ".delete(", ".patch("):
        assert verb not in src.replace("GET only", ""), verb
    assert '"GET"' in src  # the eventstream stream("GET", ...) call


@pytest.mark.parametrize("ip", IPS)
def test_parses_every_baseline_fixture(ip: str, tmp_path: Path, pki_dir: PKI) -> None:
    ours, foreign = synthetic_key(), synthetic_key()
    dump, _ = raw_dump(ip, ours, foreign)
    kf = tmp_path / "k"
    kf.write_text(ours)
    fb = FakeBridge(dump, ours)
    with serve(fb, pki_dir.leaf_cert, pki_dir.leaf_key) as port:
        # The test leaf's CN is the fixture bridge's id; every fixture is served under it (the pin is
        # exercised by the wrong-CN/wrong-CA tests; this test is about parsing + tokenising).
        c = ReadOnlyBridgeClient("127.0.0.1", "EC5EEDFFFEAF55DC", kf, ca_path=pki_dir.ca, port=port)
        full = c.full()
    base = load_v1(ip)
    for cls in ("lights", "groups", "scenes", "rules", "schedules", "sensors", "resourcelinks"):
        assert set(full[cls]) == set(base[cls]), cls
        for rid, body in full[cls].items():
            refs(Resource(Class(cls), rid, body))  # every body still parses (0 RefsError)
    blob = json.dumps(full)
    assert ours not in blob and foreign not in blob
    assert not KEY_SHAPE.search(blob)
    assert full["config"]["apiversion"].startswith("1.78.")
    c.close()


def test_tokeniser_two_keys_never_leave(live: Live, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    alerts: list[tuple[str, str, str]] = []
    c = _client(live, alert=lambda *a: alerts.append(a))
    full, caps, cfg = c.full(), c.capabilities(), c.refresh_whitelist()
    rules = c.get_class("rules")
    bodies = json.dumps([full, caps, cfg, rules])
    for k in (live.ours, live.foreign):
        assert k not in bodies
        assert k not in repr(c) and k not in str(c)
        assert k not in caplog.text
    # owner fields, /api/<key>/ paths and whitelist keys are all tokens
    owners = {r["owner"] for r in full["rules"].values()}
    assert all(o.startswith("key:") for o in owners)
    assert any(s["command"]["address"].startswith("/api/key:") for s in full["schedules"].values())
    assert c.our_token in full["config"]["whitelist"]
    assert caps["notes"].startswith("/api/key:")
    assert alerts == []  # nothing slipped past the structured pass
    # the requests really carried the key (positive control: the bridge saw it)
    assert any(live.ours in path for _, path in live.fb.calls)


def test_tokeniser_disabled_leaks_positive_control(live: Live) -> None:
    c = _client(live)
    c.tokenise = lambda obj: obj  # type: ignore[method-assign]
    assert live.foreign in json.dumps(c.full())


def test_tokeniser_miss_is_redacted_and_alerted(live: Live) -> None:
    alerts: list[tuple[str, str, str]] = []
    c = _client(live, alert=lambda *a: alerts.append(a))
    stray = synthetic_key()  # a key-shaped string that is in no whitelist
    out = json.dumps(c.tokenise({"description": f"left by {stray} somewhere"}))
    assert stray not in out and "key:miss-" in out
    assert alerts and alerts[0][0] == "tokeniser_miss"


def test_redacting_filter_on_any_logger() -> None:
    k = synthetic_key()
    rec = logging.LogRecord("x", logging.INFO, __file__, 1, "GET https://h/api/%s/lights", (k,), None)
    RedactingFilter().filter(rec)
    assert k not in rec.getMessage() and "/api/***/" in rec.getMessage()


def test_wrong_bridge_id_refused(tmp_path: Path, pki_dir: PKI, live: Live) -> None:
    alerts: list[tuple[str, str, str]] = []
    with serve(live.fb, pki_dir.wrong_cn_cert, pki_dir.wrong_cn_key) as port:
        with pytest.raises(PinError):
            ReadOnlyBridgeClient("127.0.0.1", live.bridge_id, live.keyfile, ca_path=pki_dir.ca,
                                 port=port, alert=lambda *a: alerts.append(a))
    assert alerts and alerts[0][0] == "tls_mismatch"
    assert not any(live.ours in p for _, p in live.fb.calls)  # refused before any request line


def test_wrong_ca_refused(pki_dir: PKI, live: Live) -> None:
    with serve(live.fb, pki_dir.other_ca_cert, pki_dir.other_ca_key) as port:
        with pytest.raises(PinError):
            ReadOnlyBridgeClient("127.0.0.1", live.bridge_id, live.keyfile, ca_path=pki_dir.ca, port=port)
    assert not any(live.ours in p for _, p in live.fb.calls)


def test_packaged_ca_is_the_signify_roots() -> None:
    ctx = bridge_ssl_context()
    subjects = {dict(x[0] for x in c["subject"])["commonName"] for c in ctx.get_ca_certs()}
    assert subjects == {"root-bridge", "Hue Root CA 01"}
    assert ctx.verify_mode is ssl.CERT_REQUIRED and ctx.check_hostname


def test_check_peer_rejects_cn_mismatch_even_if_handshake_passed(live: Live) -> None:
    c = _client(live)
    c.bridge_id = "EC5EEDFFFE000000"  # SNI still matches the leaf; the CN assert must catch it
    with pytest.raises(PinError):
        c.get_class("lights")


def test_keyfile_path_from_env(tmp_path: Path) -> None:
    assert keyfile_from_env("ec5eedfffeaf55dc", {"HUE_BRIDGE_UI_KEYFILE_EC5EEDFFFEAF55DC": "/k/x"}) == Path("/k/x")
    with pytest.raises(Exception):
        keyfile_from_env("EC5EEDFFFEAF55DC", {})


@pytest.mark.parametrize("endpoint", ["v1", "v2"])
def test_read_failure_retains_safe_transport_cause(live: Live, monkeypatch: pytest.MonkeyPatch,
                                                 endpoint: str) -> None:
    import httpx

    c = _client(live)

    def fail(*args: object, **kwargs: object) -> object:
        try:
            raise ConnectionResetError(104, f"secret {live.ours}")
        except ConnectionResetError as cause:
            raise httpx.ReadError(f"https://bridge/api/{live.ours}/config") from cause

    monkeypatch.setattr(c._http, "get", fail)
    with pytest.raises(client_mod.BridgeError) as caught:
        c.get_v2("entertainment_configuration") if endpoint == "v2" else c.capabilities()
    text = str(caught.value)
    assert "ReadError <- ConnectionResetError errno=104" in text
    assert ("v2 GET entertainment_configuration" if endpoint == "v2" else "v1 GET") in text
    assert live.ours not in text and "https://" not in text
    c.close()


@pytest.mark.parametrize("status,body,expected", [
    (503, {}, "HTTP 503"),
    (200, {"errors": [{"type": 901, "description": "secret"}], "data": []}, "codes=[901]"),
    (200, {"errors": [], "data": {}}, "invalid_envelope"),
])
def test_v2_failure_diagnostic_has_no_payload(live: Live, monkeypatch: pytest.MonkeyPatch,
                                             status: int, body: dict[str, object], expected: str) -> None:
    c = _client(live)
    real = c._http.get

    def answer(url: str, **kwargs: object) -> object:
        response = real(url, **kwargs)  # type: ignore[arg-type]
        response.status_code = status
        response._content = json.dumps({**body, "secret": live.ours}).encode()
        return response

    monkeypatch.setattr(c._http, "get", answer)
    with pytest.raises(client_mod.BridgeError) as caught:
        c.get_v2("entertainment_configuration")
    assert expected in str(caught.value)
    assert "v2 GET entertainment_configuration" in str(caught.value)
    assert live.ours not in str(caught.value) and "secret" not in str(caught.value)
    c.close()


# ---------------------------------------------------------------- learn_aliases

@pytest.mark.parametrize("status", [401, 403])
def test_learn_aliases_skips_only_a_revoked_key(live: Live, monkeypatch: pytest.MonkeyPatch, status: int) -> None:
    """401/403 from /auth/v1 is a revoked key: skipped, no alias, no raise."""
    c = _client(live)
    revoked = synthetic_key()  # unknown to the fake bridge: /auth/v1 answers 403
    real = c._http.get

    def refused(url: str, **kw: object) -> object:
        resp = real(url, **kw)  # type: ignore[arg-type]
        if url.endswith("/auth/v1"):
            resp.status_code = status
        return resp

    monkeypatch.setattr(c._http, "get", refused)
    with pytest.raises(client_mod.KeyRevoked):
        c.application_id(revoked)
    c.learn_aliases([revoked])
    assert c._aliases == {}
    c.close()


def test_learn_aliases_retries_a_transient_failure(live: Live, monkeypatch: pytest.MonkeyPatch) -> None:
    """A timeout then a 200: the alias is learned, not dropped as if revoked."""
    sched = synthetic_key()
    live.fb.cloud_keys.add(sched)
    c = _client(live)
    real = c._http.get
    n = {"auth": 0}

    def flaky(url: str, **kw: object) -> object:
        if url.endswith("/auth/v1"):
            n["auth"] += 1
            if n["auth"] == 1:
                raise client_mod.httpx.ReadTimeout("t")
        return real(url, **kw)  # type: ignore[arg-type]
    monkeypatch.setattr(c._http, "get", flaky)
    monkeypatch.setattr(time, "sleep", lambda s: None)
    c.learn_aliases([sched])
    assert n["auth"] == 2
    assert c._aliases == {live.fb.app_id(sched): client_mod.hmac8(sched, b"")}
    c.close()


def test_learn_aliases_raises_after_three_server_errors(live: Live, monkeypatch: pytest.MonkeyPatch) -> None:
    """503 x3: the caller fails loud; a hiccup never reads as a revoked key."""
    sched = synthetic_key()
    live.fb.cloud_keys.add(sched)
    c = _client(live)
    real = c._http.get
    n = {"auth": 0}

    def busy(url: str, **kw: object) -> object:
        if url.endswith("/auth/v1"):
            n["auth"] += 1
            resp = real(url, **kw)  # type: ignore[arg-type]
            resp.status_code = 503
            return resp
        return real(url, **kw)  # type: ignore[arg-type]
    monkeypatch.setattr(c._http, "get", busy)
    monkeypatch.setattr(time, "sleep", lambda s: None)
    with pytest.raises(client_mod.BridgeError) as ei:
        c.learn_aliases([sched])
    assert not isinstance(ei.value, client_mod.KeyRevoked)
    assert n["auth"] == 3
    assert c._aliases == {}
    c.close()
