"""Fire records: append-only JSONL in `fires/`, one fsync per record.

Two records per firing: `intent` before the first publish, `result` after the last. Non-firing
records: `timer_dropped`, `schedule_missed`, `rule_loop`, `clock_step`, `interrupted` (written at
start for every `intent` without a `result`). Not hash-chained: the authority is the engine
journal; this is the observability log. `path=None` keeps the records in memory only.
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from hue_bridge_ui.core.journal import fsync_dir, mkdirs_durable

__all__ = ["FireLog"]


class FireLog:
    def __init__(self, path: Path | None) -> None:
        self.path = path
        self.records: list[dict[str, Any]] = []
        self.seq = 0
        if path is not None:
            mkdirs_durable(path.parent)
            if path.exists():
                for line in path.read_text(encoding="utf-8").splitlines():
                    if line.strip():
                        self.records.append(json.loads(line))
            self.seq = max((int(r["seq"]) for r in self.records), default=0)
            open_intents = {r["seq"] for r in self.records if r["kind"] == "intent"} - \
                {r["of"] for r in self.records if r["kind"] in ("result", "interrupted")}
            for s in sorted(open_intents):
                self.append({"kind": "interrupted", "of": s})

    def append(self, rec: Mapping[str, Any]) -> int:
        self.seq += 1
        r = {"seq": self.seq, **rec}
        self.records.append(r)
        if self.path is not None:
            first = not self.path.exists()
            fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            try:
                os.write(fd, (json.dumps(r, sort_keys=True) + "\n").encode("utf-8"))
                os.fsync(fd)
            finally:
                os.close(fd)
            if first:
                fsync_dir(self.path.parent)
        return self.seq

    def since(self, seq: int) -> list[dict[str, Any]]:
        return [r for r in self.records if int(r["seq"]) > seq]
