"""The `adopted` ownership state. The only definition of the adopt legs.

`adopted` = a foreign resource Hue Bridge UI took responsibility for WITHOUT becoming its owner. An `adopt`
op of a `BridgeWriter` plan (bound to a `diffed` import record) is the only way in. `adoption_holds()`
is the decision arm `classify()` runs before the receipt-conflict arm: every leg must hold, else the
resource is `foreign` + `adopted_drift`.

    owner leg     live owner token (owner-bearing classes) == the op's `foreign_owner`
    pre-image leg every field except `status` equals the op's `pre_image` under the volatile base
    status leg    live `status` == the op's `written_status`

Also here, as named constants: what an iConnectHue cluster is (`ICH_BUNDLE_CLASSID`,
`ICH_DESCRIPTION_PREFIX`), our own bundle classid (`HUE_BRIDGE_UI_BUNDLE_CLASSID`), and the importer's
default owner labels.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Protocol

from hue_bridge_ui.core.address import Class, Resource
from hue_bridge_ui.core.receipts import ReceiptOp

__all__ = ["FORBIDDEN_IMPORT_LABELS", "HUE_BRIDGE_UI_BUNDLE_CLASSID", "ICH_BUNDLE_CLASSID", "ICH_DESCRIPTION_PREFIX",
           "IMPORT_OWNER_LABELS_DEFAULT", "AdoptionIndex", "NoAdoptions", "adoption_legs", "adoption_holds",
           "adopt_fingerprint"]

# an iConnectHue per-accessory bundle (measured: "Resourcelinks")
ICH_BUNDLE_CLASSID = 10011
ICH_DESCRIPTION_PREFIX = "Resources of "
# our own bundles; the importer excludes them by classid AND tag
HUE_BRIDGE_UI_BUNDLE_CLASSID = 10500
# whitelist labels whose rules the importer may read as an iConnectHue cluster. The app name matches
# every key of that app (`iConnectHue#iPhone`, `iConnectHue#iPad`, ...; `importer.cluster._label_matches`).
# The acceptance run sets `canary` through `HUE_BRIDGE_UI_IMPORT_OWNER_LABELS`.
IMPORT_OWNER_LABELS_DEFAULT: frozenset[str] = frozenset({"iConnectHue"})
# never importable by default (a unit test asserts the default holds none of them)
FORBIDDEN_IMPORT_LABELS: frozenset[str] = frozenset({"canary", "web", "sched", "home-assistant"})

# a scene's `lightstates` come back on the single-scene read only (the full dump omits them), so they are not
# part of the comparison either way; an adopted scene is never stored into
_VOLATILE_BASE: Mapping[Class, frozenset[str]] = {Class.rules: frozenset({"lasttriggered", "timestriggered"}),
                                                  Class.sensors: frozenset({"state"}), Class.scenes:
                                                  frozenset({"lastupdated", "version", "lightstates"})}


class AdoptionIndex(Protocol):
    def adoption(self, bridge_id: str, cls: Class, id: str) -> ReceiptOp | None:
        """The live `adopt` op for `(cls, id)` on `bridge_id` (no later `release`), if any."""
        ...


@dataclass(frozen=True, slots=True)
class NoAdoptions:
    def adoption(self, bridge_id: str, cls: Class, id: str) -> ReceiptOp | None:
        return None


def _base(cls: Class) -> frozenset[str]:
    """Fields that move on their own and are never part of the pre-image comparison. A CLIP sensor's
    `state` is the program's working memory: it moves whenever the originals or ours run."""
    return _VOLATILE_BASE.get(cls, frozenset())


def _strip(cls: Class, body: Mapping[str, Any]) -> dict[str, Any]:
    drop = _base(cls) | {"status"}
    return {k: v for k, v in body.items() if k not in drop}


def adopt_fingerprint(res: Resource) -> str:
    """SHA-256 of the canonical tokenised body minus the volatile base and `status`: what an import record
    holds per cluster resource and the writer re-checks at execute. `status` is excluded because the
    adopt plan itself writes it."""
    blob = json.dumps(_strip(res.cls, res.body), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(f"{res.cls.value}/{res.id}\x1f{blob}".encode()).hexdigest()


def adoption_legs(res: Resource, op: ReceiptOp) -> list[str]:
    """The legs of the `adopted` arm that FAIL for `res` under `op` (empty = adopted)."""
    leg = op.adopt
    if leg is None or op.pre_image is None:
        return ["record"]
    failed: list[str] = []
    if "owner" in res.body or leg.foreign_owner is not None:
        if res.body.get("owner") != leg.foreign_owner:
            failed.append("owner")
    if _strip(res.cls, res.body) != _strip(res.cls, op.pre_image):
        failed.append("pre_image")
    if res.cls in (Class.rules, Class.schedules) and res.body.get("status") != leg.written_status:
        failed.append("status")
    return failed


def adoption_holds(res: Resource, op: ReceiptOp) -> bool:
    return not adoption_legs(res, op)
