"""Undo of a colour write after the bulb gamut-clamps it.

Measured on Middle light 8 (LCB002, gamut C), 2026-10-27/28: a PUT xy [0.1391, 0.109] reads back
verbatim (v1 and the v2 SSE frame), then ~20-50 s later the bridge reports the achieved colour
xy [0.1548, 0.1086], ct 153, hue 45092, sat 254 -- the nearest point on the gamut's blue-green
edge. Revert pre-flight compared the receipt's post-image xy to that and refused DIVERGED.
The fake bridge here does the same thing: it echoes the write, then the test moves the light to
the clamped value the way the bulb does.
"""

from __future__ import annotations

from typing import Any

import pytest

from hue_bridge_ui.control import DirectControl
from hue_bridge_ui.core.address import Address, Class
from hue_bridge_ui.core.receipts import OpOutcome
from hue_bridge_ui.writer.errors import Code, WriteRefused
from hue_bridge_ui.writer.writer import gamut_clamp, intent_mismatch, light_signature
from tests.writer.conftest import WRig

B = "EC5EEDFFFEAF55DC"
LIGHT = "8"
GAMUT_C = [[0.6915, 0.3083], [0.17, 0.7], [0.1532, 0.0475]]
WRITTEN = [0.1391, 0.109]          # hue slider 215
CLAMPED = [0.1548, 0.1086]         # what light 8 reported ~50 s later (measured)


def dc(r: WRig) -> DirectControl:
    return DirectControl({B: r.w}, principal="ace")


def _light(r: WRig, lid: str = LIGHT) -> dict[str, Any]:
    return r.fb.dump["lights"][lid]["state"]


def _bulb_settles(r: WRig, lid: str = LIGHT) -> None:
    """The bulb re-reports the achieved colour: xy clamped, ct/hue/sat recomputed by the bridge."""
    _light(r, lid).update({"xy": list(CLAMPED), "ct": 153, "hue": 45092, "sat": 254})


def test_gamut_clamp_matches_the_measured_bridge_value() -> None:
    x, y = gamut_clamp(WRITTEN, GAMUT_C)
    assert abs(x - CLAMPED[0]) < 5e-4 and abs(y - CLAMPED[1]) < 5e-4
    assert gamut_clamp([0.448, 0.4047], GAMUT_C) == (0.448, 0.4047)  # in gamut: unchanged


def test_undo_succeeds_after_the_bulb_clamps_our_xy(wrig: WRig) -> None:
    before = light_signature(_light(wrig))
    r = dc(wrig).set_light(B, LIGHT, on=True, xy=WRITTEN)
    assert r.ops[0].outcome is OpOutcome.ok
    assert r.ops[0].post_image["state"]["xy"] == WRITTEN  # the bridge echoed the request first
    _bulb_settles(wrig)
    assert wrig.w.preflight(r) == []
    dc(wrig).revert(B, r.receipt_id)
    assert light_signature(_light(wrig)) == before


def test_undo_still_refused_when_another_client_changed_the_colour(wrig: WRig) -> None:
    r = dc(wrig).set_light(B, LIGHT, on=True, xy=WRITTEN)
    _light(wrig)["xy"] = [0.2, 0.2]  # someone else
    with pytest.raises(WriteRefused) as e:
        dc(wrig).revert(B, r.receipt_id)
    assert e.value.code is Code.DIVERGED
    assert _light(wrig)["xy"] == [0.2, 0.2]


def test_undo_refused_after_clamp_when_another_client_then_changed_it(wrig: WRig) -> None:
    r = dc(wrig).set_light(B, LIGHT, on=True, xy=WRITTEN)
    _bulb_settles(wrig)
    _light(wrig)["xy"] = [0.16, 0.12]  # someone else, near but not the clamp
    with pytest.raises(WriteRefused) as e:
        dc(wrig).revert(B, r.receipt_id)
    assert e.value.code is Code.DIVERGED


def test_in_gamut_write_moved_to_its_clamp_neighbour_is_still_divergence(wrig: WRig) -> None:
    """The allowance is only for OUR out-of-gamut xy: an in-gamut post-image projects to itself."""
    r = dc(wrig).set_light(B, LIGHT, on=True, xy=[0.3, 0.3])
    _light(wrig)["xy"] = list(CLAMPED)
    assert wrig.w.preflight(r) == [(f"/lights/{LIGHT}", ["state.xy"])]


def test_group_undo_succeeds_after_members_clamp(wrig: WRig) -> None:
    lights = wrig.fb.dump["lights"]
    gid = next(g for g, b in wrig.fb.dump["groups"].items() if len(b.get("lights", [])) >= 2
               and all("colorgamut" in ((lights[i].get("capabilities") or {}).get("control") or {})
                       for i in b["lights"]))
    members = [str(m) for m in wrig.fb.dump["groups"][gid]["lights"]]
    before = {m: light_signature(lights[m]["state"]) for m in members}
    r = dc(wrig).set_group(B, gid, on=True, xy=WRITTEN)
    for m in members:
        _bulb_settles(wrig, m)
    assert wrig.w.preflight(r) == []
    dc(wrig).revert(B, r.receipt_id)
    assert {m: light_signature(lights[m]["state"]) for m in members} == before


def test_readback_after_the_clamp_is_not_a_mismatch() -> None:
    """Crash reconcile / lost-response settle read the light later than the echo: a clamped
    readback of our out-of-gamut xy is our write, a different colour is not."""
    addr = Address(Class.lights, LIGHT, ("state",))
    post = {"state": {"on": True, "xy": list(CLAMPED), "ct": 153, "colormode": "xy"},
            "capabilities": {"control": {"colorgamut": GAMUT_C, "ct": {"min": 153, "max": 500}}}}
    assert intent_mismatch(addr, {"on": True, "xy": WRITTEN}, post) == []
    post["state"]["xy"] = [0.2, 0.2]
    assert intent_mismatch(addr, {"on": True, "xy": WRITTEN}, post) == ["state.xy"]
