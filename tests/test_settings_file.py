"""The data folder's settings file ($HUE_BRIDGE_UI_HOME/settings.json): environment only (as before the file existed),
file only (the add-on), both (the environment wins, key by key), and a malformed file refusing startup with one line
that names the key and echoes no value. Fixtures only: no bridge is contacted."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from hue_bridge_ui import config
from hue_bridge_ui.config import ConfigError, load, owner
from hue_bridge_ui.runtime import main as hue_bridge_ui_main
from hue_bridge_ui.writer.allowlist import Allowlist

A, B = "001788FFFE00C0DE", "001788FFFE00BEEF"  # invented
FILE = {
    "HUE_BRIDGE_UI_BRIDGES": f"{A}@192.0.2.10,{B}@192.0.2.11",
    f"HUE_BRIDGE_UI_KEYFILE_{A}": "/data/keys/a.key",
    f"HUE_BRIDGE_UI_KEYFILE_{B}": "/data/keys/b.key",
    "HUE_BRIDGE_UI_SECRET_FILE": "/data/frontdoor.secret",
    "HUE_BRIDGE_UI_OWNER": "fileowner",
    "HUE_BRIDGE_UI_WRITABLE_BRIDGES": A,
    "HUE_BRIDGE_UI_EFFECTS_BRIDGES": "none",
}


def _home(tmp_path: Path, settings: object) -> dict[str, str]:
    (tmp_path / "settings.json").write_text(settings if isinstance(settings, str) else json.dumps(settings))
    return {"HUE_BRIDGE_UI_HOME": str(tmp_path)}


def test_env_only_is_unchanged_and_no_home_reads_no_file(tmp_path: Path) -> None:
    env = {"HUE_BRIDGE_UI_BRIDGES": f"{A}@192.0.2.10", "HUE_BRIDGE_UI_OWNER": "envowner"}
    (tmp_path / "settings.json").write_text(json.dumps(FILE))  # present, but HUE_BRIDGE_UI_HOME is not set
    s = load(env)
    assert [b.bridge_id for b in s.bridges] == [A] and dict(s.env) == env
    assert owner(s.env) == "envowner" and s.secret_file is None


def test_file_only_supplies_bridges_key_files_owner_and_fences(tmp_path: Path) -> None:
    s = load(_home(tmp_path, FILE))
    assert [b.bridge_id for b in s.bridges] == [A, B]
    assert s.secret_file == Path("/data/frontdoor.secret")
    assert s.env[f"HUE_BRIDGE_UI_KEYFILE_{B}"] == "/data/keys/b.key"
    assert owner(s.env) == "fileowner" and s.principals == frozenset({"fileowner"})
    allow = Allowlist.from_env(s.env, [b.bridge_id for b in s.bridges])
    assert allow.writable == {A} and allow.effects == frozenset()


def test_env_wins_key_by_key_over_the_file(tmp_path: Path) -> None:
    env = {**_home(tmp_path, FILE), "HUE_BRIDGE_UI_BRIDGES": f"{B}@192.0.2.99", "HUE_BRIDGE_UI_OWNER": "envowner",
           "HUE_BRIDGE_UI_WRITABLE_BRIDGES": "none"}
    s = load(env)
    assert [(b.bridge_id, b.host) for b in s.bridges] == [(B, "192.0.2.99")]
    assert owner(s.env) == "envowner" and s.env["HUE_BRIDGE_UI_WRITABLE_BRIDGES"] == "none"
    assert s.env[f"HUE_BRIDGE_UI_KEYFILE_{A}"] == "/data/keys/a.key"  # a key the environment does not set: the file's


def test_process_load_lets_live_readers_see_the_file_and_env_still_wins(tmp_path: Path,
                                                                        monkeypatch: pytest.MonkeyPatch) -> None:
    """`owner()` re-reads os.environ on every call: loading from the process puts the file's values there, below
    anything already set, as Compose's sourcing of hue_bridge_ui.env does."""
    for k in list(os.environ):
        if k.startswith("HUE_BRIDGE_UI_"):
            monkeypatch.delenv(k)
    monkeypatch.setenv("HUE_BRIDGE_UI_HOME", str(tmp_path))
    monkeypatch.setenv("HUE_BRIDGE_UI_WRITABLE_BRIDGES", B)
    _home(tmp_path, FILE)
    before = dict(os.environ)
    try:
        s = load()
        assert owner() == "fileowner" and os.environ[f"HUE_BRIDGE_UI_KEYFILE_{A}"] == "/data/keys/a.key"
        assert os.environ["HUE_BRIDGE_UI_WRITABLE_BRIDGES"] == B and s.live_env()["HUE_BRIDGE_UI_WRITABLE_BRIDGES"] == B
    finally:  # what load() added to the process environment goes, so no later test sees it
        os.environ.clear()
        os.environ.update(before)


@pytest.mark.parametrize("content, says", [
    ("{not json", "not valid JSON (line 1 column 2)"),
    ("[]", "not a JSON object"),
    ({**FILE, "HUE_BRIDGE_UI_API_PIN": "s3cr3t-value"}, "'HUE_BRIDGE_UI_API_PIN' is not a setting this file may hold"),
    ({**FILE, "HUE_BRIDGE_UI_OWNER": 7}, "HUE_BRIDGE_UI_OWNER: must be a string"),
    ({**FILE, "HUE_BRIDGE_UI_OWNER": " "}, "HUE_BRIDGE_UI_OWNER: empty"),
    ({**FILE, "HUE_BRIDGE_UI_BRIDGES": "192.0.2.10"}, "HUE_BRIDGE_UI_BRIDGES entry"),
    ({**FILE, "HUE_BRIDGE_UI_WRITABLE_BRIDGES": "001788FFFE00C0DX"}, "HUE_BRIDGE_UI_WRITABLE_BRIDGES:"),
    ({**FILE, "HUE_BRIDGE_UI_KEYFILE_lower": "/k"}, "'HUE_BRIDGE_UI_KEYFILE_lower' is not a setting"),
    ({**FILE, f"HUE_BRIDGE_UI_KEYFILE_{A}": "/data/keys/a.key\x00s3cr3t-value"},
     f"HUE_BRIDGE_UI_KEYFILE_{A}: holds a NUL character"),
])
def test_a_malformed_file_refuses_naming_the_key(tmp_path: Path, content: object, says: str) -> None:
    with pytest.raises(ConfigError) as ei:
        load(_home(tmp_path, content))
    msg = str(ei.value)
    assert says in msg and str(tmp_path / "settings.json") in msg and "\n" not in msg
    assert "s3cr3t-value" not in msg


def test_a_malformed_file_refuses_startup_with_one_line(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                        capfd: pytest.CaptureFixture[str]) -> None:
    for k in list(os.environ):
        if k.startswith("HUE_BRIDGE_UI_"):
            monkeypatch.delenv(k)
    _home(tmp_path, {**FILE, "HUE_BRIDGE_UI_EFFECTS_BRIDGES": "nope"})
    monkeypatch.setenv("HUE_BRIDGE_UI_HOME", str(tmp_path))
    assert hue_bridge_ui_main(["serve"]) == 2
    out, err = capfd.readouterr()
    lines = (out + err).splitlines()
    assert len(lines) == 1 and "CRITICAL" in lines[0] and "refusing to start" in lines[0], lines
    assert f"{tmp_path / 'settings.json'}: HUE_BRIDGE_UI_EFFECTS_BRIDGES" in lines[0]


def test_a_nul_in_a_value_refuses_startup_with_one_line_naming_the_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                                       capfd: pytest.CaptureFixture[str]) -> None:
    """The environment cannot hold a NUL (os.environ raises ValueError): the loader refuses first, naming the key."""
    for k in list(os.environ):
        if k.startswith("HUE_BRIDGE_UI_"):
            monkeypatch.delenv(k)
    _home(tmp_path, {**FILE, "HUE_BRIDGE_UI_OWNER": "file\x00owner"})
    monkeypatch.setenv("HUE_BRIDGE_UI_HOME", str(tmp_path))
    assert hue_bridge_ui_main(["serve"]) == 2
    out, err = capfd.readouterr()
    lines = (out + err).splitlines()
    assert len(lines) == 1 and "refusing to start" in lines[0] and "ValueError" not in lines[0], lines
    assert lines[0].endswith(f"{tmp_path / 'settings.json'}: HUE_BRIDGE_UI_OWNER: holds a NUL character, which a setting cannot")


def test_file_keys_are_what_setup_writes_plus_owner_and_fences() -> None:
    assert config.is_file_key(f"HUE_BRIDGE_UI_CLIENTKEYFILE_{A}") and config.is_file_key("HUE_BRIDGE_UI_OWNER")
    assert not config.is_file_key("HUE_BRIDGE_UI_HOME") and not config.is_file_key("HUE_BRIDGE_UI_FOREIGN_DELETE_BRIDGES")


def test_pin_uses_the_db_settings_json_names(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                             capsys: pytest.CaptureFixture[str]) -> None:
    """`pin` opens the DB `serve` opens: settings.json's when the environment sets none; the environment's wins."""
    house, envdb = tmp_path / "house.db", tmp_path / "env.db"
    (tmp_path / "settings.json").write_text(json.dumps({"HUE_BRIDGE_UI_DB": str(house)}))
    monkeypatch.setenv("HUE_BRIDGE_UI_HOME", str(tmp_path))
    monkeypatch.delenv("HUE_BRIDGE_UI_DB", raising=False)
    monkeypatch.setattr(config.Settings, "db_path", tmp_path / "state.db")
    assert hue_bridge_ui_main(["pin", "add", f"{A}/1"]) == 0
    assert house.exists() and not (tmp_path / "state.db").exists()
    capsys.readouterr()
    assert hue_bridge_ui_main(["pin", "ls"]) == 0 and capsys.readouterr().out == f"{A}/1\n"
    monkeypatch.setenv("HUE_BRIDGE_UI_DB", str(envdb))
    assert hue_bridge_ui_main(["pin", "ls"]) == 0 and capsys.readouterr().out == ""
    assert envdb.exists()


def test_pin_refuses_a_malformed_settings_json(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                               capsys: pytest.CaptureFixture[str]) -> None:
    (tmp_path / "settings.json").write_text('{"HUE_BRIDGE_UI_DB": 1}')
    monkeypatch.setenv("HUE_BRIDGE_UI_HOME", str(tmp_path))
    assert hue_bridge_ui_main(["pin", "ls"]) == 2
    assert "HUE_BRIDGE_UI_DB" in capsys.readouterr().err
