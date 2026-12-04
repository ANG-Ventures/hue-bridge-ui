"""Effects page adapter over host engines and the bridge sequence service.

UI dismissals have their own durable store: never extend the build-1 host journal enum.
Closed restore obligations remain owned by Obligations, not StreamEngine.stop(). Both the engines and the
obligation seam are handed in by the runtime: hue_bridge_ui.control never imports hue_bridge_ui.stream.engine/service (their
graph reaches hue_bridge_ui.cleanup, forbidden to control by the import contract).
"""
from __future__ import annotations

import sqlite3
import threading
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Protocol

from hue_bridge_ui.core.receipts import Receipt
from hue_bridge_ui.model.effects import Candle, Effect, PaletteCycle
from hue_bridge_ui.model.effects import Sequence as SequenceSpec
from hue_bridge_ui.stream.journal import HostKind
from hue_bridge_ui.writer.errors import Code, WriteRefused


class SequenceService(Protocol):
    def stop(self, op_id: str, principal: str) -> dict[str, Any]: ...
    def restore(self, op_id: str, principal: str) -> dict[str, Any]: ...
    def sequences(self, bridge_id: str) -> list[dict[str, Any]]: ...
    def install_sequence(self, bridge_id: str, name: str, spec: SequenceSpec, principal: str) -> Receipt: ...
    def start_sequence(self, bridge_id: str, receipt_id: str, principal: str) -> dict[str, Any]: ...
    def uninstall_sequence(self, bridge_id: str, receipt_id: str, principal: str) -> Receipt: ...


class HostObligations(Protocol):
    """The host service's restore-obligation seam (hue_bridge_ui.runtime.ServiceObligations in production)."""
    def pending(self, eng: Any) -> list[dict[str, Any]]: ...
    def events(self, eng: Any) -> list[Mapping[str, Any]]: ...
    def restore(self, oid: str, principal: str) -> dict[str, Any]: ...
    def ack(self, oid: str, principal: str, why: str) -> None: ...


# A host engine (hue_bridge_ui.stream.engine.StreamEngine); typed Any so control does not import the stream graph.
StreamEngine = Any


class EffectsControl:
    def __init__(self, engines: Mapping[str, StreamEngine], db: Path, obligations: HostObligations,
                 sequences: SequenceService | None = None) -> None:
        self._engines = dict(engines)
        self._sequences = sequences
        self._obligations = obligations
        self._lock = threading.RLock()
        db.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(db, check_same_thread=False, isolation_level=None)
        self._db.execute("CREATE TABLE IF NOT EXISTS dismissed (op_id TEXT PRIMARY KEY, principal TEXT NOT NULL)")

    def close(self) -> None:
        self._db.close()

    def bridges(self) -> frozenset[str]:
        return frozenset(b for b, e in self._engines.items()
                         if b in e.v2.w.allowlist.writable and b in e.v2.w.allowlist.effects)

    def _engine(self, bridge_id: str) -> StreamEngine:
        if bridge_id not in self.bridges():
            raise WriteRefused(Code.OWNERSHIP, "bridge_not_effects", bridge_id)
        return self._engines[bridge_id]

    def _row(self, eng: StreamEngine, op_id: str) -> dict[str, Any]:
        row: dict[str, Any] | None = eng.v2.store.op(op_id)
        if row is None:
            raise WriteRefused(Code.MISSING, "unknown_op", op_id)
        # Both residencies use the host service's durable restore obligations.
        # The immutable host projection keeps the original failures. Overlay the current
        # obligations so a successful retry/ack is not presented as still needing restore.
        with eng._lock:
            pending = {o["light"]: o for o in self._obligations.pending(eng) if o["op_id"] == op_id}
            restored = {str(o["light"]) for o in self._obligations.events(eng)
                        if o.get("op_id") == op_id and o.get("event") == "restored"}
        if row["state"] == "closed":
            row["restore"] = {lid: "ok" if lid in restored else result
                              for lid, result in row.get("restore", {}).items()
                              if result != "failed" or lid in pending or lid in restored}
            row["unknown_owner"] = [lid for lid, o in pending.items() if o["outcome"] == "unknown_owner"]
        return row

    def ops(self) -> list[dict[str, Any]]:
        with self._lock:
            dismissed = {r[0] for r in self._db.execute("SELECT op_id FROM dismissed")}
        rows = []
        for eng in self._engines.values():
            ids = [str(r.payload["op_id"]) for r in eng.v2.journal.records()
                   if r.kind is HostKind.effect_intent and r.payload.get("bridge_id") == eng.bridge_id]
            for oid in ids:
                if oid not in dismissed:
                    rows.append(self._row(eng, oid))
        return rows

    def _find(self, op_id: str) -> StreamEngine:
        for eng in self._engines.values():
            if eng.v2.store.op(op_id) is not None:
                self._engine(eng.bridge_id)
                return eng
        raise WriteRefused(Code.MISSING, "unknown_op", op_id)

    def start(self, bridge_id: str, lights: tuple[str, ...], spec: Effect, principal: str) -> dict[str, Any]:
        eng = self._engine(bridge_id)
        if not isinstance(spec, (Candle, PaletteCycle)):
            raise WriteRefused(Code.SHAPE, "effect_spec", "host effect required")
        return self._row(eng, eng.start(spec, lights, principal))

    def stop(self, op_id: str, principal: str) -> dict[str, Any]:
        eng = self._find(op_id)
        row = self._row(eng, op_id)
        if row.get("residency") == "bridge":
            self._service(eng.bridge_id).stop(op_id, principal)
            return self._row(eng, op_id)
        eng.stop(op_id, principal)
        return self._row(eng, op_id)

    def restore(self, op_id: str, principal: str) -> dict[str, Any]:
        eng = self._find(op_id)
        with eng._lock:
            pending = [o for o in self._obligations.pending(eng) if o["op_id"] == op_id]
        if not pending:
            raise WriteRefused(Code.MISSING, "not_restorable", op_id)
        for obligation in pending:
            self._obligations.restore(obligation["id"], principal)
        return self._row(eng, op_id)

    def dismiss(self, op_id: str, principal: str) -> None:
        eng = self._find(op_id)
        with eng._lock:
            row = self._row(eng, op_id)
            if row["state"] != "closed":
                raise WriteRefused(Code.HOST_OP_ACTIVE, "host_op_active", op_id)
            for obligation in self._obligations.pending(eng):
                if obligation["op_id"] == op_id:
                    self._obligations.ack(obligation["id"], principal,
                                          "Dismissed effect row: keep current light state")
            with self._lock:
                self._db.execute("INSERT OR REPLACE INTO dismissed VALUES (?, ?)", (op_id, principal))

    def _service(self, bridge_id: str) -> SequenceService:
        self._engine(bridge_id)
        if self._sequences is None:
            raise WriteRefused(Code.OWNERSHIP, "sequence_unavailable", bridge_id)
        return self._sequences

    def sequences(self, bridge_id: str) -> list[dict[str, Any]]:
        self._engine(bridge_id)
        return [] if self._sequences is None else self._sequences.sequences(bridge_id)

    def install_sequence(self, bridge_id: str, name: str, spec: SequenceSpec, principal: str) -> Receipt:
        return self._service(bridge_id).install_sequence(bridge_id, name, spec, principal)

    def start_sequence(self, bridge_id: str, receipt_id: str, principal: str) -> dict[str, Any]:
        return self._service(bridge_id).start_sequence(bridge_id, receipt_id, principal)

    def uninstall_sequence(self, bridge_id: str, receipt_id: str, principal: str) -> Receipt:
        return self._service(bridge_id).uninstall_sequence(bridge_id, receipt_id, principal)
