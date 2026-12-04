"""Persistence: the engine's store is primary for engine resources."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from hue_bridge_ui.engine import api
from hue_bridge_ui.engine.store import StoreRefused
from tests.engine.conftest import make_rig
from tests.engine.fake_z2m import DIMMER

_MEM = {"type": "CLIPGenericStatus", "modelid": "m", "manufacturername": "m", "swversion": "1"}


def _populate(sd: Path) -> dict[str, object]:
    r = make_rig(sd)
    sid = r.write("POST", "/sensors", {"name": "m", "uniqueid": "m", "state": {"status": 0}, **_MEM})[0]["success"]["id"]
    sw = r.e.store.meta["sensormap"][f"{DIMMER}/switch"]
    r.write("POST", "/rules", {"name": "arm", "conditions": [
        {"address": f"/sensors/{sw}/state/buttonevent", "operator": "eq", "value": "1002"},
        {"address": f"/sensors/{sw}/state/lastupdated", "operator": "dx"}],
        "actions": [{"address": f"/sensors/{sid}/state", "method": "PUT", "body": {"status": 1}}]})
    r.write("POST", "/rules", {"name": "later", "conditions": [
        {"address": f"/sensors/{sid}/state/status", "operator": "eq", "value": "1"},
        {"address": f"/sensors/{sid}/state/lastupdated", "operator": "ddx", "value": "PT00:01:00"}],
        "actions": [{"address": "/groups/82/action", "method": "PUT", "body": {"on": False}}]})
    r.write("POST", "/scenes", {"name": "s", "lights": ["8"], "type": "LightScene",
                                "lightstates": {"8": {"on": True, "bri": 9}}})
    r.write("POST", "/resourcelinks", {"name": "b", "classid": 1, "links": ["/rules/1"]})
    r.zb.press(DIMMER, "on_press_release")  # arms the 60 s countdown
    r.settle(1)
    snap = {"res": json.loads(json.dumps({c: v for c, v in r.e.res.items()})), "meta": dict(r.e.store.meta),
            "head": r.e.store.head}
    r.e.store.backup(sd.parent / "backup" / "engine.db")
    r.write("POST", "/rules", {"name": "after-backup", "conditions": [], "actions": []})
    snap["res2"] = json.loads(json.dumps(r.e.res))
    snap["meta2"] = json.loads(json.dumps(r.e.store.meta))
    r.e.store.close()
    return snap


def _released(sd: Path) -> None:
    """A refused open let go of the engine journal's flock: a fresh writer can take it."""
    from hue_bridge_ui.core.journal import Journal
    Journal(sd / "engine-journal" / "journal.jsonl", lock=True).close()  # JournalLocked if it were still held


def test_drop_db_restore_backup_roll_forward(tmp_path: Path) -> None:
    sd = tmp_path / "e"
    snap = _populate(sd)
    (sd / "engine.db").unlink()
    for x in sd.glob("engine.db-*"):
        x.unlink()
    shutil.copy(tmp_path / "backup" / "engine.db", sd / "engine.db")
    r = make_rig(sd, connect=False)
    try:
        assert json.loads(json.dumps(r.e.res)) == snap["res2"]
        assert {k: r.e.store.meta[k] for k in ("changed_at", "held")} == \
            {k: snap["meta2"][k] for k in ("changed_at", "held")}  # type: ignore[index]
        assert r.e.changed_at, "journaled sensor change times survive"
    finally:
        r.e.store.close()


def test_tampered_journal_refuses_to_start(tmp_path: Path) -> None:
    sd = tmp_path / "e"
    _populate(sd)
    j = sd / "engine-journal" / "journal.jsonl"
    lines = j.read_text().splitlines()
    rec = json.loads(lines[3])
    rec["payload"]["ops"][0]["k" if "k" in rec["payload"]["ops"][0] else "id"] = "999"
    lines[3] = json.dumps(rec, sort_keys=True, separators=(",", ":"))
    j.write_text("\n".join(lines) + "\n")
    with pytest.raises(StoreRefused):
        make_rig(sd, connect=False)


def test_journal_behind_recorded_head_refuses(tmp_path: Path) -> None:
    sd = tmp_path / "e"
    _populate(sd)
    (sd / "backup-head.json").write_text(json.dumps({"seq": 10_000, "hash": "f" * 64}))
    with pytest.raises(StoreRefused, match="behind"):
        make_rig(sd, connect=False)
    _released(sd)


def test_journal_head_control_opens(tmp_path: Path) -> None:
    sd = tmp_path / "e"
    _populate(sd)  # backup-head.json is at the backup's head, behind the live journal: fine
    r = make_rig(sd, connect=False)
    r.e.store.close()


def test_keys_file_lost(tmp_path: Path) -> None:
    sd = tmp_path / "e"
    snap = _populate(sd)
    old = json.loads((sd / "engine-keys.json").read_text())
    web_user = next(v["username"] for v in old.values() if v["devicetype"] == "hue_bridge_ui#web")
    (sd / "engine-keys.json").unlink()
    r = make_rig(sd, connect=False)
    try:
        out = api.handle(r.e, "GET", f"/api/{web_user}/rules", None)[1]
        assert out[0]["error"]["type"] == 1  # every old key is unknown
        assert sorted(r.e.res["rules"]) == sorted(snap["res2"]["rules"])  # type: ignore[index]
        rules = api.handle(r.e, "GET", f"/api/{r.web_user}/rules", None)[1]
        assert all(v["owner"].startswith("opaque:") for v in rules.values())  # unknown owners: Hue Bridge UI -> foreign
    finally:
        r.e.store.close()


def test_usernames_never_at_rest_outside_the_keys_file(tmp_path: Path) -> None:
    sd = tmp_path / "e"
    _populate(sd)
    users = [v["username"] for v in json.loads((sd / "engine-keys.json").read_text()).values()]
    assert oct((sd / "engine-keys.json").stat().st_mode & 0o777) == "0o600"
    for p in sd.rglob("*"):
        if p.is_file() and p.name != "engine-keys.json":
            data = p.read_bytes()
            for u in users:
                assert u.encode() not in data, p



# ------------------------------------------------------------------ store refusals
def test_aborted_transaction_leaves_no_trace_in_memory(tmp_path: Path) -> None:
    """A txn that raises reverts the model (durable and in-memory)."""
    for sd in (tmp_path / "e", None):
        r = make_rig(sd, connect=False)
        try:
            before = json.loads(json.dumps({"res": r.e.res, "meta": r.e.store.meta}))
            with pytest.raises(TypeError):
                r.e._groups([{"id": 1, "members": []}, {"id": 2, "members": 1}])
            assert json.loads(json.dumps({"res": r.e.res, "meta": r.e.store.meta})) == before, sd
        finally:
            r.e.store.close()


def test_db_ahead_of_a_truncated_journal_refuses(tmp_path: Path) -> None:
    """Engine.db's head must be a record in the journal."""
    sd = tmp_path / "e"
    r = make_rig(sd, connect=False)
    for i in range(2):
        r.write("POST", "/rules", {"name": f"r{i}", "conditions": [], "actions": []})
    r.e.store.close()
    j = sd / "engine-journal" / "journal.jsonl"
    lines = j.read_bytes().splitlines(keepends=True)
    j.write_bytes(b"".join(lines[:1]))
    with pytest.raises(StoreRefused, match="not in the journal"):
        make_rig(sd, connect=False)
    _released(sd)


def test_disabled_sensor_value_survives_restart_without_rules(tmp_path: Path) -> None:
    """`held` is journaled even when no rule names the sensor."""
    sd = tmp_path / "e"
    r = make_rig(sd)
    sid = r.write("POST", "/sensors", {"name": "m", "uniqueid": "m", "state": {"status": 7}, **_MEM})[0]["success"]["id"]
    r.write("PUT", f"/sensors/{sid}/config", {"on": False})
    r.e.store.close()
    r = make_rig(sd)
    try:
        r.write("PUT", f"/sensors/{sid}/config", {"on": True})
        assert r.e.res["sensors"][sid]["state"]["status"] == 7
    finally:
        r.e.store.close()


# ------------------------------------------------------------------ store recovery
def test_bad_groups_payload_is_not_replayed_after_rollback(tmp_path: Path) -> None:
    """A bridge/groups payload whose transaction raised is not cached; the next devices pass works."""
    from tests.engine.fake_z2m import DEFAULT_DEVICES
    r = make_rig(tmp_path / "e", connect=False)
    try:
        with pytest.raises(TypeError):
            r.e._groups([{"id": 1, "members": 1}])
        r.e._devices(DEFAULT_DEVICES)  # raised TypeError when the poisoned payload was replayed
        assert "8" in r.e.res["lights"]
    finally:
        r.e.store.close()


def test_in_memory_held_value_survives_an_aborted_transaction() -> None:
    """The in-memory store commits `held` too, so an abort does not wipe it."""
    r = make_rig(None)
    sid = r.write("POST", "/sensors", {"name": "m", "uniqueid": "m", "state": {"status": 7}, **_MEM})[0]["success"]["id"]
    r.write("PUT", f"/sensors/{sid}/config", {"on": False})
    with pytest.raises(TypeError):
        r.e._groups([{"id": 1, "members": 1}])
    r.write("PUT", f"/sensors/{sid}/config", {"on": True})
    assert r.e.res["sensors"][sid]["state"]["status"] == 7
