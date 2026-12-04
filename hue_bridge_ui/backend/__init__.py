"""The AutomationBackend seam.

`web/` and `model/` import ONLY this module (never `backend/hue_v1_rules/*`, `writer/*`,
`bridge/*`). It holds the protocol, the read-only `BridgeView` a compile runs against, the
`CompiledPlan` it returns and the stable refusal codes.

    compile(source, view) -> CompiledPlan     PURE: no I/O, no clock, no randomness
    install(plan)         -> Receipt          through BridgeWriter only
    uninstall(receipt)    -> Receipt          BridgeWriter revert (all-or-refuse)
    inspect(bridge)       -> [Receipt | RecoveredClaim]
    capacity(bridge)      -> [CapacityRow]
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Protocol

from hue_bridge_ui.capacity import CapacityRow
from hue_bridge_ui.core.address import Address, Class, Resource
from hue_bridge_ui.core.adopt import AdoptionIndex, NoAdoptions
from hue_bridge_ui.core.ownership import MappingView, OwnershipContext
from hue_bridge_ui.core.receipts import OpKind, Receipt, RecoveredClaim
from hue_bridge_ui.model.automation import Automation

__all__ = [
    "AutomationBackend", "BridgeView", "CompileError", "CompiledPlan", "PlanOp", "Reason", "ReceiptSnapshot",
]


class Reason(StrEnum):
    """Stable compiler refusal codes (negatives). The UI maps them to words."""

    FOREIGN_ADDRESS = "FOREIGN_ADDRESS"  # an action targets something that is not ours/shared-state
    FOREIGN_SCENE = "FOREIGN_SCENE"  # a recall of a scene that is not ours
    SCHEDULE_OP = "SCHEDULE_OP"  # any schedule write
    RESOURCELINK_OP = "RESOURCELINK_OP"  # any resourcelink write
    RECYCLE_TARGET = "RECYCLE_TARGET"  # body_scene/link to a non-ours recycle:true resource
    LINK_FOREIGN = "LINK_FOREIGN"  # a bundle link to a resource that is not ours/ours_pending
    LINK_CAP = "LINK_CAP"  # the bundle would hold more entries than a resourcelink takes (64, measured)
    CYCLE = "CYCLE"  # the rule set can re-trigger itself (directly or through a foreign rule)
    CYCLE_UNKNOWN = "CYCLE_UNKNOWN"  # a possible loop runs through a hop whose effect cannot be read (a schedule)
    CAPACITY = "CAPACITY"  # over the reserve floor by the bridge-reported free count
    ALLOWLIST = "ALLOWLIST"  # a PUT outside the (class, subpath, body-keys) allowlist
    NAME_LENGTH = "NAME_LENGTH"  # a name over 32 chars once the tag suffix is placed
    MISSING = "MISSING"  # a referenced resource is not on the bridge
    UNSUPPORTED = "UNSUPPORTED"  # the source asks for something this backend cannot compile
    RULE_LIMIT = "RULE_LIMIT"  # a v1 rule over 8 conditions or 8 actions
    ID_POISONED = "ID_POISONED"  # the bridge handed a create an id a foreign rule still names
    SCHEDULE_KEY_MISSING = "SCHEDULE_KEY_MISSING"  # a clock trigger, but no current `hue_bridge_ui#sched` generation


class CompileError(Exception):
    def __init__(self, reason: Reason, detail: str) -> None:
        super().__init__(f"{reason.value}: {detail}")
        self.reason = reason
        self.detail = detail


@dataclass(frozen=True, slots=True)
class ReceiptSnapshot:
    """An in-memory `ReceiptIndex`: the receipts that created resources, as of the read."""

    by: Mapping[tuple[str, Class, str], Receipt] = field(default_factory=dict)

    def lookup(self, bridge_id: str, cls: Class, id: str) -> Receipt | None:
        return self.by.get((bridge_id, cls, id))


@dataclass(frozen=True, slots=True)
class BridgeView:
    """Everything `compile()` may know about a bridge, read beforehand (tokenised bodies)."""

    bridge_id: str
    resources: Mapping[tuple[Class, str], Resource]
    capabilities: Mapping[str, Any]
    our_key_tokens: frozenset[str]
    receipts: ReceiptSnapshot = field(default_factory=ReceiptSnapshot)
    localtime: str = ""  # bridge clock at read (config.localtime), informational
    # the current `hue_bridge_ui#sched` generation token (`key:sched@<hmac8>`) a clock trigger's
    # schedule command carries; "" = none held (a clock trigger refuses SCHEDULE_KEY_MISSING)
    sched_token: str = ""
    adoptions: AdoptionIndex = field(default_factory=NoAdoptions)  # (an import's compile view)
    utc: str = ""  # bridge clock at read in UTC (config.UTC); with `localtime`, the bridge's offset

    def ctx(self) -> OwnershipContext:
        return OwnershipContext(self.our_key_tokens, self.receipts, self.bridge_id, MappingView(self.resources),
                                adoptions=self.adoptions)

    def get(self, addr: Address) -> Resource | None:
        return self.resources.get((addr.cls, addr.id))


@dataclass(frozen=True, slots=True)
class PlanOp:
    """One create, in plan order. `sym` is the `$ref` symbol (`m0`, `r3`)."""

    kind: OpKind
    addr: Address
    body: Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class CompiledPlan:
    bridge_id: str
    automation_id: str
    ops: tuple[PlanOp, ...]
    source_snapshot: Mapping[str, Any]
    # memory sensor symbol -> role ("cycle:0", "hold:sensor/1", "stage:2", "gate")
    memory: Mapping[str, str] = field(default_factory=dict)
    delta: Mapping[str, int] = field(default_factory=dict)  # creates per class

    @property
    def rules(self) -> tuple[PlanOp, ...]:
        return tuple(o for o in self.ops if o.addr.cls is Class.rules)

    @property
    def sensors(self) -> tuple[PlanOp, ...]:
        return tuple(o for o in self.ops if o.addr.cls is Class.sensors)

    @property
    def schedules(self) -> tuple[PlanOp, ...]:
        return tuple(o for o in self.ops if o.addr.cls is Class.schedules)


class AutomationBackend(Protocol):
    def compile(self, source: Automation, view: BridgeView) -> CompiledPlan: ...

    def install(self, plan: CompiledPlan) -> Receipt: ...

    def uninstall(self, receipt: Receipt) -> Receipt: ...

    def inspect(self, bridge: str) -> list[Receipt | RecoveredClaim]: ...

    def capacity(self, bridge: str) -> list[CapacityRow]: ...
