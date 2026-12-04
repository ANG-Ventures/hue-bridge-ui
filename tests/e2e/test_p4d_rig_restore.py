"""P4D restart cleanup: verify nonce-bound originals before reverting only this run's creates."""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

from hue_bridge_ui.backend.hue_v1_rules import HueV1RulesBackend
from hue_bridge_ui.core.address import Class
from hue_bridge_ui.core.receipts import OpKind
from hue_bridge_ui.importer import flow
from hue_bridge_ui.writer.writer import BridgeWriter
from tests.e2e.conftest import LiveRig
from tests.harness.canary import CanaryPlanter
from tests.harness.coordinator import RESTORE_RECORD, require_owner, save
from tests.harness.p4c_recovery import normalise
from tests.harness.snapshot import snapshot


def _ledger_deleted(ledger: Path) -> frozenset[tuple[str, str]]:
    """The (cls, id)s this planter's fsynced ledger records as created by it and then deleted."""
    made: set[tuple[str, str]] = set()
    gone: set[tuple[str, str]] = set()
    if not ledger.exists():
        return frozenset()
    for line in ledger.read_text(encoding="utf-8").splitlines():
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        key = (str(rec.get("cls")), str(rec.get("id")))
        if rec.get("op") == "created":
            made.add(key)
        elif rec.get("op") == "deleted" and key in made:
            gone.add(key)
    return frozenset(gone)


def _obligation(root: Path, adopts: str) -> Path:
    """The run that owns the p4d obligation: `adopts`, or (a failed adoption of it was itself adopted) the run
    whose `adopted` marker names it, walked back until a run holding the planter ledger (as p4c does)."""
    import uuid
    old = root / str(uuid.UUID(adopts))
    seen: set[str] = set()
    while not (old / "e2e" / "p4d-canary.jsonl").is_file():
        if old.name in seen:
            raise RuntimeError("cyclic p4d adoption history")
        seen.add(old.name)
        parents = [m.parent for m in root.glob("*/adopted") if json.loads(m.read_text()).get("by") == old.name]
        if len(parents) != 1:
            raise RuntimeError("p4d adoption has no unique original obligation")
        old = parents[0]
    return old


# The committed Middle baseline (rig-move evidence README) an unplanted adoption is proven against when
# the run died before it wrote its own pre-snapshot.
MIDDLE_BASELINE = {"rules": 128, "sensors": 44, "scenes": 95, "schedules": 8, "resourcelinks": 14, "groups": 15}
MIDDLE_LIGHT = {"on": False, "bri": 254, "ct": 350}


def _unplanted(root: Path, adopts: str) -> Path | None:
    """The original run when the whole adoption chain died BEFORE its planter wrote anything: no p4d-canary.jsonl and
    no pending intent anywhere in it. Its obligation is empty, not missing. None otherwise."""
    import uuid
    old = root / str(uuid.UUID(adopts))
    if not old.is_dir():  # missing evidence is not an empty obligation
        raise RuntimeError(f"p4d adoption: run dir {old.name} does not exist")
    seen: set[str] = set()
    while True:
        if (old / "e2e" / "p4d-canary.jsonl").is_file() or any(old.glob("pending-*.json")):
            return None
        if old.name in seen:
            return None
        seen.add(old.name)
        parents = [m.parent for m in root.glob("*/adopted") if json.loads(m.read_text()).get("by") == old.name]
        if len(parents) > 1:
            return None
        if not parents:
            return old
        old = parents[0]


def _restore_unplanted(current: Path, old: Path, reader: Any) -> None:
    """Prove "nothing to restore" for an unplanted run: a fresh read equals its own normalised pre-snapshot if it wrote
    one, else the committed Middle baseline (counts, test light, nothing tagged). Any difference refuses."""
    from hue_bridge_ui.core.address import Class, Resource
    from hue_bridge_ui.core.tag import tag_of
    from tests.e2e.conftest import TEST_LIGHT
    (current / RESTORE_RECORD).unlink(missing_ok=True)
    full = reader.full()
    if (old / "bridge-before.json").is_file():
        prestate = json.loads((old / "bridge-before.json").read_text())
        if prestate.get("normaliser_version") != 3:
            raise RuntimeError("unproven:legacy_prestate")
        baseline = normalise(reader.tokenise(reader.schedule_generations(prestate, "")))
        if normalise(snapshot(reader)) != baseline:
            raise RuntimeError("p4d unplanted adoption: bridge differs from the run's pre-snapshot")
    else:
        counts = {cls: len(full[cls]) for cls in MIDDLE_BASELINE}
        if counts != MIDDLE_BASELINE:
            raise RuntimeError(f"p4d unplanted adoption: counts {counts} are not the Middle baseline")
        state = full["lights"][TEST_LIGHT]["state"]
        if {k: state.get(k) for k in MIDDLE_LIGHT} != MIDDLE_LIGHT:
            raise RuntimeError("p4d unplanted adoption: test light is not at the Middle baseline")
    tagged = sorted(f"{cls}/{rid}" for cls in MIDDLE_BASELINE for rid, body in full[cls].items()
                    if tag_of(Resource(Class(cls), rid, body)) is not None
                    or str(body.get("modelid", "")).startswith("HueBridgeUI"))
    if tagged:
        raise RuntimeError(f"p4d unplanted adoption: tagged resources left {tagged}")
    save(current / RESTORE_RECORD, {"run": current.name, "adopts": old.name, "unplanted": True,
                                    "normaliser_version": 3})


def _explain_ours(proxy: Any, w: BridgeWriter) -> None:
    """A fresh proxy knows only creates IT forwarded: teach it every create the adopted writer's projection still
    holds, so the product's own revert DELETEs are explained (the probes_effects recovery does the same)."""
    from hue_bridge_ui.core.address import Class
    for bridge, cls, rid, receipt_id in w.store.created_rows():
        r = w.store.get(receipt_id)
        if r is not None:
            proxy.index.by[(bridge, Class(cls), rid)] = r


def _still_holds(w: BridgeWriter, import_id: str, receipt_id: str) -> bool:
    """The kept trial's receipt still binds an original of its import, or still has a create projected."""
    if any((h := w.store.adoption(b, Class(c), i)) is not None and h.adopt is not None
           and h.adopt.import_id == import_id for b, c, i, _ in w.store.adopted_rows()):
        return True
    return any(rid == receipt_id for _, _, _, rid in w.store.created_rows())


@pytest.mark.skipif(os.environ.get("HUE_BRIDGE_UI_RIG_RESTORE_ONLY") != "1", reason="coordinator adoption only")
def test_p4d_restore(p2: LiveRig, monkeypatch: pytest.MonkeyPatch) -> None:
    current = require_owner(p2.ip, p2.bridge_id)
    assert current is not None and p2.proxy is not None
    active = json.loads((current.parent / "active.json").read_text())
    if (unplanted := _unplanted(current.parent, str(active["adopts"]))) is not None:
        _restore_unplanted(current, unplanted, p2.w.reader)
        assert not p2.proxy.unexplained()
        return
    old = _obligation(current.parent, str(active["adopts"]))
    ledger = old / "e2e" / "p4d-canary.jsonl"
    cp = CanaryPlanter(p2.ip, p2.bridge_id, p2.canary_key, ca=p2.ca, port=p2.port, ledger=ledger)
    try:
        cp.adopt()
        baseline = json.loads((old / "bridge-before.json").read_text())
        if baseline.get("normaliser_version") != 3:
            raise RuntimeError("unproven:legacy_prestate")
        monkeypatch.setenv("HUE_BRIDGE_UI_IMPORT_BRIDGES", p2.bridge_id)
        p2.proxy.import_canary_check = lambda a: (a.cls.value, a.id) in cp.rows and cp._own(a.cls.value, a.id) is not None
        p2.proxy.journal = old / "e2e" / "journal" / "j.jsonl"
        with_writer = BridgeWriter.open(p2.ip, p2.bridge_id, p2.web_key,
            journal=p2.proxy.journal, db=old / "e2e" / "state.db", allowlist=p2.w.allowlist,
            ca_path=p2.ca, port=p2.port,
            salt=Path(os.environ["HUE_BRIDGE_UI_TOKEN_SALT_FILE"]).read_bytes().strip()
                 if os.environ.get("HUE_BRIDGE_UI_TOKEN_SALT_FILE") else b"",
            write_via=("127.0.0.1", p2.proxy_port, p2.proxy_ca))
        try:
            raw = p2.canary_key.read_text().strip()
            with_writer.reader.learn_aliases([raw])
            p2.proxy.reader.learn_aliases([raw])
            # Every adoption is an original in THIS planter ledger and still has its nonce, or an
            # original this planter's ledger records as created then deleted and that a fresh GET finds absent:
            # the product release ends that binding with no write (`original_absent`).
            gone = _ledger_deleted(ledger)
            from hue_bridge_ui.core.address import Address, Class
            for _, cls, rid, _ in with_writer.store.adopted_rows():
                if (cls, rid) in cp.rows and cp._own(cls, rid) is not None:
                    continue
                if (cls, rid) in gone and with_writer._read(Address(Class(cls), rid)) is None:
                    continue
                raise RuntimeError("p4d recovery adoption is not a live nonce-owned canary")
            _explain_ours(p2.proxy, with_writer)
            be = HueV1RulesBackend({p2.bridge_id: with_writer})
            be.reap_partial(p2.bridge_id)
            for iid, bid, state in with_writer.store.imports():
                if bid != p2.bridge_id:
                    raise RuntimeError("p4d recovery other bridge")
                if state in ("diffed", "trial"):
                    flow.restore(be, bid, iid)
                elif state == "kept":
                    record = with_writer.store.import_record(iid)
                    assert record is not None
                    receipt = str(record[2]["receipt_id"])
                    if not _still_holds(with_writer, iid, receipt):
                        continue  # an earlier adoption's product release already ended it
                    with_writer.revert(receipt, principal="ace", force=True, confirm=f"force {receipt}")
            if with_writer.store.adopted_rows():
                raise RuntimeError("p4d recovery still has adoptions")
            # The adopted run's test-light pre-state (its `p4d:fire` writes are separate receipts the import
            # revert never touches): put back and read back, and make THIS run's exit restore to it too.
            from hue_bridge_ui.core.address import Address, Class
            from hue_bridge_ui.writer.writer import Op, Plan, light_signature, restore_state
            from tests.e2e.conftest import PRE_STATE, TEST_LIGHT
            old_pre = json.loads((old / "e2e" / PRE_STATE).read_text())
            if old_pre.get("light") != TEST_LIGHT:
                raise RuntimeError("p4d recovery light pre-state is not the test light's")
            # Before the first restoration write: even a failed readback exits to the adopted pre-state,
            # never the post-crash state the new fixture happened to read at setup.
            save(p2.tmp / PRE_STATE, old_pre)
            if light_signature(with_writer.reader.get_class(f"lights/{TEST_LIGHT}")["state"]) \
                    != light_signature(old_pre["state"]):
                with_writer.execute(Plan(p2.bridge_id, "e2e:restore", (Op(
                    OpKind.modify, Address(Class.lights, TEST_LIGHT, ("state",)), restore_state(old_pre["state"]),
                    expect_tag=None),)), principal="ace")
            if light_signature(with_writer.reader.get_class(f"lights/{TEST_LIGHT}")["state"]) \
                    != light_signature(old_pre["state"]):
                raise RuntimeError("p4d recovery test light not back at the adopted run's pre-state")
        finally:
            with_writer.close()
        if errors := cp.cleanup():
            raise RuntimeError("p4d cleanup: " + "; ".join(errors))
        # Fresh whole-bridge equality, not just a cleared ledger.
        p2.w.reader.full()
        baseline = normalise(p2.w.reader.tokenise(p2.w.reader.schedule_generations(baseline, "")))
        assert normalise(snapshot(p2.w.reader)) == baseline
        assert not p2.proxy.unexplained()
        save(current / RESTORE_RECORD, {"run": current.name, "adopts": old.name,
                                        "canary_readback": True, "normaliser_version": 3})
    finally:
        cp._http.close()
