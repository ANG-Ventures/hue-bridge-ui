"""The official Hue app's switch setup against the engine's v2 adapter (Hue migration).

The app is NOT run here. These are request tests: the requests are the ones the app makes to program an accessory
(the clean-room report of app 6.3.1 section 3, and the real-bridge readback of `behavior_instance` on the Hue
Accessories script in tests/fixtures/house-a/*/v2_all.json), sent to `hue_bridge_ui.engine.api` in process and
over TLS, against the fake Z2M bench (`tests/engine/fake_z2m.py`). A press is a Z2M frame, an effect is a `/set`
frame on the lamp. Real-app acceptance and the physical press stay pending on the shared isolated bench.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from hue_bridge_ui.bridge.client import ReadOnlyBridgeClient
from hue_bridge_ui.engine import api, v2
from tests.engine.conftest import ENGINE_ID, Rig, make_rig
from tests.engine.fake_z2m import DIMMER, LIGHT8
from tests.fakebridge import make_pki

APP = "hue_android_app#officialapp1"
UNRELATED = "0x0017880108aaaa01"  # the bench's second lamp: in no room the switch controls


def _link(r: Rig) -> str:
    r.e.open_link(30)
    _, out, _ = api.handle(r.e, "POST", "/api", {"devicetype": APP, "generateclientkey": True})
    return str(out[0]["success"]["username"])


def _v2(r: Rig, key: str | None, method: str, path: str, body: Any = None) -> tuple[int, Any]:
    code, out, _ = v2.handle_v2(r.e, method, path, key, body)
    r.settle()
    return code, out


def _get(r: Rig, key: str, rtype: str) -> list[dict[str, Any]]:
    code, out = _v2(r, key, "GET", f"/clip/v2/resource/{rtype}")
    assert code == 200 and out["errors"] == [], out
    return list(out["data"])


def _sets(r: Rig, ieee: str) -> list[Any]:
    return [b for d, t, b in r.zb.frames if d == "in" and t == f"zigbee2mqtt/{ieee}/set"]


def _scene(r: Rig, name: str, bri: int) -> str:
    out = r.write("POST", "/scenes", {"name": name, "type": "GroupScene", "group": "82",
                                       "lightstates": {"8": {"on": True, "bri": bri}}})
    return str(out[0]["success"]["id"])


def _press(r: Rig, action: str) -> list[Any]:
    n, m = len(_sets(r, LIGHT8)), len(_sets(r, UNRELATED))
    btn = action.split("_")[0]
    if action.endswith("_hold"):
        r.zb.press(DIMMER, f"{btn}_press")
        r.zb.press(DIMMER, f"{btn}_hold")
    else:
        r.zb.press(DIMMER, f"{btn}_press")
        r.zb.press(DIMMER, f"{btn}_press_release")
    r.settle(1)
    assert _sets(r, UNRELATED)[m:] == [], "the unrelated lamp never gets a frame"
    return _sets(r, LIGHT8)[n:]


def _ids(r: Rig, key: str) -> dict[str, Any]:
    dev = next(d for d in _get(r, key, "device") if d["product_data"]["model_id"] == "RWL022")
    btns = {b["metadata"]["control_id"]: b["id"] for b in _get(r, key, "button") if b["owner"]["rid"] == dev["id"]}
    room = next(x for x in _get(r, key, "room") if x["id_v1"] == "/groups/82")
    scenes = {s["metadata"]["name"]: s["id"] for s in _get(r, key, "scene")}
    return {"dev": dev["id"], "btn": btns, "room": room["id"], "scenes": scenes}


def _config(ids: dict[str, Any], *, on: dict[str, Any]) -> dict[str, Any]:
    where = [{"group": {"rid": ids["room"], "rtype": "room"}}]
    return {"device": {"rid": ids["dev"], "rtype": "device"}, "model_id": "RWL022", "buttons": {
        ids["btn"][1]: {"on_short_release": on, "where": where},
        ids["btn"][2]: {"on_repeat": {"action": "dim_up"}, "where": where},
        ids["btn"][3]: {"on_repeat": {"action": "dim_down"}, "where": where},
        ids["btn"][4]: {"on_short_release": {"action": "all_off"}, "where": where}}}


def _slots(ids: dict[str, Any], with_off: bool) -> dict[str, Any]:
    return {"time_based_extended": {"with_off": {"enabled": with_off}, "slots": [
        {"start_time": {"hour": 7, "minute": 0},
         "actions": [{"action": {"recall": {"rid": ids["scenes"]["Day"], "rtype": "scene"}}}]},
        {"start_time": {"hour": 20, "minute": 0},
         "actions": [{"action": {"recall": {"rid": ids["scenes"]["Night"], "rtype": "scene"}}}]}]}}


# ------------------------------------------------------------------ read surface
def test_unknown_key_is_403_and_the_app_key_reads_the_setup_surface(tmp_path: Path) -> None:
    r = make_rig(tmp_path / "e")
    try:
        assert _v2(r, None, "GET", "/clip/v2/resource")[0] == 403
        assert _v2(r, "0" * 40, "GET", "/clip/v2/resource/device")[0] == 403
        key = _link(r)
        types = {x["type"] for x in _v2(r, key, "GET", "/clip/v2/resource")[1]["data"]}
        assert {"bridge", "device", "light", "button", "device_power", "room", "grouped_light",
                "behavior_script", "behavior_instance"} - types == {"behavior_instance"}, types  # none yet
        dev = next(d for d in _get(r, key, "device") if d["product_data"]["model_id"] == "RWL022")
        assert [s["rtype"] for s in dev["services"]] == ["button"] * 4 + ["device_power"]
        assert sorted(b["metadata"]["control_id"] for b in _get(r, key, "button")) == [1, 2, 3, 4]
        assert [s["id"] for s in _get(r, key, "behavior_script")] == [v2.SCRIPT_ACCESSORIES]
        assert _get(r, key, "bridge")[0]["bridge_id"] == ENGINE_ID.lower()
        # ids are stable across a restart (uuid5 of bridge id + v1 address)
        before = sorted(x["id"] for x in _v2(r, key, "GET", "/clip/v2/resource")[1]["data"])
        r.e.store.close()
        r = make_rig(tmp_path / "e")
        assert sorted(x["id"] for x in _v2(r, key, "GET", "/clip/v2/resource")[1]["data"]) == before
    finally:
        r.e.store.close()


# ------------------------------------------------------------------ the app's switch setup, end to end
def test_dimmer_setup_press_edit_restart_reopen_delete(tmp_path: Path) -> None:
    sd = tmp_path / "e"
    r = make_rig(sd)
    key = _link(r)
    day, night = _scene(r, "Day", 200), _scene(r, "Night", 30)
    ids = _ids(r, key)
    rules0 = set(r.e.res["rules"])

    code, out = _v2(r, key, "POST", "/clip/v2/resource/behavior_instance", {
        "type": "behavior_instance", "script_id": v2.SCRIPT_ACCESSORIES, "enabled": True,
        "metadata": {"name": "Sam's Room Dimmer"}, "configuration": _config(ids, on=_slots(ids, with_off=True))})
    assert code == 200 and out["errors"] == [], out
    iid = out["data"][0]["rid"]
    inst = _get(r, key, "behavior_instance")
    assert [i["id"] for i in inst] == [iid] and inst[0]["enabled"] and inst[0]["status"] == "running"
    assert set(r.e.res["rules"]) > rules0, "compiled into engine rules: one executor"

    # 12:00 local is in the 07:00 slot: on -> Day; on again (room on, with_off) -> off
    s = _press(r, "on")
    assert s and s[-1].get("state") == "ON" and s[-1].get("brightness") == 200, s
    s = _press(r, "on")
    assert s and all(f.get("state") == "OFF" for f in s), s  # a toggle: no recall frame on the way
    s = _press(r, "on")
    assert s and all(f.get("state") != "OFF" for f in s) and s[-1].get("brightness") == 200, s
    s = _press(r, "up_hold")  # bri_inc +DIM_STEP on the room: the engine publishes the resulting level
    assert s and s[-1].get("brightness") == 200 + v2.DIM_STEP, s
    s = _press(r, "down_hold")
    assert s and s[-1].get("brightness") == 200, s
    s = _press(r, "off")
    assert s and s[-1].get("state") == "OFF", s

    # the press is visible to the app as a button event
    _, evs = v2.button_events(r.e, v2.button_events(r.e, None)[0])
    assert evs == []
    cur, _ = v2.button_events(r.e, None)
    r.zb.press(DIMMER, "on_press")
    r.zb.press(DIMMER, "on_press_release")
    r.settle(1)
    _, evs = v2.button_events(r.e, cur)
    assert [x["data"][0]["button"]["last_event"] for x in evs] == ["initial_press", "short_release"]
    assert evs[-1]["data"][0]["id"] == ids["btn"][1]
    _press(r, "off")

    # edit in the app: on now recalls Night at any time, no toggle
    code, out = _v2(r, key, "PUT", f"/clip/v2/resource/behavior_instance/{iid}", {"configuration": _config(
        ids, on={"recall_single": [{"action": {"recall": {"rid": ids["scenes"]["Night"], "rtype": "scene"}}}]})})
    assert code == 200, out
    s = _press(r, "on")
    assert s and s[-1].get("brightness") == 30, s
    r.e.store.close()

    # engine restart; the app reopens (full read) and the user presses again
    r = make_rig(sd)
    inst = _get(r, key, "behavior_instance")
    assert [i["id"] for i in inst] == [iid]
    on = inst[0]["configuration"]["buttons"][ids["btn"][1]]["on_short_release"]
    assert on["recall_single"][0]["action"]["recall"]["rid"] == ids["scenes"]["Night"]
    _press(r, "off")
    s = _press(r, "on")
    assert s and s[-1].get("brightness") == 30, s

    # disable, then delete in the app: a press does nothing; no rule is left behind
    assert _v2(r, key, "PUT", f"/clip/v2/resource/behavior_instance/{iid}", {"enabled": False})[0] == 200
    _press(r, "off")
    assert _press(r, "on") == []
    assert _v2(r, key, "DELETE", f"/clip/v2/resource/behavior_instance/{iid}")[0] == 200
    assert _get(r, key, "behavior_instance") == []
    assert set(r.e.res["rules"]) == rules0
    assert _press(r, "on") == []
    assert {day, night} <= set(r.e.res["scenes"])
    r.e.store.close()


# ------------------------------------------------------------------ refusals: precise, and nothing written
@pytest.mark.parametrize("on,needle", [
    ({"scene_cycle_extended": {"slots": [], "with_off": {"enabled": False}}}, "scene_cycle_extended is not supported"),
    ({"action": "toggle_magic"}, "is not supported by the Hue Bridge UI engine"),
    ({"recall_single": [{"action": {"recall": {"rid": "00000000-0000-0000-0000-000000000000", "rtype": "scene"}}}]},
     "names no scene"),
])
def test_unsupported_configuration_is_400_and_writes_nothing(rig: Rig, on: dict[str, Any], needle: str) -> None:
    key = _link(rig)
    _scene(rig, "Day", 200)
    _scene(rig, "Night", 30)
    ids = _ids(rig, key)
    rules0 = dict(rig.e.res["rules"])
    code, out = _v2(rig, key, "POST", "/clip/v2/resource/behavior_instance", {
        "script_id": v2.SCRIPT_ACCESSORIES, "enabled": True, "configuration": _config(ids, on=on)})
    assert code == 400 and needle in out["errors"][0]["description"], out
    assert rig.e.res["rules"] == rules0 and _get(rig, key, "behavior_instance") == []


def test_prism_round1_refusals_and_last_event_without_a_stream(rig: Rig) -> None:
    key = _link(rig)
    _scene(rig, "Day", 200)
    _scene(rig, "Night", 30)
    ids = _ids(rig, key)
    base = {"script_id": v2.SCRIPT_ACCESSORIES, "configuration": _config(ids, on={"action": "all_off"})}
    code, out = _v2(rig, key, "POST", "/clip/v2/resource/behavior_instance", {**base, "metadata": 1})
    assert code == 400 and "metadata must be an object" in out["errors"][0]["description"], out
    assert _get(rig, key, "behavior_script") and _get(rig, key, "behavior_instance") == []
    cfg = _config(ids, on={"action": "all_off"})
    btn2 = cfg["buttons"][ids["btn"][2]]
    for bad in ({**btn2, "on_long_press": {"action": "all_off"}}, {"on_long_press": {"action": "dim_up"}},
                {"on_long_press": _slots(ids, with_off=True)}):
        cfg["buttons"][ids["btn"][2]] = bad
        code, out = _v2(rig, key, "POST", "/clip/v2/resource/behavior_instance", {**base, "configuration": cfg})
        assert code == 400 and "on_long_press" in out["errors"][0]["description"], out
    # no eventstream subscriber at all: a GET still shows the last edge, from the switch's own state
    rig.zb.press(DIMMER, "on_press")
    rig.zb.press(DIMMER, "on_press_release")
    rig.settle(1)
    b1 = next(b for b in _get(rig, key, "button") if b["id"] == ids["btn"][1])
    assert b1["button"]["last_event"] == "short_release", b1
    assert all(b["button"] == {} for b in _get(rig, key, "button") if b["id"] != ids["btn"][1])


def test_other_scripts_and_resource_creation_are_refused(rig: Rig) -> None:
    key = _link(rig)
    code, out = _v2(rig, key, "POST", "/clip/v2/resource/behavior_instance",
                    {"script_id": "7238c707-8693-4f19-9095-ccdc1444d228", "configuration": {}})
    assert code == 400 and "runs only" in out["errors"][0]["description"], out
    for rtype in ("room", "zone", "scene", "light"):
        code, out = _v2(rig, key, "POST", f"/clip/v2/resource/{rtype}", {"metadata": {"name": "x"}})
        assert code == 405, (rtype, out)


def test_another_key_cannot_edit_the_apps_instance(rig: Rig) -> None:
    key = _link(rig)
    other = _link(rig)
    _scene(rig, "Day", 200)
    _scene(rig, "Night", 30)
    ids = _ids(rig, key)
    _, out = _v2(rig, key, "POST", "/clip/v2/resource/behavior_instance", {
        "script_id": v2.SCRIPT_ACCESSORIES, "configuration": _config(ids, on={"action": "all_off"})})
    iid = out["data"][0]["rid"]
    assert _v2(rig, other, "DELETE", f"/clip/v2/resource/behavior_instance/{iid}")[0] == 403
    assert _v2(rig, other, "PUT", f"/clip/v2/resource/behavior_instance/{iid}", {"enabled": False})[0] == 403


# ------------------------------------------------------------------ over TLS, as a phone talks to it
def test_v2_and_eventstream_over_tls(tmp_path: Path) -> None:
    """Hue Bridge UI's own read-only bridge client (the v2 GET and the SSE consumer it uses on real bridges) against the
    engine's HTTPS listener: the pinned leaf, the key header, and a real button edge on the stream."""
    r = make_rig(tmp_path / "e")
    pki = make_pki(tmp_path / "pki", ENGINE_ID)
    key = _link(r)
    (tmp_path / "app.key").write_text(key + "\n")
    try:
        with api.serve(r.e, pki.leaf_cert, pki.leaf_key) as port:
            c = ReadOnlyBridgeClient("127.0.0.1", ENGINE_ID, tmp_path / "app.key", ca_path=pki.ca, port=port)
            assert [x["type"] for x in c.get_v2("behavior_script")] == ["behavior_script"]
            assert sorted(x["metadata"]["control_id"] for x in c.get_v2("button")) == [1, 2, 3, 4]
            with c.eventstream(read_timeout=5, first_line_timeout=5) as lines:
                assert next(lines).startswith(": hi")
                r.zb.press(DIMMER, "off_press")
                r.zb.press(DIMMER, "off_press_release")
                r.settle(1)
                data = json.loads(next(x for x in lines if x.startswith("data: "))[6:])
            assert data[0]["data"][0]["type"] == "button"
            assert data[0]["data"][0]["button"]["last_event"] in ("initial_press", "short_release")
            c.close()
    finally:
        r.e.store.close()


def test_dropped_eventstream_clients_free_their_handler_threads(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """N clients open the stream over TLS, read `: hi`, close. With no button event at all, every handler thread they
    took ends (before the keepalive, all N stayed until the SECOND button event). A client that stays connected gets
    the keepalive `: hi` repeats."""
    import threading
    import time

    n, ka = 50, 0.5
    monkeypatch.setattr(api, "STREAM_KEEPALIVE_S", ka)
    r = make_rig(tmp_path / "e")
    pki = make_pki(tmp_path / "pki", ENGINE_ID)
    (tmp_path / "app.key").write_text(_link(r) + "\n")

    def handlers() -> set[threading.Thread]:
        return {t for t in threading.enumerate() if "process_request_thread" in t.name}

    try:
        with api.serve(r.e, pki.leaf_cert, pki.leaf_key) as port:
            c = ReadOnlyBridgeClient("127.0.0.1", ENGINE_ID, tmp_path / "app.key", ca_path=pki.ca, port=port)
            before = handlers()
            dropped: set[threading.Thread] = set()
            for _ in range(n):
                with c.eventstream(read_timeout=10, first_line_timeout=10) as lines:
                    assert next(lines).startswith(": hi")
                    dropped |= handlers() - before  # taken per client: an early one may end while later ones connect
                # leaving the block closes the unfinished response, and with it the connection; no event follows
            assert len(dropped) == n  # each held a handler thread when it left
            # detection is ~2 keepalives (1 s); the cap is 60x that, for a loaded CI box
            deadline = time.monotonic() + 60
            while any(t.is_alive() for t in dropped) and time.monotonic() < deadline:
                time.sleep(0.1)
            assert not [t for t in dropped if t.is_alive()]

            with c.eventstream(read_timeout=10, first_line_timeout=10) as lines:  # a client that stays
                seen = [next(lines) for _ in range(5)]  # `: hi`, blank, `: hi`, blank, `: hi` with no event between
            assert [x for x in seen if x] == [": hi"] * 3, seen
            c.close()
    finally:
        r.e.store.close()
