"""Every rule operator, rule action and schedule shape the four bridges use carries an honest label.

`household_coverage.json` is the census of the frozen 2026-10-19 exports (`household_census.py`) plus, per shape:

  * `engine`: what the engine does with it: `runs`, `inert` (never true / never runs), `refused` (error at the
    write door), `guard-only` (evaluated, but never a trigger on its own);
  * `evidence`: what that rests on, one of
      - `bridge`: a measurement on a real bridge; `source` names its evidence file, a path in the private
        evidence directory the public tree does not hold (tests/private/test_household_evidence.py checks it);
      - `model-only`: the engine agrees with the independent model (`hue_bridge_ui.sim.rules`, or for schedules the timer
        model in `test_timer_schedules.py`), nothing more;
      - `engine-defined`: no bridge can show it (the engine's own producer, an outage, a DST gap);
      - `divergent`: the engine and the model disagree and no bridge probe has decided it;
      - `unsupported`: the engine does not carry it;
  * `tests`: the test ids that pin it;
  * schedule shapes that run also carry `timing` (`bridge` | `model-only`: what the countdown's timing rests on) and
    `physical` (`verified` | `unverified`: whether a real bulb or bridge was ever driven by it), labelled apart.

Only `bridge` may claim a bridge; nothing else may say parity.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from tests.engine.household_census import MANIFEST, ROOT, census

EVIDENCE = {"bridge", "model-only", "engine-defined", "divergent", "unsupported"}
ENGINE = {"runs", "inert", "refused", "guard-only"}


def _entries() -> dict[str, dict[str, Any]]:
    entries: dict[str, dict[str, Any]] = json.loads(MANIFEST.read_text(encoding="utf-8"))["entries"]
    return entries


def test_census_matches_the_frozen_exports() -> None:
    got = census()
    have = {k: e["counts"] for k, e in _entries().items()}
    assert got == have, "census drifted: run `python -m tests.engine.household_census --write` and label new keys"


def test_every_shape_is_labelled_honestly() -> None:
    bad = []
    for k, e in _entries().items():
        if e.get("evidence") not in EVIDENCE:
            bad.append(f"{k}: evidence {e.get('evidence')!r}")
        if e.get("engine") not in ENGINE:
            bad.append(f"{k}: engine {e.get('engine')!r}")
        if not e.get("tests"):
            bad.append(f"{k}: no test")
        src = e.get("source")
        if e.get("evidence") == "bridge":
            if not src:
                bad.append(f"{k}: bridge evidence without an evidence file ({src!r})")
        elif src:
            bad.append(f"{k}: `source` on a non-bridge label")
        if e.get("evidence") != "bridge" and re.search(r"\bparity\b", e.get("note", ""), re.I):
            bad.append(f"{k}: says parity without bridge evidence")
        if e.get("evidence") == "unsupported" and e.get("engine") == "runs":
            bad.append(f"{k}: unsupported but `runs`")
    assert bad == [], bad


def test_every_cited_test_exists() -> None:
    missing = []
    for k, e in _entries().items():
        for t in e.get("tests", []):
            path, _, name = t.partition("::")
            fn, _, pid = name.partition("[")
            f = ROOT / path
            src = f.read_text(encoding="utf-8") if f.is_file() else ""
            if not re.search(rf"^def {re.escape(fn)}\(", src, re.M):
                missing.append(f"{k}: {t}")
            elif pid and f'"{pid.rstrip("]")}"' not in src:
                missing.append(f"{k}: {t} (no such parameter id)")
    assert missing == [], missing


def test_unverified_shapes_are_counted() -> None:
    """The handback number: how much of the household rests on a real bridge measurement. Pinned so a relabel
    that moves it is a reviewed diff, not a drift."""
    by: dict[str, int] = {}
    for e in _entries().values():
        by[e["evidence"]] = by.get(e["evidence"], 0) + sum(e["counts"].values())
    assert by == {"bridge": 106, "model-only": 4315, "engine-defined": 68, "divergent": 114, "unsupported": 78}, by


def test_running_schedules_label_timing_and_physical_parity_apart() -> None:
    """A schedule shape the engine runs says what its timing rests on and whether anything physical was verified;
    neither may claim a bridge without a bridge evidence file."""
    bad = []
    for k, e in _entries().items():
        if not (k.startswith("sched ") or k.startswith("act PUT /schedules")) or e["engine"] != "runs":
            continue
        if e.get("timing") not in {"bridge", "model-only"} or e.get("physical") not in {"verified", "unverified"}:
            bad.append(f"{k}: timing {e.get('timing')!r} physical {e.get('physical')!r}")
        elif (e["timing"] == "bridge" or e["physical"] == "verified") and e["evidence"] != "bridge":
            bad.append(f"{k}: bridge timing / verified physical without bridge evidence")
    assert bad == [], bad


def test_manifest_holds_no_private_export_fields() -> None:
    """The manifest carries shape keys and counts only: no names, usernames, ids beyond the bridge IPs."""
    text = MANIFEST.read_text(encoding="utf-8")
    assert not re.search(r"[0-9a-f]{32,}|[A-Za-z0-9-]{40}", text)
    assert '"name"' not in text
    assert set(Path(MANIFEST).read_text(encoding="utf-8")) <= set(map(chr, range(32, 127))) | {"\n"}
