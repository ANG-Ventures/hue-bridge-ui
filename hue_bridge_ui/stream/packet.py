"""HueStream v2 packet encoding (vendor-published Entertainment API protocol).

    "HueStream" | 0x02 0x00 (version 2.0) | seq | 0x00 0x00 (reserved) | 0x01 (colour space xy+bri) | 0x00
    | configuration id (36 ASCII) | per channel: channel id (u8), x, y, brightness (u16 BE over 0..0xffff)

Same layout a probe streamed to a bridge. Brightness arrives in bridge
units (1..254) and is scaled to 0..1 here.
"""

from __future__ import annotations

import re
import struct
from collections.abc import Mapping

__all__ = ["MAX_CHANNELS", "encode"]

MAX_CHANNELS = 20  # protocol limit per packet; caps an effect at 10 lights
_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


def _u16(v: float) -> int:
    return max(0, min(0xFFFF, round(v * 0xFFFF)))


def encode(config_id: str, seq: int, channels: Mapping[int, tuple[float, float, float]]) -> bytes:
    """`channels`: channel id -> (x, y, bri in 1..254). Channels are written in ascending id order."""
    if not _UUID.match(config_id):
        raise ValueError("configuration id: a lower-case UUID")
    if not 1 <= len(channels) <= MAX_CHANNELS:
        raise ValueError(f"1..{MAX_CHANNELS} channels")
    head = b"HueStream" + bytes([0x02, 0x00, seq & 0xFF, 0x00, 0x00, 0x01, 0x00]) + config_id.encode("ascii")
    body = b"".join(struct.pack(">BHHH", ch, _u16(x), _u16(y), _u16(b / 254.0))
                    for ch, (x, y, b) in sorted(channels.items()))
    return head + body
