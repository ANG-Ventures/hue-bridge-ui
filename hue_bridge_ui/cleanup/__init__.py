"""The ONE foreign-delete door: the only code that may DELETE a non-ours resource.

    door = Door(writers, name_of, store_dir)        # name_of: bridge id -> display name (typed confirmation)
    lst = door.dry_run(bridge_id, principal)         # read-only; a server-stored list (id, rows, digest)
    door.execute(list_id, ticked, digest, confirm, principal)   # HUE_BRIDGE_UI_OWNER only

Rows come from `hue_bridge_ui.core.cleanup.dry_run` (zombie_rule / orphan_virtual / retired_adopted). The stored
list is the only input `execute` trusts: the client names a list id and the keys of the rows it ticked,
plus the digest it was shown and the typed confirmation (bridge name + first 8 hex of the digest). The
server recomputes the digest over ITS stored rows for those keys.

Fences: the bridge must be in `HUE_BRIDGE_UI_FOREIGN_DELETE_BRIDGES` AND be writable. The delete fence parses
as exact 16-hex ids and empty/unset refuses all (opt-in per bridge); the write fence is the writer's own
(`hue_bridge_ui.writer.allowlist.writable_ids`: unset = every configured bridge, `none` = none). A malformed id fails
startup (`Door(...)` raises), and both are re-read from the environment at execute and before every DELETE
(the writer calls `fence`).
"""

from __future__ import annotations

import json
import os
import re
import secrets
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from hue_bridge_ui.core.address import Address, Class, Resource
from hue_bridge_ui.core.bridges import bridge_ids
from hue_bridge_ui.core.cleanup import Row, confirmation, digest, dry_run, tickable
from hue_bridge_ui.core.receipts import Receipt
from hue_bridge_ui.writer.allowlist import writable_ids
from hue_bridge_ui.writer.errors import Code, WriteRefused
from hue_bridge_ui.writer.writer import FOREIGN_DELETE_CAP, BridgeWriter, bridge_read
from hue_bridge_ui.config import owner

__all__ = ["DELETE_FENCE", "Door", "Fences", "FOREIGN_DELETE_CAP", "StoredList", "row_key"]

DELETE_FENCE = "HUE_BRIDGE_UI_FOREIGN_DELETE_BRIDGES"
WRITE_FENCE = "HUE_BRIDGE_UI_WRITABLE_BRIDGES"
_LIST_ID = re.compile(r"^fl_[0-9a-f]{16}$")
_CLASSES = (Class.lights, Class.groups, Class.scenes, Class.rules, Class.schedules, Class.sensors,
            Class.resourcelinks)


def _parse(raw: str | None, name: str) -> frozenset[str]:
    return bridge_ids(raw, name)  # the writer allowlist's parser, one definition


@dataclass(frozen=True, slots=True)
class Fences:
    """Both fences, read from an environment mapping each time `check` runs. `bridges`: the configured bridge ids
    the write fence defaults to (the runtime passes `Settings.bridges`, as it does to the writer allowlist); None
    reads `HUE_BRIDGE_UI_BRIDGES` from the environment."""

    env: Callable[[], Mapping[str, str]] = lambda: os.environ
    bridges: frozenset[str] | None = None

    def check(self, bridge_id: str) -> None:
        e, bridge_id = self.env(), bridge_id.upper()
        delete, write = _parse(e.get(DELETE_FENCE), DELETE_FENCE), writable_ids(e, self.bridges)
        if bridge_id not in delete:
            raise WriteRefused(Code.OWNERSHIP, "foreign_delete_fence", f"{bridge_id} not in {DELETE_FENCE}")
        if bridge_id not in write:
            raise WriteRefused(Code.OWNERSHIP, "bridge_not_writable", f"{bridge_id} not in {WRITE_FENCE}")


# bridge id -> the adopted addresses of its import records in state `kept`. One source for the
# dry run AND both execute-time rechecks; the writer calls it again after each fresh read, so a record that
# leaves `kept` mid-batch refuses its item. The import store supplies it; until then
# no record is `kept`,
# so `retired_adopted` lists nothing (fail closed: an adopted resource is never deleted without its record).
Kept = Callable[[str], frozenset[Address]]


def _no_kept(bridge_id: str) -> frozenset[Address]:
    return frozenset()


def row_key(row: Row) -> str:
    return f"{row.cls.value}/{row.id}"


@dataclass(frozen=True, slots=True)
class StoredList:
    list_id: str
    bridge_id: str
    created_at: str
    principal: str
    rows: tuple[Row, ...]

    def as_json(self) -> dict[str, Any]:
        return {"list_id": self.list_id, "bridge_id": self.bridge_id, "created_at": self.created_at,
                "principal": self.principal, "rows": [r.as_json() for r in self.rows],
                "default_digest": digest([r for r in self.rows if r.default])}


class Door:
    def __init__(self, writers: Mapping[str, BridgeWriter], name_of: Callable[[str], str], store: Path, *,
                 fences: Fences | None = None, kept: Kept | None = None) -> None:
        self._writers = {k.upper(): v for k, v in writers.items()}
        self._kept = kept or _no_kept
        self._name_of = name_of
        self._store = store
        self.fences = fences or Fences()
        e = self.fences.env()
        _parse(e.get(DELETE_FENCE), DELETE_FENCE)  # a malformed id fails startup
        writable_ids(e, self.fences.bridges)

    # ------------------------------------------------------------------ dry run (read-only)
    def dry_run(self, bridge_id: str, principal: str) -> StoredList:
        bid = bridge_id.upper()
        w = self._writers.get(bid)
        if w is None:
            raise WriteRefused(Code.MISSING, "unknown_bridge", bid)
        full = bridge_read(w.reader.full)
        view = {(c, str(i)): Resource(c, str(i), b) for c in _CLASSES for i, b in (full.get(c.value) or {}).items()}
        rows = dry_run(bid, view, w._owner_of(view), self._kept(bid))  # the owner function the rechecks use
        lst = StoredList("fl_" + secrets.token_hex(8), bid, datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                         principal, tuple(rows))
        self._save(lst)
        return lst

    def _path(self, list_id: str) -> Path:
        if not _LIST_ID.match(list_id):
            raise WriteRefused(Code.MISSING, "unknown_list", list_id[:40])
        return self._store / f"{list_id}.json"

    def _save(self, lst: StoredList) -> None:
        self._store.mkdir(parents=True, mode=0o700, exist_ok=True)
        p = self._path(lst.list_id)
        fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(lst.as_json(), f, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())

    def load(self, list_id: str) -> StoredList:
        try:
            d = json.loads(self._path(list_id).read_text(encoding="utf-8"))
        except OSError:
            raise WriteRefused(Code.MISSING, "unknown_list", list_id) from None
        return StoredList(d["list_id"], d["bridge_id"], d["created_at"], d["principal"],
                          tuple(Row.from_json(r) for r in d["rows"]))

    # ------------------------------------------------------------------ execute
    def select(self, lst: StoredList, ticked: Sequence[str]) -> list[Row]:
        """The stored rows for the ticked keys, in the list's (batch) order. An unknown key refuses."""
        by = {row_key(r): r for r in lst.rows}
        unknown = sorted(set(ticked) - set(by))
        if unknown:
            raise WriteRefused(Code.MISSING, "unknown_row", ", ".join(unknown)[:300])
        want = set(ticked)
        return [r for r in lst.rows if row_key(r) in want]

    def execute(self, list_id: str, ticked: Sequence[str], digest_hex: str, confirm: str, principal: str) -> Receipt:
        if principal != owner():
            raise WriteRefused(Code.OWNERSHIP, "foreign_delete_principal", f"{principal}: owner only")
        lst = self.load(list_id)
        rows = self.select(lst, ticked)
        if not rows:
            raise WriteRefused(Code.SHAPE, "nothing_ticked", list_id)
        if len(rows) > FOREIGN_DELETE_CAP:
            raise WriteRefused(Code.SHAPE, "batch_cap", f"{len(rows)} rows > {FOREIGN_DELETE_CAP}")
        want = digest(rows)
        if digest_hex != want:
            raise WriteRefused(Code.CONFIRM, "digest_mismatch", list_id)
        name = self._name_of(lst.bridge_id) or lst.bridge_id
        if confirm != confirmation(name, want):
            raise WriteRefused(Code.CONFIRM, "typed_confirmation", f"type: {name} <first 8 hex of the digest>")
        bad = [row_key(r) for r in rows if not tickable(r, rows)]
        if bad:
            raise WriteRefused(Code.DEPENDENCY, "cascade_not_ticked", ", ".join(bad))
        self.fences.check(lst.bridge_id)
        w = self._writers.get(lst.bridge_id)
        if w is None:
            raise WriteRefused(Code.MISSING, "unknown_bridge", lst.bridge_id)
        batch_id = f"{list_id}:{want[:16]}"
        meta = {"list_id": list_id, "digest": want, "dry_run_principal": lst.principal,
                "dry_run_at": lst.created_at, "rows": [r.as_json() for r in rows]}
        return w.foreign_delete(batch_id, rows, principal=principal,
                                fence=lambda: self.fences.check(lst.bridge_id), meta=meta,
                                kept=lambda: self._kept(lst.bridge_id))
