"""Hue Bridge UI writes to every bridge it is configured with by default.

`Runtime.open_writers` over a three-bridge fixture config: unset = a writer and an effects engine on every bridge, a
list narrows, `none` opens nothing, an unknown id refuses startup. The cleanup door's foreign-delete fence stays
opt-in per bridge. `BridgeWriter.open` and `open_engine` are stubs: nothing dials a bridge.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from hue_bridge_ui.cleanup import Fences
from hue_bridge_ui.config import ConfigError, Settings, parse_bridges
from hue_bridge_ui.runtime import Runtime
from hue_bridge_ui.writer.errors import WriteRefused

A, B, C = "EC5EEDFFFEAF55DC", "EC5EEDFFFE1475F8", "EC5EEDFFFE1D90AC"
BRIDGES = f"{A}@10.0.0.1,{B}@10.0.0.2,{C}@10.0.0.3"


@pytest.fixture
def opened(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    from hue_bridge_ui.writer.writer import BridgeWriter

    def fake_open(host: str, bridge_id: str, keyfile: Path, **kw: Any) -> Any:
        return SimpleNamespace(bridge_id=bridge_id, allowlist=kw["allowlist"], close=lambda: None)

    def fake_engine(writer: Any, *a: Any, **kw: Any) -> Any:  # the real one returns None off effects_bridges
        bid = writer.bridge_id
        return ("v2", "eng") if bid in writer.allowlist.effects and bid in writer.allowlist.writable else None

    monkeypatch.setattr(BridgeWriter, "open", staticmethod(fake_open))
    monkeypatch.setattr("hue_bridge_ui.stream.service.open_engine", fake_engine)
    rts: list[Runtime] = []

    def run(extra: Mapping[str, str]) -> Runtime:
        env = {"HUE_BRIDGE_UI_BRIDGES": BRIDGES, **{f"HUE_BRIDGE_UI_KEYFILE_{x}": str(tmp_path / x) for x in (A, B, C)}, **extra}
        rt = Runtime(Settings(bridges=parse_bridges(BRIDGES), db_path=tmp_path / f"c{len(rts)}.db",
                              journal_dir=tmp_path / "j", env=env))
        rts.append(rt)
        rt.open_writers(reconcile_effects=False)
        return rt

    yield run
    for rt in rts:
        rt.writers, rt.effects = {}, {}
        rt.close()


def test_unset_writes_and_streams_on_every_configured_bridge(opened: Any) -> None:
    rt = opened({})
    assert set(rt.writers) == {A, B, C}
    assert set(rt.effects) == {A, B, C}


def test_a_list_narrows_writes_and_effects(opened: Any) -> None:
    rt = opened({"HUE_BRIDGE_UI_WRITABLE_BRIDGES": f"{A},{B}"})
    assert set(rt.writers) == set(rt.effects) == {A, B}
    rt = opened({"HUE_BRIDGE_UI_EFFECTS_BRIDGES": C})
    assert set(rt.writers) == {A, B, C} and set(rt.effects) == {C}


def test_none_opens_no_writer_so_no_write_route(opened: Any) -> None:
    rt = opened({"HUE_BRIDGE_UI_WRITABLE_BRIDGES": "none"})
    assert rt.writers == {} and rt.effects == {}
    assert rt.cleanup() is None  # no writer, no cleanup door either
    rt = opened({"HUE_BRIDGE_UI_EFFECTS_BRIDGES": "none"})
    assert set(rt.writers) == {A, B, C} and rt.effects == {}


@pytest.mark.parametrize("name", ["HUE_BRIDGE_UI_WRITABLE_BRIDGES", "HUE_BRIDGE_UI_EFFECTS_BRIDGES"])
def test_unknown_bridge_id_refuses_startup(opened: Any, name: str) -> None:
    with pytest.raises(ConfigError, match="0017880AAAAAAAAA not in HUE_BRIDGE_UI_BRIDGES"):
        opened({name: f"{A},0017880AAAAAAAAA"})
    with pytest.raises(ConfigError, match="16-hex"):
        opened({name: "10.0.0.1"})


def _fence(env: Mapping[str, str]) -> Fences:
    return Fences(env=lambda: {"HUE_BRIDGE_UI_BRIDGES": BRIDGES, **env})


def test_foreign_delete_stays_opt_in_per_bridge() -> None:
    with pytest.raises(WriteRefused, match="foreign_delete_fence"):
        _fence({}).check(A)  # every bridge writable by default; deleting another app's rules is not
    with pytest.raises(WriteRefused, match="foreign_delete_fence"):
        _fence({"HUE_BRIDGE_UI_FOREIGN_DELETE_BRIDGES": B}).check(A)
    _fence({"HUE_BRIDGE_UI_FOREIGN_DELETE_BRIDGES": A}).check(A)  # named: allowed (writable by default)
    with pytest.raises(WriteRefused, match="bridge_not_writable"):
        _fence({"HUE_BRIDGE_UI_FOREIGN_DELETE_BRIDGES": A, "HUE_BRIDGE_UI_WRITABLE_BRIDGES": "none"}).check(A)
    with pytest.raises(WriteRefused, match="bridge_not_writable"):
        _fence({"HUE_BRIDGE_UI_FOREIGN_DELETE_BRIDGES": A, "HUE_BRIDGE_UI_WRITABLE_BRIDGES": B}).check(A)


def test_engine_bridge_gets_a_writer_but_no_effects_engine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The built-in `#engine` bridge serves no /auth/v1 or stream, so with both lists unset it
    gets the v1 writer and no effects set-up (open_engine would 404 on /auth/v1 and abort startup for all)."""
    from hue_bridge_ui.writer.writer import BridgeWriter

    E = "02A1B2C3D4E5F601"
    cfg = f"{A}@10.0.0.1,{E}@127.0.0.1:8443#engine"
    called: list[str] = []

    def fake_engine(writer: Any, *a: Any, **kw: Any) -> Any:
        called.append(writer.bridge_id)
        return ("v2", "eng")

    monkeypatch.setattr(BridgeWriter, "open", staticmethod(
        lambda host, bridge_id, keyfile, **kw: SimpleNamespace(bridge_id=bridge_id, allowlist=kw["allowlist"],
                                                                close=lambda: None)))
    monkeypatch.setattr("hue_bridge_ui.stream.service.open_engine", fake_engine)
    env = {"HUE_BRIDGE_UI_BRIDGES": cfg, f"HUE_BRIDGE_UI_CA_{E}": str(tmp_path / "ca.pem"),
           **{f"HUE_BRIDGE_UI_KEYFILE_{x}": str(tmp_path / x) for x in (A, E)}}
    rt = Runtime(Settings(bridges=parse_bridges(cfg), db_path=tmp_path / "c.db", journal_dir=tmp_path / "j", env=env))
    try:
        rt.open_writers(reconcile_effects=False)
        assert set(rt.writers) == {A, E}
        assert called == [A] and set(rt.effects) == {A}
    finally:
        rt.writers, rt.effects = {}, {}
        rt.close()


def test_cleanup_write_fence_defaults_to_the_configured_bridges_not_the_env() -> None:
    """The runtime passes Settings.bridges to the fence, as it does to the writer allowlist, so
    the two cannot differ when HUE_BRIDGE_UI_BRIDGES in the environment is missing or names other bridges."""
    env = {"HUE_BRIDGE_UI_FOREIGN_DELETE_BRIDGES": A}
    Fences(env=lambda: env, bridges=frozenset({A})).check(A)  # writable by default via the configured ids
    with pytest.raises(WriteRefused, match="bridge_not_writable"):
        Fences(env=lambda: env).check(A)  # no configured ids and no HUE_BRIDGE_UI_BRIDGES: nothing is writable
    with pytest.raises(WriteRefused, match="bridge_not_writable"):
        Fences(env=lambda: {**env, "HUE_BRIDGE_UI_BRIDGES": f"{B}@10.0.0.2"}, bridges=frozenset({B})).check(A)


def test_runtime_hands_the_cleanup_door_the_configured_bridges(opened: Any) -> None:
    rt = opened({})
    import hue_bridge_ui.cleanup as cl
    seen: dict[str, Any] = {}
    real = cl.Door

    class Spy(real):  # type: ignore[misc,valid-type]
        def __init__(self, *a: Any, **kw: Any) -> None:
            seen["bridges"] = kw["fences"].bridges
            raise RuntimeError("stop here")

    cl.Door = Spy  # type: ignore[misc]
    try:
        rt.cleanup()
    finally:
        cl.Door = real  # type: ignore[misc]
    assert seen["bridges"] == frozenset({A, B, C})


@pytest.fixture
def auth_fails_on_b(opened: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    """`open_engine` for B raises the BridgeError `application_id()` raises on a non-200 /auth/v1."""
    from hue_bridge_ui.bridge.client import BridgeError

    def fake_engine(writer: Any, *a: Any, **kw: Any) -> Any:
        bid = writer.bridge_id
        if bid == B:
            raise BridgeError(f"{bid}: GET /auth/v1: HTTP 503")
        return ("v2", "eng") if bid in writer.allowlist.effects and bid in writer.allowlist.writable else None

    monkeypatch.setattr("hue_bridge_ui.stream.service.open_engine", fake_engine)
    return opened


def test_default_effects_auth_failure_keeps_v1_writes_on_every_bridge(auth_fails_on_b: Any) -> None:
    """With effects on by default, a bridge whose /auth/v1 fails loses effects only;
    startup goes on and every bridge keeps its v1 writer."""
    rt = auth_fails_on_b({})
    assert set(rt.writers) == {A, B, C} and set(rt.effects) == {A, C}
    assert set(rt.effects_unavailable) == {B}


def test_listed_effects_bridge_auth_failure_still_refuses_startup(auth_fails_on_b: Any) -> None:
    from hue_bridge_ui.bridge.client import BridgeError
    with pytest.raises(BridgeError, match="auth/v1"):
        auth_fails_on_b({"HUE_BRIDGE_UI_EFFECTS_BRIDGES": f"{A},{B}"})  # the operator asked for effects there


def test_effect_debt_on_the_bridge_still_refuses_startup(auth_fails_on_b: Any, tmp_path: Path) -> None:
    """An open effect op in B's host journal needs the engine to recover it: never skipped."""
    from hue_bridge_ui.bridge.client import BridgeError
    from hue_bridge_ui.stream.journal import HOST_OPS_FILE, HostJournal, HostKind
    (tmp_path / "j" / B).mkdir(parents=True)
    j = HostJournal(tmp_path / "j" / B / HOST_OPS_FILE)
    j.append(HostKind.effect_intent, {"op_id": "op1", "bridge_id": B})
    j.close()
    with pytest.raises(BridgeError, match="auth/v1"):
        auth_fails_on_b({})
