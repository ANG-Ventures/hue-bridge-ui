"""Foreign-delete routes through the real app (write guard, principal header, env fences): dry run for either
principal, execute `ace` only (`apollo` -> 403), unknown list 404, wrong digest/confirmation 428, and the
decoys deleted only on the full, correct request."""

from __future__ import annotations

import secrets
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from hue_bridge_ui.config import load
from hue_bridge_ui.runtime import Runtime, build_app
from tests.cleanup.test_door import DECOYS, REAL_ZOMBIES, _plant
from tests.writer.conftest import WRig
from tests.writer.conftest import wrig as wrig  # noqa: F401 - the writable fake bridge fixture, used by name
from tests._fixtures import HOUSE_ENV

B = "EC5EEDFFFEAF55DC"


@contextmanager
def _boot(wrig: WRig, tmp_path: Path, **over: str) -> Iterator[tuple[TestClient, dict[str, str], Runtime]]:
    _plant(wrig)
    secret = secrets.token_urlsafe(32)
    (tmp_path / "secret").write_text(secret)
    env = {"HUE_BRIDGE_UI_BRIDGES": f"{B}@127.0.0.1:{wrig.port}", f"HUE_BRIDGE_UI_KEYFILE_{B}": str(wrig.keyfile),
           "HUE_BRIDGE_UI_CA": str(wrig.pki.ca), "HUE_BRIDGE_UI_SECRET_FILE": str(tmp_path / "secret"),
           "HUE_BRIDGE_UI_DB": str(tmp_path / "d.db"), "HUE_BRIDGE_UI_SSE": "0", "HUE_BRIDGE_UI_WRITABLE_BRIDGES": B,
           "HUE_BRIDGE_UI_FOREIGN_DELETE_BRIDGES": B, "HUE_BRIDGE_UI_JOURNAL_DIR": str(tmp_path / "j"),
           "HUE_BRIDGE_UI_ALLOWED_HOSTS": "ui.example", **over}
    rt = Runtime(load({**HOUSE_ENV, **env}))
    rt.start_live(threads=False)
    wrig.w.close()
    rt.open_writers()
    app = build_app(rt)
    c = TestClient(app, base_url="https://ui.example",
                   headers={"x-hue-bridge-ui-secret": secret, "x-hue-bridge-ui-principal": "ace", "origin": "https://ui.example"})
    try:
        c.headers["x-hue-bridge-ui-csrf"] = c.get("/api/csrf").json()["csrf"]
        yield c, rt.settings.env, rt  # type: ignore[misc]  (the dict the door's fences re-read)
    finally:
        c.close()
        rt.close()  # writers, clients, cache, prefs (the session fd guard)
        wrig.w = wrig.writer(store="after")


@pytest.fixture
def client(wrig: WRig, tmp_path: Path) -> Iterator[tuple[TestClient, dict[str, str]]]:
    with _boot(wrig, tmp_path) as (c, env, _):
        yield c, env


def test_a_lowercase_writable_id_boots_and_cleans(wrig: WRig, tmp_path: Path) -> None:
    """The allowlist upper-cases ` ecb5... `; the door's fences must read it the same way,
    so the app boots, the bridge is writable, and the fence accepts it (decoys deleted)."""
    low = f" {B.lower()} "
    with _boot(wrig, tmp_path, HUE_BRIDGE_UI_WRITABLE_BRIDGES=low, HUE_BRIDGE_UI_FOREIGN_DELETE_BRIDGES=low) as (c, _, rt):
        assert not [a for a in rt.alerts if a["kind"] == "cleanup_disabled"]
        r = _post(c, "execute", _body(c, _dry(c), DECOYS))
        assert r.status_code == 200, r.text
        assert sorted(_deletes(wrig)) == sorted("/" + k for k in DECOYS)


def test_a_door_that_cannot_build_its_fences_disables_cleanup_only(wrig: WRig, tmp_path: Path) -> None:
    """Boot never fails because of cleanup: a malformed delete fence leaves the app up, alerts
    `cleanup_disabled`, and registers no cleanup route."""
    with _boot(wrig, tmp_path, HUE_BRIDGE_UI_FOREIGN_DELETE_BRIDGES="192.0.2.201") as (c, _, rt):
        assert c.get("/health").status_code == 200
        assert [a["kind"] for a in rt.alerts if a["kind"] == "cleanup_disabled"] == ["cleanup_disabled"]
        assert _post(c, f"{B}/dryrun").status_code == 404
        assert not _deletes(wrig)


def _post(c: TestClient, path: str, body: Any = None, who: str = "ace") -> Any:
    url = f"/api/write/cleanup/{path}"
    return c.post(url, json=body, headers={"x-hue-bridge-ui-principal": who})


def _dry(c: TestClient, who: str = "ace") -> dict[str, Any]:
    r = _post(c, f"{B}/dryrun", None, who)
    assert r.status_code == 200, r.text
    out: dict[str, Any] = r.json()
    return out


def _body(c: TestClient, lst: dict[str, Any], keys: list[str]) -> dict[str, Any]:
    from hue_bridge_ui.core.cleanup import Row, digest
    rows = [Row.from_json(x) for x in lst["rows"] if f"{x['cls']}/{x['id']}" in keys]
    dg = digest(rows)
    return {"list_id": lst["list_id"], "ticked": keys, "digest": dg, "confirm": f"Middle Bridge {dg[:8]}"}


def _deletes(wrig: WRig) -> list[str]:
    return [p for m, p, _, _ in wrig.fb.writes if m == "DELETE"]


def test_apollo_may_dry_run_but_execute_is_403(client: tuple[TestClient, dict[str, str]], wrig: WRig) -> None:
    c, _ = client
    lst = _dry(c, "apollo")
    assert {f"{x['cls']}/{x['id']}" for x in lst["rows"]} == set(DECOYS) | REAL_ZOMBIES
    r = _post(c, "execute", _body(c, lst, DECOYS), "apollo")
    assert r.status_code == 403 and r.json()["reason"] == "foreign_delete_principal"
    assert not _deletes(wrig)


def test_ace_executes_the_stored_list(client: tuple[TestClient, dict[str, str]], wrig: WRig) -> None:
    c, _ = client
    lst = _dry(c)
    got = c.get(f"/api/cleanup/list/{lst['list_id']}").json()
    assert got["rows"] == lst["rows"]
    r = _post(c, "execute", _body(c, lst, DECOYS))
    assert r.status_code == 200, r.text
    rc = r.json()["receipt"]
    assert rc["source_snapshot"]["state"] == "complete" and len(rc["ops"]) == 5
    assert sorted(_deletes(wrig)) == sorted("/" + k for k in DECOYS)


def test_execute_is_the_configured_owners(wrig: WRig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The owner-only route follows `HUE_BRIDGE_UI_OWNER`: with owner `alice`, `ace` (still a principal) is
    refused 403 and `alice` executes. A principal outside `HUE_BRIDGE_UI_PRINCIPALS` is refused at the front door."""
    who = {"HUE_BRIDGE_UI_OWNER": "alice", "HUE_BRIDGE_UI_PRINCIPALS": "alice,ace"}
    for k, v in who.items():
        monkeypatch.setenv(k, v)
    with _boot(wrig, tmp_path, **who) as (c, _, _rt):
        lst = _dry(c, "ace")
        r = _post(c, "execute", _body(c, lst, DECOYS), "ace")
        assert r.status_code == 403 and r.json()["reason"] == "foreign_delete_principal", r.text
        assert not _deletes(wrig)
        assert _post(c, f"{B}/dryrun", None, "apollo").status_code == 401  # not a principal here
        r = _post(c, "execute", _body(c, lst, DECOYS), "alice")
        assert r.status_code == 200, r.text
        assert r.json()["receipt"]["principal"] == "alice"
        assert sorted(_deletes(wrig)) == sorted("/" + k for k in DECOYS)


@pytest.mark.parametrize("mut,status,reason", [
    (lambda b: b.update(digest="0" * 64), 428, "digest_mismatch"),
    (lambda b: b.update(confirm="Middle Bridge 00000000"), 428, "typed_confirmation"),
    (lambda b: b.update(list_id="fl_0000000000000000"), 404, "unknown_list"),
])
def test_refusals(client: tuple[TestClient, dict[str, str]], wrig: WRig, mut: Any, status: int, reason: str) -> None:
    c, _ = client
    body = _body(c, _dry(c), DECOYS)
    mut(body)
    r = _post(c, "execute", body)
    assert r.status_code == status and r.json()["reason"] == reason
    assert not _deletes(wrig)


def test_delete_fence_unset_refuses(client: tuple[TestClient, dict[str, str]], wrig: WRig) -> None:
    c, env = client
    lst = _dry(c)
    env["HUE_BRIDGE_UI_FOREIGN_DELETE_BRIDGES"] = ""  # re-read at execute (the kill switch)
    r = _post(c, "execute", _body(c, lst, DECOYS))
    assert r.status_code == 403 and r.json()["reason"] == "foreign_delete_fence"
    assert not _deletes(wrig)


def test_extra_body_keys_refused(client: tuple[TestClient, dict[str, str]], wrig: WRig) -> None:
    c, _ = client
    body = {**_body(c, _dry(c), DECOYS), "rows": []}
    r = _post(c, "execute", body)
    assert r.status_code == 400 and r.json()["reason"] == "body_keys"
    assert not _deletes(wrig)


def test_runtime_fences_read_the_live_process_environment(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """`load()` from the process snapshots `os.environ`; the door's fences must not. Clearing
    the delete fence in the running process revokes it."""
    monkeypatch.setenv("HUE_BRIDGE_UI_BRIDGES", f"{B}@127.0.0.1:1")
    monkeypatch.setenv("HUE_BRIDGE_UI_FOREIGN_DELETE_BRIDGES", B)
    s = load()
    assert s.live_env()["HUE_BRIDGE_UI_FOREIGN_DELETE_BRIDGES"] == B
    monkeypatch.setenv("HUE_BRIDGE_UI_FOREIGN_DELETE_BRIDGES", "")
    assert s.live_env()["HUE_BRIDGE_UI_FOREIGN_DELETE_BRIDGES"] == "" and s.env["HUE_BRIDGE_UI_FOREIGN_DELETE_BRIDGES"] == B
    explicit = load({**HOUSE_ENV, "HUE_BRIDGE_UI_BRIDGES": f"{B}@127.0.0.1:1"})
    assert explicit.live_env() is explicit.env  # an injected mapping stays the source (tests)
