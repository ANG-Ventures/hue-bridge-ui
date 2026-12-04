"""`hue_bridge_ui.model.effects`: the pure effect model, its bounds and its JSON form."""

from __future__ import annotations

import json

import pytest

from hue_bridge_ui.model.effects import (
    Candle,
    EffectError,
    Order,
    PaletteCycle,
    Residency,
    Sequence,
    Spread,
    Step,
    Target,
    effect_from_json,
    effect_to_json,
    residency,
)

WARM = (0.5, 0.41)
RED, BLUE = (0.69, 0.3), (0.15, 0.06)


def candle(**kw: object) -> Candle:
    args: dict[str, object] = {"colour": WARM, "band": (40, 254), "flicker_s": 0.1}
    args.update(kw)
    return Candle(**args)  # type: ignore[arg-type]


def palette(**kw: object) -> PaletteCycle:
    args: dict[str, object] = {"palette": (RED, BLUE), "period_s": 4.0, "band": (40, 254)}
    args.update(kw)
    return PaletteCycle(**args)  # type: ignore[arg-type]


def sequence(**kw: object) -> Sequence:
    args: dict[str, object] = {"steps": (Step(xy=RED, bri=200), Step(scene="AbCd1234AbCd1234")),
                               "dwell_s": 3.0, "fade_s": 1.0, "target_group": "90"}
    args.update(kw)
    return Sequence(**args)  # type: ignore[arg-type]


def test_residency_per_family() -> None:
    assert residency(candle()) is Residency.host
    assert residency(palette()) is Residency.host
    assert residency(sequence()) is Residency.bridge


@pytest.mark.parametrize("spec", [candle(), palette(order=Order.random, spread=Spread.offset), sequence(),
                                  sequence(order=Order.shuffled, loop=False, fade_s=0.0)])
def test_json_roundtrip(spec: Candle | PaletteCycle | Sequence) -> None:
    doc = effect_to_json(spec)
    assert json.loads(json.dumps(doc)) == doc  # plain JSON
    assert effect_from_json(doc) == spec


@pytest.mark.parametrize("bad", [
    lambda: candle(band=(0, 254)),            # bri 1..254
    lambda: candle(band=(200, 100)),          # lo <= hi
    lambda: candle(flicker_s=0.04),           # 0.05..1.0
    lambda: candle(flicker_s=1.01),
    lambda: candle(colour=(1.2, 0.3)),        # xy in the unit square
    lambda: palette(palette=(RED,)),          # 2..8 colours
    lambda: palette(palette=(RED,) * 9),
    lambda: palette(period_s=1.9),            # 2..600 s
    lambda: palette(period_s=601),
    lambda: sequence(steps=(Step(xy=RED, bri=10),)),        # 2..16 steps
    lambda: sequence(steps=(Step(xy=RED, bri=10),) * 17),
    lambda: sequence(dwell_s=1.9),            # dwell floor 2 s
    lambda: sequence(dwell_s=3601),
    lambda: sequence(fade_s=3.5),             # 0..dwell_s
    lambda: sequence(fade_s=-1),
    lambda: sequence(target_group=""),
    lambda: sequence(order=Order.random),     # bridge order is sequence|shuffled
    lambda: palette(order=Order.shuffled),    # host order is sequence|random
    lambda: Step(),                           # xy+bri or a scene, exactly one
    lambda: Step(xy=RED, bri=10, scene="x"),
    lambda: Step(xy=RED),
    lambda: Step(xy=RED, bri=255),
])
def test_bounds_refused(bad: object) -> None:
    with pytest.raises(EffectError):
        bad()  # type: ignore[operator]


@pytest.mark.parametrize("n", [1, 10])
def test_target_host_light_count(n: int) -> None:
    t = Target("EC5EEDFFFEAF55DC", tuple(str(i) for i in range(1, n + 1)))
    assert t.check(Residency.host) is None


@pytest.mark.parametrize("lights,why", [((), "1..10"), (tuple(str(i) for i in range(1, 12)), "1..10"),
                                        (("8", "8"), "duplicate"), (("08",), "light id")])
def test_target_refused(lights: tuple[str, ...], why: str) -> None:
    with pytest.raises(EffectError, match=why):
        Target("EC5EEDFFFEAF55DC", lights).check(Residency.host)


def test_target_bridge_id_shape() -> None:
    with pytest.raises(EffectError):
        Target("192.0.2.201", ("8",))


@pytest.mark.parametrize("doc", [
    {"kind": "candle", "colour": [0.5, 0.41], "band": [40, 254], "flicker_s": 0.1, "extra": 1},
    {"kind": "strobe"},
    {"kind": "palette_cycle", "palette": [[0.69, 0.3]], "period_s": 4, "band": [40, 254],
     "order": "sequence", "spread": "together"},
    "not-an-object",
])
def test_from_json_refuses(doc: object) -> None:
    with pytest.raises(EffectError):
        effect_from_json(doc)


@pytest.mark.parametrize("doc", [
    {"kind": "candle", "colour": [0.5, 0.41], "band": [40, 254], "flicker_s": 10**400},
    {"kind": "candle", "colour": [10**400, 0.41], "band": [40, 254], "flicker_s": 0.1},
])
def test_from_json_refuses_an_oversized_integer_as_invalid_not_overflow(doc: object) -> None:
    """`math.isfinite(10**400)` raises OverflowError; the parser answers EffectError."""
    with pytest.raises(EffectError):
        effect_from_json(doc)
