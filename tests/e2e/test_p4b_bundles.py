"""bundles E2E: resourcelink bundles, on the compiler rig (`crig`).

    every golden installs with its bundle; the bundle read back from the bridge links exactly the receipt's
    created set; uninstall removes everything the install made (bundle first), the touched set byte-equal;
    a canary resourcelink naming one of our rules -> uninstall refuses REVERSE_REF_LINK, nothing changed;
    the canary link removed -> uninstall succeeds.

    pytest tests/e2e/test_p4b_bundles.py -q                                                       # offline (RuleBridge)
    scripts/rig_coordinator.py start <uuid> --web-key ... --canary-key ... -- tests/e2e/test_p4b_bundles.py --proxy

Writes: Hue Bridge UI installs (light 8 / group 82, exactly the goldens' own) and one canary resourcelink (the
`hue_bridge_ui#canary` key's, created and deleted by the rig's ledgered planter). Nothing foreign is touched.

Session line (terminal + completion record): `bundles N/N exact; reverse-ref refusal as expected; byte-equal`.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from hue_bridge_ui.core.address import Class, Resource, canonical
from hue_bridge_ui.core.receipts import OpKind, Receipt, landed_create
from hue_bridge_ui.core.tag import recorded_tag, tag_of
from hue_bridge_ui.model.automation import Automation, Behavior, Button, SetGroup, SetVirtual, Virtual
from hue_bridge_ui.writer.errors import WriteRefused
from tests.compiler.conftest import LiveStage, OfflineStage, Rig, crig  # noqa: F401  (crig: the compiler rig)
from tests.compiler.harness import GROUP, RESULTS as CRESULTS, bundle_mismatch, load_goldens, run_golden

GOLDENS = load_goldens()
CLASSES = ("rules", "sensors", "schedules", "resourcelinks", "scenes")
_CASES = ("goldens", "reverse_ref_link")


def _p4b() -> dict[str, Any]:
    out: dict[str, Any] = CRESULTS.setdefault("p4b", {"bundles": [], "cases": {}})
    return out


def _ids(rig: Rig) -> dict[str, list[str]]:
    full = rig.proxy.reader.full()  # the proxy's own read-only client: still open after the rig's exit path
    return {c: sorted(full.get(c) or {}) for c in CLASSES}


def _left(rig: Rig, receipt: Receipt) -> list[str]:
    """The creates of `receipt` still on the bridge AS ITS OWN (live tag = the recorded tag)."""
    full = rig.w.reader.full()
    out = []
    for o in receipt.ops:
        body = (full.get(o.addr.cls.value) or {}).get(o.addr.id) if landed_create(o) else None
        if body is not None and tag_of(Resource(o.addr.cls, o.addr.id, body)) == recorded_tag(o):
            out.append(canonical(o.addr.resource))
    return out


@pytest.fixture(scope="module", autouse=True)
def p4b_session(crig: Rig) -> Iterator[None]:  # noqa: F811
    """Grades the file once every case ran: the rig's exit path first (idempotent; it restores light 8, sweeps,
    cleans the canary ledger), then the session line, then (live, coordinator) the completion record."""
    pre = _ids(crig)
    res = _p4b()
    res.update(tier=crig.tier, pid=os.getpid(), goldens=len(GOLDENS))
    yield
    ep = CRESULTS.get("_exit_path")
    if ep is not None:
        ep()
    post = _ids(crig)
    diff = {c: {"added": sorted(set(post[c]) - set(pre[c])), "removed": sorted(set(pre[c]) - set(post[c]))}
            for c in CLASSES}
    res["id_diff"] = {c: d for c, d in diff.items() if d["added"] or d["removed"]}
    exact = sum(1 for b in res["bundles"] if b["exact"] and b["gone"] == [])
    clean = (res["id_diff"] == {} and CRESULTS.get("unexplained") == [] and not CRESULTS.get("signal") and not CRESULTS.get("standins_left")
             and not any(str(x).startswith("FAILED") for x in CRESULTS.get("swept") or []))
    green = (exact == len(GOLDENS) == len(res["bundles"]) and set(res["cases"]) == set(_CASES)
             and all(res["cases"].values()) and clean)
    line = (f"bundles {exact}/{len(GOLDENS)} exact; reverse-ref refusal "
            f"{'as expected' if res['cases'].get('reverse_ref_link') else 'NOT as expected'}; "
            f"{'byte-equal' if clean and exact == len(res['bundles']) else 'NOT byte-equal'}; "
            f"unexplained={len(CRESULTS.get('unexplained') or [])}; tier={crig.tier}")
    res.update(line=line, passed=green, restored=clean)
    print(f"\nP4B {line}\nP4B {json.dumps({k: v for k, v in res.items() if k != 'bundles'}, sort_keys=True)}",
          flush=True)
    record = os.environ.get("HUE_BRIDGE_UI_RIG_COMPLETION_RECORD")
    if green and crig.tier == "live" and record and os.environ.get("HUE_BRIDGE_UI_RIG_RESTORE_ONLY") != "1":
        Path(record).write_text(json.dumps({"run": os.environ.get("HUE_BRIDGE_UI_COORDINATOR_RUN"), "tier": "live",
                                            "selection": "p4b_bundles", "passed": True, "restored": True,
                                            "bundles": exact, "goldens": len(GOLDENS), "line": line}))
        os.chmod(record, 0o600)
    assert green, line


def test_goldens_install_with_an_exact_bundle(crig: Rig) -> None:  # noqa: F811
    """Every golden once: install -> the bundle read back links exactly the receipt's created set -> fire ->
    expect -> uninstall -> every create of the install gone (by live tag)."""
    live = crig.tier == "live"
    failures = []
    for g in GOLDENS:
        name = g["_file"].removesuffix(".json")
        seen: dict[str, Any] = {"mismatch": "never installed", "receipt": None}

        def on_installed(receipt: Receipt) -> None:
            seen["receipt"] = receipt
            seen["mismatch"] = bundle_mismatch(crig.w, receipt)
            if seen["mismatch"] is not None:
                raise AssertionError(seen["mismatch"])

        r = run_golden(crig.stage, crig.backend, g, live=live, on_installed=on_installed)
        rec = seen["receipt"]
        gone = _left(crig, rec) if rec is not None else ["<no install>"]
        row = {"golden": name, "exact": seen["mismatch"] is None, "ok": r.ok, "gone": gone,
               "links": next((len(o.post_image.get("links") or []) for o in (rec.ops if rec else ())
                              if o.addr.cls is Class.resourcelinks and o.post_image), 0),
               "error": r.error or (seen["mismatch"] or "")}
        _p4b()["bundles"].append(row)
        print(f"P4B-GOLDEN {json.dumps(row, sort_keys=True)}", flush=True)
        if not (row["exact"] and r.ok and gone == []):
            failures.append(row)
    _p4b()["cases"]["goldens"] = not failures
    assert not failures, failures


@contextmanager
def _foreign_link(crig: Rig, target: str) -> Iterator[str]:  # noqa: F811
    """A foreign resourcelink naming one of ours (`target`, e.g. `/sensors/7`), removed when the block exits: live,
    the canary key's own through the planter's exempt `temporary()` (ledgered: nothing pre-existing is touched);
    offline, another app's."""
    body = {"name": "hue_bridge_ui p4b xref", "description": "hue_bridge_ui p4b canary bundle", "type": "Link",
            "classid": 10011, "recycle": False, "links": [target]}
    if isinstance(crig.stage, LiveStage):
        with crig.stage.planter.temporary("resourcelinks", body) as lid:
            yield lid
        return
    assert isinstance(crig.stage, OfflineStage)
    links = crig.stage.rb.dump.setdefault("resourcelinks", {})
    lid = str(max((int(i) for i in links if i.isdigit()), default=0) + 1)
    links[lid] = {**body, "owner": "foreign-key"}
    try:
        yield lid
    finally:
        links.pop(lid, None)


def _refusal(crig: Rig, receipt: Receipt, lid: str, target: str) -> dict[str, Any]:
    """Uninstall while the foreign link `lid` names `target`: REVERSE_REF_LINK naming that bundle, no write."""
    before = crig.w.reader.full()
    n = len(crig.proxy.lines)
    with pytest.raises(WriteRefused) as e:
        crig.backend.uninstall(receipt)
    after = crig.w.reader.full()
    detail, sent = str(e.value.detail), len(crig.proxy.lines) - n
    unchanged = all(before.get(c) == after.get(c) for c in ("rules", "sensors", "resourcelinks"))
    ok = (e.value.reason == "reverse_ref_link" and f"resourcelinks/{lid}" in detail and target in detail
          and unchanged and sent == 0)
    return {"target": target, "reason": e.value.reason, "detail": detail, "unchanged": unchanged,
            "proxy_lines_during_refusal": sent, "ok": ok}


def test_foreign_link_to_ours_refuses_uninstall_then_link_removed_uninstall_succeeds(crig: Rig) -> None:  # noqa: F811
    """Measured on Middle (2026-11-03): the bridge refuses a second resourcelink naming a rule our bundle
    already links (error 7 `invalid value, for parameter, links`; no rule sits in two links on the baseline), while a
    sensor may sit in several links. So: try our rule first and record the bridge's answer (a refusal there is the
    bridge itself keeping another app's link off our rules); then link our memory sensor and require
    REVERSE_REF_LINK. Uninstall succeeds once the canary link is gone."""
    from tests.harness.canary import CanaryError
    _p4b()["cases"]["reverse_ref_link"] = False
    sw = crig.stage.plant("xref", "CLIPSwitch")
    src = Automation("p4bxref", "p4b xref", (Behavior(Button(sw, 1), (SetVirtual("@m", 1),)),),
                     virtuals=(Virtual("m"),))
    receipt = crig.backend.install(crig.backend.compile(src, crig.backend.view(crig.w.bridge_id)))
    try:
        assert bundle_mismatch(crig.w, receipt) is None
        made = {o.addr.cls: f"/{o.addr.cls.value}/{o.addr.id}" for o in receipt.ops
                if o.kind is OpKind.create and o.addr.cls is not Class.resourcelinks}
        rows: dict[str, Any] = {}
        try:
            with _foreign_link(crig, made[Class.rules]) as lid:
                rows["rule"] = _refusal(crig, receipt, lid, made[Class.rules])
        except CanaryError as e:  # the bridge would not take the link at all: nothing to refuse, nothing created
            rows["rule"] = {"target": made[Class.rules], "bridge_refused_link": str(e)[:200], "ok": True}
        with _foreign_link(crig, made[Class.sensors]) as lid:
            rows["sensor"] = _refusal(crig, receipt, lid, made[Class.sensors])
        _p4b()["refusal"] = rows
        assert rows["rule"]["ok"] and rows["sensor"]["ok"], rows
        crig.backend.uninstall(receipt)  # the canary links are gone: the uninstall goes through
        left = _left(crig, receipt)
        assert left == [], left
        _p4b()["cases"]["reverse_ref_link"] = True
    finally:
        if _left(crig, receipt):
            crig.backend.uninstall(receipt)  # the foreign link was removed on leaving its block
        errs = crig.stage.cleanup()  # the stand-in switch (and, live, anything else the planter still holds)
        assert not errs, errs
