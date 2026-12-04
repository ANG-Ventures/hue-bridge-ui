"""PLANTED single-definition violations (the single-definition red test). Never import this file."""

from hue_bridge_ui.core.address import Address
from hue_bridge_ui.core.cleanup import CleanupProof
from hue_bridge_ui.core.ownership import Ownership
from hue_bridge_ui.core.refs import Ref


def who_owns(r: object) -> Ownership:
    return Ownership.foreign


def my_parse(text: str) -> Address:
    raise NotImplementedError


def my_refs(r: object) -> frozenset[Ref]:
    return frozenset()


CHURN = {"state.x", "a.b", "config.reachable"}

HAND_TAG = "ha:ABCDEF"


def signature_matches(pre: object, readback: object) -> bool:
    return pre == readback


def is_zombie(rule: dict) -> bool:
    return rule.get("status") == "resourcedeleted"


def is_orphan(sensor: dict) -> bool:
    return sensor.get("type") in ("CLIPGenericStatus", "CLIPGenericFlag")


def forge_proof() -> CleanupProof:
    raise NotImplementedError
