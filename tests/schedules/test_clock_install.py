"""Offline: a clock automation installs as clock sensor + schedule + rule, fires on the sim
clock, and uninstalls leaving the bridge byte-equal."""

from __future__ import annotations

import json
from typing import Any

import pytest

from hue_bridge_ui.backend import CompileError
from hue_bridge_ui.core.address import Class
from hue_bridge_ui.core.receipts import OpKind, OpOutcome
from hue_bridge_ui.model.automation import At, Automation, Behavior, Every, On, SetGroup
from hue_bridge_ui.writer.errors import WriteFailed
from tests.schedules.conftest import SRig


def _structure(r: SRig) -> dict[str, Any]:
    out: dict[str, Any] = json.loads(json.dumps({k: r.rb.dump[k] for k in ("rules", "sensors", "schedules",
                                                                                  "resourcelinks")}))
    return out


def _auto(trigger: Any, aid: str = "s1") -> Automation:
    return Automation(aid, f"S {aid}", (Behavior(trigger, (SetGroup("82", on=True, bri=150, transitiontime=0),)),))


def test_install_fire_uninstall_byte_equal(srig: SRig) -> None:
    before = _structure(srig)
    srig.rb.dump["lights"]["8"]["state"].update({"on": False, "bri": 10})
    view = srig.backend.view(srig.w.bridge_id)
    plan = srig.backend.compile(_auto(At("12:02:00")), view)
    assert [o.addr.cls for o in plan.ops] == [Class.sensors, Class.rules, Class.schedules,
                                               Class.resourcelinks]  # 4B: the bundle is the last create
    rec = srig.backend.install(plan)
    sid = next(o.addr.id for o in rec.ops if o.addr.cls is Class.schedules)
    raw = srig.rb.dump["schedules"][sid]
    # the bridge stores the cloud-minted sched key by its app id in the command; our receipt never holds either
    assert raw["command"]["address"].startswith(f"/api/{srig.rb.app_id(srig.keys['g1'])}/sensors/")
    assert srig.keys["g1"] not in json.dumps([o.post_image for o in rec.ops])
    assert "autodelete" not in raw  # W-form: refused by the bridge
    srig.stage.sleep(119)
    assert srig.rb.dump["lights"]["8"]["state"]["on"] is False
    srig.stage.sleep(2)
    assert srig.rb.dump["lights"]["8"]["state"]["on"] is True
    assert not srig.proxy.unexplained()
    srig.backend.uninstall(rec)
    assert _structure(srig) == before
    assert not srig.proxy.unexplained()


def test_receipt_carries_generation_token(srig: SRig) -> None:
    view = srig.backend.view(srig.w.bridge_id)
    assert view.sched_token == srig.token("g1")
    rec = srig.backend.install(srig.backend.compile(_auto(Every(60, times=2)), view))
    op = next(o for o in rec.ops if o.addr.cls is Class.schedules and o.kind is OpKind.create)
    assert op.post_image is not None and op.post_image["command"]["address"].startswith(f"/api/{srig.token('g1')}/")
    srig.backend.uninstall(rec)


def test_on_fires_once_then_disabled(srig: SRig) -> None:
    srig.rb.dump["lights"]["8"]["state"].update({"on": False})
    view = srig.backend.view(srig.w.bridge_id)
    rec = srig.backend.install(srig.backend.compile(_auto(On("2026-10-31T12:02:00")), view))
    sid = next(o.addr.id for o in rec.ops if o.addr.cls is Class.schedules)
    srig.stage.sleep(125)
    assert srig.rb.dump["lights"]["8"]["state"]["on"] is True
    assert srig.rb.dump["schedules"][sid]["status"] == "disabled"
    srig.backend.uninstall(rec)  # VOLATILE_V2: the post-fire status does not block the revert


def test_reap_deletes_the_schedule_before_the_sensor_it_writes(srig: SRig) -> None:
    """A partial install with a live schedule: the reap deletes rules AND schedules before
    the clock sensor they name, else the bridge-side DEPENDENCY refusal keeps every resource and the marker."""
    before = _structure(srig)
    view = srig.backend.view(srig.w.bridge_id)
    rec = srig.backend.install(srig.backend.compile(_auto(Every(60)), view))
    srig.w.annotate(rec.receipt_id, {"cleanup_pending": True})
    assert srig.backend.reap_partial(srig.w.bridge_id) == [rec.receipt_id]
    assert _structure(srig) == before
    assert not srig.proxy.unexplained()


def _lose_schedule_post(srig: SRig, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The first POST /schedules lands on the bridge and its response is lost; the schedule is hidden from
    every read until `box["restore"]()` (it lands late)."""
    from hue_bridge_ui.bridge.client import BridgeError
    sess = srig.w._session
    real = sess.send
    box: dict[str, Any] = {}

    def send(method: str, path: str, body: Any = None) -> Any:
        if method == "POST" and path == "/schedules" and "done" not in box:
            box["done"] = True
            real(method, path, body)
            sid = max(srig.rb.dump["schedules"], key=int)
            box["s"] = (sid, srig.rb.dump["schedules"].pop(sid))
            raise BridgeError("ReadTimeout on POST /schedules")
        return real(method, path, body)

    def restore() -> None:
        sid, b = box["s"]
        srig.rb.dump["schedules"][sid] = b
    box["restore"] = restore
    monkeypatch.setattr(sess, "send", send)
    return box


def test_unknown_schedule_create_keeps_its_clock_sensor(srig: SRig, monkeypatch: pytest.MonkeyPatch) -> None:
    """A schedule POST whose response was lost may still land; until it is resolved the
    clock sensor its command writes stays, so a reused id can never become its target."""
    box = _lose_schedule_post(srig, monkeypatch)
    with pytest.raises(WriteFailed) as e:
        srig.backend.install(srig.backend.compile(_auto(Every(60), "lost"), srig.backend.view(srig.w.bridge_id)))
    rec = srig.w.store.get(e.value.receipt_id)
    assert rec is not None
    assert [o.outcome for o in rec.ops if o.addr.cls is Class.schedules] == [OpOutcome.unknown]
    clk = [o.addr.id for o in rec.ops if o.kind is OpKind.create and o.addr.cls is Class.sensors]
    assert clk and all(c in srig.rb.dump["sensors"] for c in clk), "the unresolved schedule's sensor was deleted"
    box["restore"]()
    monkeypatch.undo()
    assert srig.backend.reap_partial(srig.w.bridge_id) == [e.value.receipt_id]
    assert not any(c in srig.rb.dump["sensors"] for c in clk)


def test_clock_sensor_replaced_before_the_schedule_post_aborts(srig: SRig, monkeypatch: pytest.MonkeyPatch) -> None:
    """The clock sensor is replaced after the rule POST; the schedule is never posted."""
    sess = srig.w._session
    real = sess.send
    made: dict[str, str] = {}

    def send(method: str, path: str, body: Any = None) -> Any:
        out = real(method, path, body)
        if method == "POST" and path == "/sensors" and "sid" not in made:
            made["sid"] = str(out[0]["success"]["id"])
        if method == "POST" and path == "/rules" and "swap" not in made:
            made["swap"] = "1"
            srig.rb.dump["sensors"][made["sid"]]["name"] = "someone else"  # tag gone: not this install's
        return out
    monkeypatch.setattr(sess, "send", send)
    n = len(srig.rb.writes)
    with pytest.raises((WriteFailed, CompileError)):
        srig.backend.install(srig.backend.compile(_auto(Every(60), "swap"), srig.backend.view(srig.w.bridge_id)))
    posted = [p for m, p, _, _ in srig.rb.writes[n:] if m == "POST"]
    assert "/schedules" not in posted, f"a schedule naming the replaced sensor was posted: {posted}"
    assert made["sid"] in srig.rb.dump["sensors"], "the replacement (not ours) was deleted"
