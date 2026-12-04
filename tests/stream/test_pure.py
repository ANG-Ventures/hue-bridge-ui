"""Pure pieces: renderer properties, HueStream v2 golden bytes, the start slot table, staleness."""

from __future__ import annotations

import itertools
import statistics

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from hue_bridge_ui.model.effects import Candle, Order, PaletteCycle, Spread
from hue_bridge_ui.stream.packet import encode
from hue_bridge_ui.stream.render import frame
from hue_bridge_ui.stream.slot import STALE_AFTER_S, Slot, restore_is_safe, slot_verdict

CID = "0b2b8f86-7c39-4bdb-b9a3-6b9bbd34b7c1"
LIGHTS = ("8", "23", "24")
PAL = PaletteCycle(((0.6, 0.35), (0.17, 0.7), (0.15, 0.06)), 4.0, (40, 254), Order.sequence, Spread.offset)
CANDLE = Candle((0.52, 0.41), (40, 254), 0.1)


# ------------------------------------------------------------------ renderer
@settings(max_examples=200, deadline=None)
@given(t=st.floats(0, 10_000, allow_nan=False), seed=st.integers(-2**62, 2**62))
def test_frames_stay_in_band_and_unit_square(t: float, seed: int) -> None:
    for spec in (PAL, CANDLE):
        for x, y, bri in frame(spec, t, seed, LIGHTS).values():
            assert 40 - 1e-9 <= bri <= 254 + 1e-9 and 0 <= x <= 1 and 0 <= y <= 1


def test_deterministic_per_seed_and_seed_matters() -> None:
    assert frame(CANDLE, 3.37, 7, LIGHTS) == frame(CANDLE, 3.37, 7, LIGHTS)
    assert frame(CANDLE, 3.37, 7, LIGHTS) != frame(CANDLE, 3.37, 8, LIGHTS)


def test_candle_lights_flicker_independently_and_keep_colour() -> None:
    series = {lid: [frame(CANDLE, k * 0.04, 1, LIGHTS)[lid][2] for k in range(500)] for lid in LIGHTS}
    assert len({tuple(s) for s in series.values()}) == 3
    assert all(statistics.pstdev(s) > 10 for s in series.values())
    assert {frame(CANDLE, 1.0, 1, LIGHTS)[lid][:2] for lid in LIGHTS} == {(0.52, 0.41)}


def test_palette_closure_last_wraps_to_first() -> None:
    together = PaletteCycle(PAL.palette, 4.0, (40, 254))
    assert frame(together, 0.0, 0, ("8",))["8"][:2] == pytest.approx(PAL.palette[0])
    assert frame(together, 4.0 / 3, 0, ("8",))["8"][:2] == pytest.approx(PAL.palette[1])
    just_before_wrap = frame(together, 4.0 - 1e-6, 0, ("8",))["8"][:2]
    assert just_before_wrap == pytest.approx(PAL.palette[0], abs=1e-4)  # last -> first, no jump


def test_offset_spread_gives_distinct_series_together_gives_identical() -> None:
    off = [frame(PAL, 1.3, 0, LIGHTS)[lid] for lid in LIGHTS]
    assert len(set(off)) == 3
    tog = PaletteCycle(PAL.palette, 4.0, (40, 254))
    assert len({frame(tog, 1.3, 0, LIGHTS)[lid] for lid in LIGHTS}) == 1


def _pearson(a: list[float], b: list[float]) -> float:
    return statistics.correlation(a, b)


def test_offset_brightness_series_identify_their_light() -> None:
    # the channel-mapping proof relies on this: each light's bri series is its own, not a neighbour's
    ts = [k * 0.2 for k in range(300)]
    s = {lid: [frame(PAL, t, 0, LIGHTS)[lid][2] for t in ts] for lid in LIGHTS}
    for a, b in itertools.permutations(LIGHTS, 2):
        assert _pearson(s[a], s[b]) < 1 - 0.2


def test_random_order_is_seeded_permutation_per_lap() -> None:
    rnd = PaletteCycle(PAL.palette + ((0.3, 0.3),), 4.0, (40, 254), Order.random)
    laps = [tuple(frame(rnd, lap * 4.0 + 0.0001, 99, ("8",))["8"][:2] for lap in range(1)) for _ in range(2)]
    assert laps[0] == laps[1]
    starts = {tuple(round(c, 3) for c in frame(rnd, lap * 4.0 + 1e-6, 99, ("8",))["8"][:2]) for lap in range(12)}
    assert len(starts) > 1  # not the same first colour every lap


def test_gamut_clamp_applied() -> None:
    gamut = [[0.6915, 0.3083], [0.17, 0.7], [0.1532, 0.0475]]  # gamut C
    blue = Candle((0.1, 0.02), (40, 254), 0.5)
    x, y, _ = frame(blue, 0, 0, ("8",), {"8": gamut})["8"]
    assert (x, y) != (0.1, 0.02) and 0.1 < x < 0.2


# ------------------------------------------------------------------ packet golden
def test_huestream_v2_golden_three_channels() -> None:
    pkt = encode(CID, 0x1FF, {2: (0.5, 0.25, 254.0), 0: (0.0, 1.0, 127.0), 1: (0.3127, 0.329, 1.0)})
    golden = (b"HueStream\x02\x00\xff\x00\x00\x01\x00" + CID.encode() +
              bytes.fromhex("00" "0000" "ffff" "8000") +
              bytes.fromhex("01" "500d" "5439" "0102") +
              bytes.fromhex("02" "8000" "4000" "ffff"))
    assert pkt == golden


def test_packet_matches_the_probe_encoder_that_streamed_on_middle() -> None:
    from tests.e2e.probes_effects import huestream_frame
    ch = {0: (0.6, 0.35, 200.0), 1: (0.17, 0.7, 40.0), 2: (0.15, 0.06, 254.0)}
    assert encode(CID, 9, ch) == huestream_frame(CID, 9, {k: (x, y, b / 254.0) for k, (x, y, b) in ch.items()})


def test_packet_refuses_bad_config_id_and_channel_counts() -> None:
    with pytest.raises(ValueError):
        encode("not-a-uuid", 0, {0: (0, 0, 1)})
    with pytest.raises(ValueError):
        encode(CID, 0, {})


# ------------------------------------------------------------------ start slot table
OURS, APP, OTHER_APP = "ours-cfg", "app-web", "app-sync"


def _cfg(cid: str, status: str, streamer: str | None = None) -> dict[str, object]:
    d: dict[str, object] = {"id": cid, "status": status, "metadata": {"name": cid}}
    if streamer:
        d["active_streamer"] = {"rid": streamer, "rtype": "auth_v1"}
    return d


# (ours status, ours streamer, other active) x running -> verdict
TABLE = [
    ("inactive", None, False, False, Slot.start_ok),
    ("inactive", None, False, True, Slot.start_ok),  # reconnect path
    ("inactive", None, True, False, Slot.busy),
    ("inactive", None, True, True, Slot.preempted),
    ("active", APP, False, False, Slot.ours_running),
    ("active", APP, False, True, Slot.ours_running),
    ("active", OTHER_APP, False, False, Slot.busy),  # ours config, someone else's stream
    ("active", OTHER_APP, False, True, Slot.preempted),
    ("active", None, False, False, Slot.busy),  # active with no streamer identity = foreign
    ("active", None, False, True, Slot.preempted),
    ("absent", None, False, False, Slot.start_ok),
    ("absent", None, True, False, Slot.busy),
]


@pytest.mark.parametrize("ours_status,ours_streamer,other_active,running,want", TABLE)
def test_slot_verdict_table(ours_status: str, ours_streamer: str | None, other_active: bool, running: bool,
                            want: Slot) -> None:
    cfgs = [_cfg("tv", "active" if other_active else "inactive", OTHER_APP if other_active else None)]
    if ours_status != "absent":
        cfgs.append(_cfg(OURS, ours_status, ours_streamer))
    v = slot_verdict(cfgs, OURS, APP, running=running)
    assert v.slot is want
    assert (v.holder is not None) == (want in (Slot.busy, Slot.preempted))


# ------------------------------------------------------------------ staleness
LAST = {"on": True, "bri": 200, "colormode": "xy", "xy": [0.6, 0.35]}


def test_restore_is_safe_only_when_unchanged_and_recent() -> None:
    assert restore_is_safe(dict(LAST), LAST, closed_at=0, now=60)
    assert not restore_is_safe({**LAST, "bri": 10}, LAST, closed_at=0, now=60)  # someone changed it
    assert not restore_is_safe(dict(LAST), LAST, closed_at=0, now=STALE_AFTER_S + 1)  # too old
    assert restore_is_safe(dict(LAST), LAST, closed_at=0, now=STALE_AFTER_S)
    assert not restore_is_safe(dict(LAST), None, closed_at=0, now=1)  # nothing commanded: no basis


def test_is_effect_frame_recognises_only_this_effects_frames() -> None:
    """The bridge commits our last frame into REST when it drops a stream; the reconciler
    recognises it from the journaled spec. A colour the effect cannot produce, off, ct mode or out-of-band bri is
    not ours."""
    from hue_bridge_ui.model.effects import Candle, Order, PaletteCycle, Spread
    from hue_bridge_ui.stream.render import frame, is_effect_frame
    pal = PaletteCycle(((0.6, 0.35), (0.17, 0.7), (0.15, 0.06)), 4.0, (40, 254), Order.sequence, Spread.offset)
    can = Candle((0.52, 0.41), (40, 254), 0.1)
    for spec in (pal, can):
        for t in (0.0, 0.37, 1.9, 3.3, 11.1):
            for lid, (x, y, b) in frame(spec, t, 5, ("8", "23", "24")).items():
                st = {"on": True, "colormode": "xy", "xy": [round(x, 4), round(y, 4)], "bri": round(b)}
                assert is_effect_frame(spec, st), (spec, t, lid, st)
    assert not is_effect_frame(can, {"on": True, "colormode": "xy", "xy": [0.3, 0.35], "bri": 150})
    assert not is_effect_frame(pal, {"on": True, "colormode": "xy", "xy": [0.3127, 0.329], "bri": 150})
    assert not is_effect_frame(can, {"on": False, "colormode": "xy", "xy": [0.52, 0.41], "bri": 150})
    assert not is_effect_frame(can, {"on": True, "colormode": "ct", "ct": 300, "bri": 150})
    assert not is_effect_frame(can, {"on": True, "colormode": "xy", "xy": [0.52, 0.41], "bri": 20})


def test_sequence_palette_recognises_only_adjacent_transitions() -> None:
    """A sequence palette only ever blends colour k into k+1 (wrapping); a point on a diagonal
    between non-adjacent colours is not a frame of it. A random-order palette may blend any pair."""
    from hue_bridge_ui.model.effects import Order, PaletteCycle, Spread
    from hue_bridge_ui.stream.render import is_effect_frame
    sq = ((0.30, 0.25), (0.40, 0.25), (0.40, 0.35), (0.30, 0.35))
    seq = PaletteCycle(sq, 4.0, (40, 254), Order.sequence, Spread.offset)
    diag = {"on": True, "colormode": "xy", "xy": [0.35, 0.30], "bri": 223}  # a bri some slot pairs with its colour
    assert not is_effect_frame(seq, diag)
    # at the brightness of that phase: mid 2 -> 3 is phase 0.625, mid 3 -> 0 is 0.875
    assert is_effect_frame(seq, {"on": True, "colormode": "xy", "xy": [0.35, 0.35], "bri": 223})  # 2 -> 3
    assert is_effect_frame(seq, {"on": True, "colormode": "xy", "xy": [0.30, 0.30], "bri": 71})  # 3 -> 0 (wrap)
    rnd = PaletteCycle(sq, 4.0, (40, 254), Order.random, Spread.offset)
    assert is_effect_frame(rnd, diag)


def test_palette_brightness_must_match_the_colour_phase() -> None:
    """A palette's brightness follows the same phase as its colour; a state at a
    palette colour with a brightness the effect never pairs with it is not a frame of it."""
    from hue_bridge_ui.model.effects import Order, PaletteCycle, Spread
    from hue_bridge_ui.stream.render import frame, is_effect_frame
    sq = ((0.30, 0.25), (0.40, 0.25), (0.40, 0.35), (0.30, 0.35))
    together = PaletteCycle(sq, 4.0, (40, 254), Order.sequence, Spread.together)
    assert not is_effect_frame(together, {"on": True, "colormode": "xy", "xy": [0.30, 0.25], "bri": 150})
    two = PaletteCycle(((0.3, 0.3), (0.4, 0.4)), 4.0, (40, 254), Order.sequence, Spread.together)
    assert not is_effect_frame(two, {"on": True, "colormode": "xy", "xy": [0.3, 0.3], "bri": 254})
    rnd3 = PaletteCycle(((0.6, 0.35), (0.17, 0.7), (0.15, 0.06)), 4.0, (40, 254), Order.random)
    assert not is_effect_frame(rnd3, {"on": True, "colormode": "xy", "xy": [0.6, 0.35], "bri": 254})
    # Equal-colour transitions remain valid across the final lap slot, whose brightness runs from 200.5 to 40.
    assert is_effect_frame(rnd3, {"on": True, "colormode": "xy", "xy": [0.6, 0.35], "bri": 120})
    for spec in (together, two, PaletteCycle(sq, 4.0, (40, 254), Order.random, Spread.offset)):
        for t in [i * 0.137 for i in range(60)]:
            for lid, (x, y, b) in frame(spec, t, 9, ("8", "23", "24")).items():
                st = {"on": True, "colormode": "xy", "xy": [round(x, 4), round(y, 4)], "bri": round(b)}
                assert is_effect_frame(spec, st), (spec, t, lid, st)


def test_random_palette_duplicate_entries_recognised_in_every_slot() -> None:
    from hue_bridge_ui.stream.render import is_effect_frame
    spec = PaletteCycle(((0.3, 0.3), (0.3, 0.3), (0.6, 0.2), (0.2, 0.6)), 4.0,
                        (40, 254), Order.random)
    for seed in range(8):
        for t in (0.1, 0.5, 1.1, 1.5, 2.1, 2.5, 3.1, 3.5):
            x, y, bri = frame(spec, t, seed, ("8",))["8"]
            assert is_effect_frame(spec, {"on": True, "colormode": "xy", "xy": [x, y], "bri": round(bri)}), (seed, t)


# ------------------------------------------------------------------ the lifecycle table
from hue_bridge_ui.stream.lifecycle import STATES, Action, Obs, decide, observe  # noqa: E402
from hue_bridge_ui.stream.lifecycle import TABLE as LC_TABLE  # noqa: E402


def _rule(state: str, obs: Obs, refused: bool) -> Action:
    """The table restated as a rule: never activated or closed -> nothing to do; a durable
    preemption, a write-time refusal or a foreign streamer on our lights -> preempt; otherwise every exit restores,
    with a stop PUT unless we know our configuration is not active."""
    if state in ("intent", "closed"):
        return Action.close
    if state == "preempted" or refused or obs is Obs.foreign_ours:
        return Action.preempt
    if obs is Obs.unreadable:  # cannot tell ours from foreign -> write nothing, op stays open
        return Action.retry
    if obs in (Obs.ours_inactive, Obs.foreign_elsewhere):
        return Action.restore
    return Action.stop_restore


@pytest.mark.parametrize("state,obs,refused", list(itertools.product(STATES, list(Obs), (False, True))))
def test_lifecycle_every_cell(state: str, obs: Obs, refused: bool) -> None:
    assert decide(state, obs, refused) is _rule(state, obs, refused)


def test_lifecycle_table_has_exactly_every_cell_and_no_default() -> None:
    assert set(LC_TABLE) == set(itertools.product(STATES, (False, True)))
    assert all(set(row) == set(Obs) for row in LC_TABLE.values())
    with pytest.raises(KeyError):
        decide("bogus", Obs.ours_active)


LC_ENT = {"8": "e8", "23": "e23", "24": "e24", "5": "e5"}
LC_APP = "me"


def _c(cid: str, status: str, streamer: str | None, members: tuple[str, ...]) -> dict:
    d: dict = {"id": cid, "status": status,
               "channels": [{"channel_id": i, "members": [{"service": {"rid": LC_ENT.get(m, m)}}]}
                            for i, m in enumerate(members)]}
    if streamer:
        d["active_streamer"] = {"rid": streamer}
    return d


@pytest.mark.parametrize("cfgs,want", [
    ([_c("o", "active", LC_APP, LIGHTS)], Obs.ours_active),
    ([_c("o", "inactive", None, LIGHTS)], Obs.ours_inactive),
    ([_c("o", "active", "sync", LIGHTS)], Obs.foreign_ours),
    ([_c("o", "active", None, LIGHTS)], Obs.foreign_ours),
    ([_c("o", "inactive", None, LIGHTS), _c("y", "active", "sync", ("5", "23"))], Obs.foreign_ours),  # intersects
    ([_c("o", "inactive", None, LIGHTS), _c("y", "active", "sync", ("unknown-rid",))], Obs.foreign_ours),
    ([_c("o", "inactive", None, LIGHTS), _c("x", "active", "sync", ("5",))], Obs.foreign_elsewhere),
    ([_c("o", "inactive", None, LIGHTS), _c("x", "active", "sync", ())], Obs.foreign_elsewhere),
    ([_c("o", "inactive", None, LIGHTS), _c("x", "inactive", "sync", ("8",))], Obs.ours_inactive),
])
def test_observe_judges_foreign_by_our_lights(cfgs: list, want: Obs) -> None:
    assert observe(cfgs, "o", LC_APP, LIGHTS, LC_ENT) is want


@pytest.mark.parametrize("cfgs,want", [
    ([_c("o", "active", "sync", LIGHTS)], Obs.foreign_ours),   # the config read alone proves it
    ([_c("o", "active", LC_APP, LIGHTS)], Obs.ours_active),
    ([_c("o", "inactive", None, LIGHTS), _c("y", "active", "sync", ("23",))], Obs.unreadable),
    ([_c("o", "inactive", None, LIGHTS)], Obs.ours_inactive),  # nothing active anywhere: no lights to resolve
])
def test_observe_without_the_light_map_uses_what_the_config_read_proves(cfgs: list, want: Obs) -> None:
    """A failed light->entertainment lookup must not hide a foreign streamer on OUR configuration
    (that verdict needs no lookup); only a foreign configuration elsewhere needs the map, and is unreadable without it."""
    assert observe(cfgs, "o", LC_APP, LIGHTS, None) is want
