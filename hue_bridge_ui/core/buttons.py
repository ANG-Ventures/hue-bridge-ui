"""v1 button encodings, one definition for the compiler, the model and the engine.

A v1 switch reports `buttonevent = button * 1000 + gesture code` (x000 initial press, x001 hold,
x002 short release, x003 long release). A Hue Tap (`ZGPSwitch`, modelid `ZGPSWITCH`) reports ONE
code per press, no release and no hold: 34 / 16 / 17 / 18 for its buttons 1-4 (Philips v1 sensor reference, ZGPSwitch).
"""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType

__all__ = ["GESTURE_CODES", "TAP_CODES", "buttonevent"]

# gesture name (`hue_bridge_ui.model.automation.Gesture` values) -> the last digits of `buttonevent`
GESTURE_CODES: Mapping[str, int] = MappingProxyType({"press": 0, "hold": 1, "short_release": 2, "long_release": 3})
TAP_CODES: Mapping[int, int] = MappingProxyType({1: 34, 2: 16, 3: 17, 4: 18})


def buttonevent(button: int, gesture: int) -> int:
    """`buttonevent` for `button` (1..n) and a gesture code from `GESTURE_CODES`."""
    return button * 1000 + gesture
