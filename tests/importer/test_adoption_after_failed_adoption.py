"""Import rig recovery after a FAILED adoption (seen live, 2026-11-06): the product release
already ended the bindings and deleted the replacement set, but the fresh recording proxy flagged those DELETEs
`recovered_claim_delete` (it never saw the creates) and the run stayed unresolved. The next adoption must find the
original obligation through the failed adoption, teach its proxy our own projected creates, and not re-revert a
kept receipt that no longer holds anything."""
from __future__ import annotations

import json
from types import SimpleNamespace
from uuid import uuid4

from hue_bridge_ui.core.address import Class
from hue_bridge_ui.core.receipts import OpKind
from tests.e2e import test_p4d_rig_restore as mod
from tests.importer.conftest import IRig
from tests.importer.test_import_settle_and_retire import _kept


def test_obligation_walks_back_through_a_failed_adoption(tmp_path) -> None:  # type: ignore[no-untyped-def]
    root = tmp_path
    first, failed = root / str(uuid4()), root / str(uuid4())
    (first / "e2e").mkdir(parents=True)
    (first / "e2e" / "p4d-canary.jsonl").write_text("")
    (failed / "e2e").mkdir(parents=True)
    (first / "adopted").write_text(json.dumps({"by": failed.name}))
    assert mod._obligation(root, failed.name) == first
    assert mod._obligation(root, first.name) == first


def test_proxy_learns_projected_creates_and_spent_receipt_is_skipped(irig: IRig) -> None:
    iid, r = _kept(irig)
    proxy = SimpleNamespace(index=SimpleNamespace(by={}))
    mod._explain_ours(proxy, irig.w)
    made = {(o.addr.cls, o.addr.id) for o in r.ops if o.kind is OpKind.create}
    assert made and made <= {(c, i) for (_b, c, i) in proxy.index.by}
    assert mod._still_holds(irig.w, iid, r.receipt_id)
    gone = next(o.addr.id for o in r.ops if o.kind is OpKind.adopt and o.addr.cls is Class.rules)
    irig.rb.dump["rules"].pop(gone)
    irig.w.revert(r.receipt_id, principal="ace", force=True, confirm=f"force {r.receipt_id}")
    assert not mod._still_holds(irig.w, iid, r.receipt_id)  # a second adoption must not re-revert it
