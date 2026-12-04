"""Live id-reuse drill: the bridge hands a freed id to someone else, and no
automation of ours judges, writes, disables or deletes it.

  1  install A (memory sensor + rule); uninstall it: both ids are free
  2  the CANARY key (foreign to Hue Bridge UI) creates a CLIP sensor and a DISABLED rule; the bridge reuses
     A's ids for them (asserted: no reuse = the drill proves nothing, so it fails)
  3  A's receipt still names those ids. Marked cleanup_pending, then reap / drift / inspect run, and a
     direct delete with A's recorded tag is attempted: nothing is written to the foreign resources
  4  the canary deletes its resources; install B, which takes the ids; A's stale receipt is reaped
     again: B is untouched; B uninstalls cleanly

Fenced: the canary resources are created and deleted by the exempt planter (tests/harness/canary.py);
this file sends no request itself. The foreign rule is disabled and has no action. Ours
writes only its own memory sensor and group 82 (light 8). Runs offline and live
(`--mode acceptance`, with test_goldens.py so the rig's session verdict still sees every golden).
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest

from hue_bridge_ui.core.address import Address, Class, Resource
from hue_bridge_ui.core.receipts import OpKind, Receipt
from hue_bridge_ui.core.tag import recorded_tag, tag_of
from hue_bridge_ui.model.automation import Automation, Behavior, SetVirtual, Virtual, VirtualValue
from hue_bridge_ui.writer.errors import WriteRefused
from hue_bridge_ui.writer.writer import Op, Plan
from tests.compiler.conftest import Rig


@contextmanager
def _foreign(rig: Rig, cls: str, body: dict[str, Any]) -> Iterator[str]:
    """One foreign resource for the block. Live: created AND deleted by the exempt canary planter
    (`temporary`); this file sends no request itself."""
    st: Any = rig.stage
    if rig.tier == "live":
        with st.planter.temporary(cls, body) as rid:
            yield str(rid)
        return
    assert rig.fb is not None
    used = [int(k) for k in rig.fb.dump[cls] if k.isdigit()]
    rid = str(max(used, default=0) + 1)  # the fake's allocator
    rig.fb.dump[cls][rid] = {**body, "state": {"status": 0, "lastupdated": "none"}} if cls == "sensors" else \
        {**body, "owner": "canary-owner", "created": "2026-10-31T00:00:00", "recycle": False}
    try:
        yield rid
    finally:
        rig.fb.dump[cls].pop(rid, None)


def _ids(rec: Receipt) -> dict[Class, str]:
    return {o.addr.cls: o.addr.id for o in rec.ops if o.kind is OpKind.create}


def _mutations(rig: Rig, addrs: set[str], since: int) -> list[str]:
    return [f"{ln.method} {ln.addr}" for ln in rig.proxy.lines[since:] if ln.method in ("PUT", "DELETE", "POST")
            and any(ln.addr == a or ln.addr.startswith(a + "/") for a in addrs)]


def test_reused_ids_are_never_touched(crig: Rig) -> None:
    be, w, st = crig.backend, crig.w, crig.stage
    t0 = time.monotonic()
    sid = st.plant("reuse", "CLIPGenericStatus")
    src = Automation("reuse", "Reuse drill", (Behavior(VirtualValue(sid, 7), (SetVirtual("@m", 1),)),),
                     virtuals=(Virtual("m"),))
    a = be.install(be.compile(src, be.view(w.bridge_id)))
    ida = _ids(a)
    be.uninstall(a)
    stand = {"name": "hue_bridge_ui canary reuse", "type": "CLIPGenericStatus", "modelid": "HueBridgeUIStandIn",
             "swversion": "1.0", "manufacturername": "hue-bridge-ui-test", "uniqueid": f"hue-bridge-ui-reuse-{time.time_ns()}"}
    with _foreign(crig, "sensors", stand) as fs, _foreign(crig, "rules", {
            "name": "hue_bridge_ui canary reuse", "status": "disabled",
            "conditions": [{"address": f"/sensors/{fs}/state/status", "operator": "eq", "value": "99"}],
            "actions": [{"address": f"/sensors/{fs}/state", "method": "PUT", "body": {"status": 98}}]}) as fr:
        reused = {c: i for c, i in ((Class.sensors, fs), (Class.rules, fr)) if ida.get(c) == i}
        print(f"\nR5 ID-REUSE DRILL ({crig.tier}): A created sensors/{ida[Class.sensors]} rules/{ida[Class.rules]}; "
              f"after uninstall the canary got sensors/{fs} rules/{fr}; reused {sorted(c.value for c in reused)}")
        assert reused, "the bridge reused no id: this drill proves nothing"
        watch = {f"/{c.value}/{i}" for c, i in reused.items()}
        n0 = len(crig.proxy.lines)
        # A's stale receipt, marked for cleanup, then every path that judges or writes a resource
        w.annotate(a.receipt_id, {"cleanup_pending": True})
        be.reap_partial(w.bridge_id)
        be.check_drift(w.bridge_id)
        listed = [x.receipt_id for x in be.inspect(w.bridge_id) if isinstance(x, Receipt)]
        assert a.receipt_id not in listed, "A is uninstalled and nothing on the bridge carries its tags"
        refused = []
        for c, i in reused.items():
            tag = recorded_tag(next(o for o in a.ops if o.kind is OpKind.create and o.addr.cls is c))
            with pytest.raises(WriteRefused) as e:
                w.execute(Plan(w.bridge_id, "drill", (Op(OpKind.delete, Address(c, i), expect_tag=tag),)),
                          principal="ace", confirm=f"delete /{c.value}/{i}")
            refused.append(f"{c.value}/{i}: {e.value.reason}")
        assert all("identity_mismatch" in x for x in refused), refused
        bad = _mutations(crig, watch, n0)
        assert bad == [], f"a write reached a reused id: {bad}"
        for c, i in reused.items():
            body = (w.reader.full().get(c.value) or {}).get(i)
            assert body is not None and tag_of(Resource(c, i, body)) is None, f"{c.value}/{i} changed"
        print(f"ID-REUSE DRILL: A cleanup_pending + reap + drift + inspect + tagged delete -> "
              f"{len(crig.proxy.lines) - n0} proxy lines, {len(bad)} writes at {sorted(watch)}; refused {refused}")
    # B takes the freed ids; A's stale receipt is reaped again and B is untouched
    b = be.install(be.compile(Automation("reuseb", "Reuse B", (Behavior(VirtualValue(sid, 7),
                                                                           (SetVirtual("@m", 2),)),),
                                         virtuals=(Virtual("m"),)), be.view(w.bridge_id)))
    idb = _ids(b)
    shared = {f"/{c.value}/{i}" for c, i in idb.items() if ida.get(c) == i}
    n1 = len(crig.proxy.lines)
    w.annotate(a.receipt_id, {"cleanup_pending": True})
    be.reap_partial(w.bridge_id)
    be.check_drift(w.bridge_id)
    stale = _mutations(crig, shared, n1)
    n_stale = len(crig.proxy.lines) - n1
    assert stale == [], stale
    live = w.reader.full()
    for c, i in idb.items():
        assert i in (live.get(c.value) or {}), f"B's {c.value}/{i} was deleted by A's stale reap"
    be.uninstall(b)
    print(f"ID-REUSE DRILL: B got {sorted(f'{c.value}/{i}' for c, i in idb.items())} "
          f"(shared with A: {sorted(shared)}); A's stale reap -> {len(stale)} writes at them "
          f"({n_stale} proxy lines in all), "
          f"B intact, B uninstalled; {time.monotonic() - t0:.2f}s")
