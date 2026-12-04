"""`writable_bridges` and `test_destructive_bridges` : bridge-id keyed.

    HUE_BRIDGE_UI_WRITABLE_BRIDGES          "BRIDGEID[,...]" | "none"   (UNSET = every bridge in HUE_BRIDGE_UI_BRIDGES)
    HUE_BRIDGE_UI_EFFECTS_BRIDGES           "BRIDGEID[,...]" | "none"   (UNSET = every writable bridge)
    HUE_BRIDGE_UI_TEST_DESTRUCTIVE_BRIDGES  "BRIDGEID[,...]"            (unset/empty = none)

Hue Bridge UI writes to every bridge it is configured with unless told otherwise. A list narrows
the set. `none` is the off switch: no writer, no write route (read-only). Set-but-empty is the same as `none`.
A list naming a bridge id that `HUE_BRIDGE_UI_BRIDGES` does not configure refuses startup (`check_known`). An effect
write needs its bridge in BOTH `writable_bridges` and `effects_bridges`. `HUE_BRIDGE_UI_FOREIGN_DELETE_BRIDGES` (the
cleanup door) has no default: deleting another app's resources stays opt-in per bridge.
Values are bridge ids only; an IP or a name is rejected at load (an IP can move).
"""

from __future__ import annotations

import os
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from hue_bridge_ui.core.bridges import BridgesError, bridge_ids, parse_bridges
from hue_bridge_ui.writer.errors import Code, WriteRefused

__all__ = ["Allowlist", "OFF", "configured_ids", "writable_ids"]

# the documented off switch for HUE_BRIDGE_UI_WRITABLE_BRIDGES / HUE_BRIDGE_UI_EFFECTS_BRIDGES
OFF = "none"
# `Allowlist(...)` built without an `effects` set: effects follow `writable` (see __post_init__). Identity-compared.
_SAME_AS_WRITABLE: frozenset[str] = frozenset({"*"})


def _ids(raw: str | None, name: str) -> frozenset[str]:
    return bridge_ids(raw, name)  # the one parser (hue_bridge_ui.core.bridges), shared with the foreign-delete fences


def _fence(raw: str | None, name: str, default: frozenset[str]) -> frozenset[str]:
    """Unset = `default`; `none` (or set-but-empty) = the empty set; else the listed ids."""
    if raw is None:
        return default
    if raw.strip().lower() == OFF:
        return frozenset()
    return _ids(raw, name)


def configured_ids(env: Mapping[str, str]) -> frozenset[str]:
    """The bridge ids `HUE_BRIDGE_UI_BRIDGES` configures (empty when unset)."""
    try:
        return frozenset(s.bridge_id for s in parse_bridges(env.get("HUE_BRIDGE_UI_BRIDGES", "")))
    except BridgesError as e:
        raise ValueError(str(e)) from None


def writable_ids(env: Mapping[str, str], bridges: Iterable[str] | None = None) -> frozenset[str]:
    """`HUE_BRIDGE_UI_WRITABLE_BRIDGES` resolved: unset = every configured bridge (`bridges`, else `HUE_BRIDGE_UI_BRIDGES`)."""
    known = configured_ids(env) if bridges is None else frozenset(b.upper() for b in bridges)
    return _fence(env.get("HUE_BRIDGE_UI_WRITABLE_BRIDGES"), "HUE_BRIDGE_UI_WRITABLE_BRIDGES", known)


@dataclass(frozen=True, slots=True)
class Allowlist:
    writable: frozenset[str] = frozenset()
    test_destructive: frozenset[str] = frozenset()
    effects: frozenset[str] = _SAME_AS_WRITABLE

    def __post_init__(self) -> None:
        if self.effects is _SAME_AS_WRITABLE:
            object.__setattr__(self, "effects", self.writable)

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None, bridges: Iterable[str] | None = None) -> Allowlist:
        """`bridges`: the configured bridge ids (the runtime passes `Settings.bridges`); None reads
        `HUE_BRIDGE_UI_BRIDGES` from `env`."""
        e = os.environ if env is None else env
        writable = writable_ids(e, bridges)
        return cls(writable,
                   _ids(e.get("HUE_BRIDGE_UI_TEST_DESTRUCTIVE_BRIDGES"), "HUE_BRIDGE_UI_TEST_DESTRUCTIVE_BRIDGES"),
                   _fence(e.get("HUE_BRIDGE_UI_EFFECTS_BRIDGES"), "HUE_BRIDGE_UI_EFFECTS_BRIDGES", writable))

    @staticmethod
    def check_known(env: Mapping[str, str], bridges: Iterable[str]) -> None:
        """Startup: a writable/effects list naming a bridge `HUE_BRIDGE_UI_BRIDGES` does not configure refuses (a typo
        must not silently narrow the set). Raises `ValueError` naming the variable and the id."""
        known = frozenset(b.upper() for b in bridges)
        for name in ("HUE_BRIDGE_UI_WRITABLE_BRIDGES", "HUE_BRIDGE_UI_EFFECTS_BRIDGES"):
            unknown = sorted(_fence(env.get(name), name, frozenset()) - known)
            if unknown:
                raise ValueError(f"{name}: {', '.join(unknown)} not in HUE_BRIDGE_UI_BRIDGES")

    def check_writable(self, bridge_id: str) -> None:
        if not self.writable:
            raise WriteRefused(Code.OWNERSHIP, "allowlist_empty", "writable_bridges is empty: every write refused")
        if bridge_id.upper() not in self.writable:
            raise WriteRefused(Code.OWNERSHIP, "bridge_not_writable", bridge_id)

    def check_effects(self, bridge_id: str) -> None:
        """An effect write (v2 entertainment configuration, effect op) on `bridge_id`."""
        self.check_writable(bridge_id)
        if not self.effects:
            raise WriteRefused(Code.OWNERSHIP, "allowlist_empty", "effects_bridges is empty: every effect refused")
        if bridge_id.upper() not in self.effects:
            raise WriteRefused(Code.OWNERSHIP, "bridge_not_effects", bridge_id)

    def check_test_destructive(self, bridge_id: str) -> None:
        if not self.test_destructive:
            raise WriteRefused(Code.OWNERSHIP, "allowlist_empty", "test_destructive_bridges is empty")
        if bridge_id.upper() not in self.test_destructive:
            raise WriteRefused(Code.OWNERSHIP, "bridge_not_test_destructive", bridge_id)
