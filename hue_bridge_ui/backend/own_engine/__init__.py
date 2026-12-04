"""`OwnEngineBackend`: `HueV1RulesBackend` + the engine profile.

The engine is a v1-shaped target, so install/uninstall/inspect/capacity are inherited and run through
the real `BridgeWriter` (re-read, ownership, capabilities, WAL intent, write, readback, outcome). The only
addition is the profile check after compile: what cannot actuate (`effect`, `scene_inc`) and the
bridge `Daylight` sensor (the engine has none) are refused `Reason.UNSUPPORTED`.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from hue_bridge_ui.backend import BridgeView, CompiledPlan, CompileError, Reason
from hue_bridge_ui.backend.hue_v1_rules import HueV1RulesBackend
from hue_bridge_ui.bridge.client import AlertHook
from hue_bridge_ui.core.address import AddressError, Class, parse
from hue_bridge_ui.model.automation import Automation
from hue_bridge_ui.writer.writer import BridgeWriter

__all__ = ["ENGINE_UNSUPPORTED_KEYS", "OwnEngineBackend", "engine_profile_check"]

ENGINE_UNSUPPORTED_KEYS = frozenset({"effect", "scene_inc"})


def engine_profile_check(plan: CompiledPlan, view: BridgeView) -> None:
    for op in plan.rules:
        for act in op.body.get("actions") or []:
            bad = sorted(set((act.get("body") or {})) & ENGINE_UNSUPPORTED_KEYS)
            if bad:
                raise CompileError(Reason.UNSUPPORTED, f"{op.body.get('name')}: the engine cannot actuate {bad}")
        for c in op.body.get("conditions") or []:
            addr: Any = c.get("address", "")
            try:
                a = parse(str(addr))
            except AddressError:
                continue
            if a.cls is Class.sensors:
                res = view.resources.get((Class.sensors, a.id))
                if res is not None and res.body.get("type") == "Daylight":
                    raise CompileError(Reason.UNSUPPORTED, f"{op.body.get('name')}: the engine has no Daylight "
                                                           f"sensor; use a light-level sensor")


class OwnEngineBackend(HueV1RulesBackend):
    """`engine_bridges`: the ids the engine profile applies to (None = every bridge this backend writes)."""

    def __init__(self, writers: Mapping[str, BridgeWriter], *, principal: str | None = None,
                 alert: AlertHook | None = None, engine_bridges: frozenset[str] | None = None) -> None:
        super().__init__(writers, principal=principal, alert=alert)
        self.engine_bridges = None if engine_bridges is None else frozenset(b.upper() for b in engine_bridges)

    def compile(self, source: Automation, view: BridgeView) -> CompiledPlan:
        plan = super().compile(source, view)
        if self.engine_bridges is None or view.bridge_id.upper() in self.engine_bridges:
            engine_profile_check(plan, view)
        return plan
