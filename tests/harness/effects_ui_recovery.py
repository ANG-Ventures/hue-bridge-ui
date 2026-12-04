"""Durable cleanup shared by the UI gate and coordinator adoption (no browser dependency)."""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

from hue_bridge_ui.backend.hue_v1_rules import HueV1RulesBackend
from hue_bridge_ui.bridge.client import DEFAULT_CA, keyfile_from_env
from hue_bridge_ui.control.sequence import SequenceService
from hue_bridge_ui.core.address import Address
from hue_bridge_ui.core.receipts import OpKind, Receipt, landed_create
from hue_bridge_ui.stream.service import open_engine, stop_all_verdict
from hue_bridge_ui.stream.transport import failure_cause
from hue_bridge_ui.writer.errors import WriteRefused
from hue_bridge_ui.writer.allowlist import Allowlist
from hue_bridge_ui.writer.v2 import CFG
from hue_bridge_ui.writer.writer import BridgeWriter, Op, Plan
from tests.e2e.probes_effects import B, Probe


def ui_journal_present(product_dir: Path) -> bool:
    """The scratch product writes v1 (sequences) to journal.jsonl and v2 (effect configs) to host_ops.jsonl.
    Either one means it may have left bridge state: a live run failed before any v1 write and left a config
    that a journal.jsonl-only guard skipped."""
    return any((product_dir / name).exists() for name in ("journal.jsonl", "host_ops.jsonl"))


def recover_ui(p: Probe) -> None:
    state = p.evidence.parent / "ui-product"
    if not ui_journal_present(state / B):
        return
    metadata = state / "container.json"
    if metadata.exists():
        name = json.loads(metadata.read_text())["name"]
        result = subprocess.run(["docker", "inspect", "--format", "{{.State.Running}}", name], capture_output=True,
                                text=True, check=False)
        if result.returncode == 0 and result.stdout.strip() == "true":
            raise RuntimeError("UI scratch container still running; adoption cannot race it")
    port = int(p.w._session._base.rsplit(":", 1)[1])
    ca = p.px.log_path.parent / "proxy-pki/test-root.pem"
    writer = BridgeWriter.open(p.ip, B, keyfile_from_env(B, os.environ),
        journal=state / B / "journal.jsonl", db=state / B / "receipts.db",
        allowlist=Allowlist.from_env(), ca_path=Path(os.environ.get("HUE_BRIDGE_UI_CA") or DEFAULT_CA),
        write_via=("127.0.0.1", port, ca))
    pair = None
    try:
        pair = open_engine(writer, state / B, state / B / "receipts.db", os.environ)
        assert pair is not None
        v2, eng = pair
        eng.stop_all("system:stop-all")
        for debt in eng.restoration_debts():
            op_id, light = debt["op_id"], debt["light"]
            try:
                retry = eng.restore_obligation(op_id, light, "system:stop-all")
            except Exception as error:
                diagnostic = failure_cause(error)
                if isinstance(error, WriteRefused):
                    diagnostic += f" code={error.code.value} reason={error.reason}"
                p.save("ui-restore-retry", {"op_id": op_id, "light": light, "error": diagnostic})
                raise RuntimeError(f"UI restore retry {op_id}-{light}: {diagnostic}") from None
            p.save("ui-restore-retry", retry)
            if retry["result"] != "ok":
                raise RuntimeError(f"UI restore retry {op_id}-{light}: failed; debt retained")
        assert not stop_all_verdict(eng), stop_all_verdict(eng)
        backend = HueV1RulesBackend({B: writer})
        service = SequenceService(backend, {B: eng})
        for receipt in service.backend.inspect(B):
            if not isinstance(receipt, Receipt):
                continue
            for op in receipt.ops:
                if landed_create(op):
                    p.px.index.by[(B, op.addr.cls, op.addr.id)] = receipt
        backend.reap_partial(B)
        for row in service.sequences(B):
            service.uninstall_sequence(B, row["receipt_id"], "ace")
        assert not stop_all_verdict(eng), stop_all_verdict(eng)
        for _, cls, cid, rid in v2.store.created_rows():
            if cls != CFG.value:
                continue
            config_receipt = v2.store.receipt(rid)
            assert config_receipt is not None
            p.px.index.by[(B, CFG, cid)] = config_receipt
            live = next((c for c in eng._configs() if c["id"] == cid), None)
            if live is None:
                continue
            assert live.get("status") != "active", "never delete a running configuration"
            v2.execute(Plan(B, "fx:cfg:gc", (Op(OpKind.delete, Address(CFG, cid),
                                               expect_tag=eng._tag_of(live)),)), principal="system:stop-all",
                       confirm=f"delete /clip/v2/resource/entertainment_configuration/{cid}")
    finally:
        if pair is not None:
            pair[0].close()
        writer.close()
