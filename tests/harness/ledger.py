"""The probe harness's obligation ledger: everything a run owes the bridge, durable BEFORE
the write that creates the debt, retired only on a verified readback. The one record restore, crash recovery and the
coordinator's adoption iterate (`tests/e2e/probes_effects.py`)."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

from hue_bridge_ui.core.address import Class, Resource
from hue_bridge_ui.core.tag import tag_of

CFG = Class.entertainment_configuration


class Ledger:
    """Everything a run owes the bridge, durable (fsynced, private) BEFORE the write that creates the debt.

    `lights`: v1 light id -> the harness's own pre-read, written before the first write that moves the light.
    `configs`: {owner: web|canary, name, id, tag}; `intend` before the POST (found by name on recovery if the ack
    is lost), `ack` with the id. `retire_*` only after a readback proves the debt paid. `load` refuses another
    identity's ledger."""

    def __init__(self, path: Path, web_id: str, lights: dict[str, dict[str, Any]] | None = None,
                 configs: list[dict[str, Any]] | None = None, paid: dict[str, dict[str, Any]] | None = None) -> None:
        self.path, self.web_id = path, web_id
        self.lights: dict[str, dict[str, Any]] = dict(lights or {})
        self.configs: list[dict[str, Any]] = [dict(c) for c in configs or []]
        self.paid: dict[str, dict[str, Any]] = dict(paid or {})  # light -> the leftovers row that retired it (evidence)

    @classmethod
    def load(cls, path: Path, web_id: str) -> Ledger:
        saved = json.loads(path.read_text())
        if saved["web_id"] != web_id:
            raise RuntimeError("probe recovery identity changed")
        return cls(path, web_id, saved["lights"], saved["configs"], saved.get("paid"))

    def _save(self) -> None:
        from tests.harness.coordinator import _sync_dir, save

        if self.lights or self.configs:
            save(self.path, {"web_id": self.web_id, "lights": self.lights, "configs": self.configs, "paid": self.paid})
        else:  # nothing owed: no recovery to replay; the unlink is durable only once its directory is
            self.path.unlink(missing_ok=True)
            _sync_dir(self.path.parent)

    def touch(self, lid: str, read: Callable[[str], dict[str, Any]]) -> None:
        """Durable BEFORE the light-affecting write: a kill after it still restores the light; a light already
        owed keeps its first pre-read."""
        if lid not in self.lights:
            self.lights[lid] = read(lid)
            self._save()

    def intend(self, owner: str, name: str) -> dict[str, Any]:
        e = {"owner": owner, "name": name, "id": None, "tag": None}
        self.configs.append(e)
        self._save()
        return e

    def ack(self, e: dict[str, Any], cid: str, tag: str | None = None) -> None:
        e["id"], e["tag"] = cid, tag
        self._save()

    def retire_light(self, lid: str, evidence: dict[str, Any]) -> None:
        """Paid: the pre-read leaves the obligations; the verified readback row stays as evidence for later passes."""
        self.lights.pop(lid, None)
        self.paid[lid] = evidence
        self._save()

    def retire_configs(self, gone: set[str]) -> None:
        """Verified absent from the final listing. An intended name with no id is NOT paid: its POST was neither
        acknowledged nor found, so the obligation stays until a listing accounts for it (`resolve`)."""
        self.configs = [c for c in self.configs if c["id"] not in gone]
        self._save()

    def resolve(self, live: list[dict[str, Any]]) -> None:
        """An intended configuration whose POST landed after its answer was lost: claimed by its exact name (the web
        writer suffixes the ownership tag; recorded then)."""
        claimed = {c["id"] for c in self.configs if c["id"]}
        for e in (e for e in self.configs if e["id"] is None):
            web = e["owner"] == "web"
            hits = [c for c in live if c["id"] not in claimed and (
                (n := str((c.get("metadata") or {}).get("name") or "")) == e["name"]
                or (web and n.rsplit(" ", 1)[0] == e["name"]))]
            if len(hits) > 1:  # two configurations answer to one intent: claiming either could delete a stranger's
                raise RuntimeError(f"ambiguous recovery: {len(hits)} configurations named {e['name']!r}; none claimed")
            if hits:
                c = hits[0]
                self.ack(e, str(c["id"]), tag_of(Resource(CFG, str(c["id"]), c)) if web else None)
                claimed.add(str(c["id"]))
