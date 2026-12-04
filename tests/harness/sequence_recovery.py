"""Adoption of B-gate product journals, before the probe ledger restores its own oracle."""
from __future__ import annotations

import json
from pathlib import Path

from hue_bridge_ui.backend.hue_v1_rules import HueV1RulesBackend
from hue_bridge_ui.bridge.client import keyfile_from_env
from hue_bridge_ui.control.sequence import SequenceService
from hue_bridge_ui.stream.engine import StreamEngine
from hue_bridge_ui.writer.v2 import V2Writer
from hue_bridge_ui.writer.writer import BridgeWriter
from hue_bridge_ui.core.receipts import landed_create
from tests.harness.recording_proxy import RecordingProxy


def recover_sequences(probe_writer: BridgeWriter, root: Path, *, via: tuple[str, int, Path] | None = None,
                      proxy: RecordingProxy | None = None) -> list[str]:
    """Only sequence-<rep> dirs below THIS coordinator run; same durable product receipt files.

    A dead process releases the journals' flocks; a live owner refuses. No tag-only deletion.
    Every write is through the product writer/service, not harness-side invented inverses.
    """
    actions: list[str] = []
    # Reader/session carry the same protected key path and allowlists as the probe writer.
    for directory in sorted(root.glob("sequence-*")):
        if not directory.is_dir() or not (directory / "journal.jsonl").exists():
            continue
        marker = directory / "recovery-wiring.json"
        if not marker.exists():
            raise RuntimeError(f"sequence recovery wiring absent: {directory.name}")
        wiring = json.loads(marker.read_text())
        # The key comes from THIS process (an adopter's own staged keyfile): the dead run's staged dir is
        # removed with it, so the recorded path is provenance only (seen on a live adoption: FileNotFoundError).
        w = BridgeWriter.open(wiring["ip"], probe_writer.bridge_id, keyfile_from_env(probe_writer.bridge_id),
                              journal=directory / "journal.jsonl", db=directory / "receipts.db",
                              allowlist=probe_writer.allowlist, ca_path=Path(wiring["ca"]),
                              port=int(wiring["port"]), write_via=via)
        v2 = None
        try:
            if proxy is not None:
                for receipt_id, _, _ in w.store.all_rows():
                    receipt = w.store.get(receipt_id)
                    if receipt is not None:
                        for op in receipt.ops:
                            if landed_create(op):
                                proxy.index.by[(w.bridge_id, op.addr.cls, op.addr.id)] = receipt
            backend = HueV1RulesBackend({w.bridge_id: w})
            actions += backend.reap_partial(w.bridge_id)
            v2 = V2Writer.open(w, directory, directory / "receipts.db")
            eng = StreamEngine(v2, app_id=str(wiring["app_id"]), transport_factory=None)
            svc = SequenceService(backend, {w.bridge_id: eng})
            for row in svc.sequences(w.bridge_id):
                svc.uninstall_sequence(w.bridge_id, row["receipt_id"], "ace")
                actions.append(row["receipt_id"])
            if v2.store.open_ops(w.bridge_id):
                raise RuntimeError("sequence recovery left open ops")
        finally:
            if v2 is not None:
                v2.close()
            w.close()
    return actions
