"""Adoption of an import run that died BEFORE its planter wrote anything (seen live,
2026-11-06): a ReadTimeout in the read-only pre-snapshot left no p4d-canary.jsonl, no pending intent and no
bridge-before.json. Its obligation is EMPTY, not missing: the adoption proves nothing
needs restoring against the committed Middle baseline and records the restore, or refuses on any difference."""
from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from tests.e2e import test_p4d_rig_restore as mod
from tests.harness.coordinator import RESTORE_RECORD


def _died_before_planting(root: Path) -> tuple[Path, Path]:
    """The live shape: the original run holds only its journal lock; its first adopter failed and was adopted."""
    first, failed, current = (root / str(uuid4()) for _ in range(3))
    for d in (first, failed):
        (d / "e2e" / "journal").mkdir(parents=True)
        (d / "e2e" / "journal" / "j.jsonl.lock").write_text("")
    current.mkdir()
    (first / "adopted").write_text(json.dumps({"by": failed.name}))
    (failed / "adopted").write_text(json.dumps({"by": current.name}))
    return first, current


def _middle(**extra: dict[str, Any]) -> dict[str, Any]:
    """A full read with the committed Middle baseline counts, light 8 off/254/350 and nothing tagged."""
    full: dict[str, Any] = {cls: {str(i): {"name": f"{cls} {i}"} for i in range(n)}
                            for cls, n in mod.MIDDLE_BASELINE.items()}
    full["lights"] = {"8": {"name": "Sam's Closet Light",
                            "state": {"on": False, "bri": 254, "ct": 350, "colormode": "ct"}}}
    for cls, rows in extra.items():
        full[cls].update(rows)
    return full


class _Reader:
    def __init__(self, full: dict[str, Any]) -> None:
        self._full = full

    def full(self) -> dict[str, Any]:
        return copy.deepcopy(self._full)


def test_a_run_that_died_before_planting_has_an_empty_obligation(tmp_path: Path) -> None:
    first, current = _died_before_planting(tmp_path)
    failed = json.loads((first / "adopted").read_text())["by"]
    assert mod._unplanted(tmp_path, failed) == first
    mod._restore_unplanted(current, first, _Reader(_middle()))
    assert json.loads((current / RESTORE_RECORD).read_text()) == {
        "run": current.name, "adopts": first.name, "unplanted": True, "normaliser_version": 3}


def test_an_unplanted_adoption_refuses_on_an_extra_tagged_rule(tmp_path: Path) -> None:
    """Counts still match (the tagged rule replaces one): only the tag check can refuse it."""
    first, current = _died_before_planting(tmp_path)
    extra = {"rules": {"0": {"name": "p4d original ha:ABCDEF"}}}
    with pytest.raises(RuntimeError, match="tagged"):
        mod._restore_unplanted(current, first, _Reader(_middle(**extra)))
    assert not (current / RESTORE_RECORD).exists()


def test_an_unplanted_adoption_refuses_off_baseline_light(tmp_path: Path) -> None:
    first, current = _died_before_planting(tmp_path)
    full = _middle()
    full["lights"]["8"]["state"]["on"] = True
    with pytest.raises(RuntimeError, match="test light"):
        mod._restore_unplanted(current, first, _Reader(full))


def test_an_unplanted_adoption_refuses_off_baseline_counts(tmp_path: Path) -> None:
    first, current = _died_before_planting(tmp_path)
    with pytest.raises(RuntimeError, match="counts"):
        mod._restore_unplanted(current, first, _Reader(_middle(rules={"9001": {"name": "left behind"}})))


def test_a_planted_or_pending_chain_is_not_unplanted(tmp_path: Path) -> None:
    first, _ = _died_before_planting(tmp_path)
    failed = json.loads((first / "adopted").read_text())["by"]
    (first / "pending-0.json").write_text("{}")
    assert mod._unplanted(tmp_path, failed) is None
    (first / "pending-0.json").unlink()
    (first / "e2e" / "p4d-canary.jsonl").write_text("")
    assert mod._unplanted(tmp_path, failed) is None
    assert mod._obligation(tmp_path, failed) == first


def test_an_adoption_naming_a_missing_run_dir_refuses(tmp_path: Path) -> None:
    """A run dir that does not exist is missing evidence, never an empty obligation."""
    with pytest.raises(RuntimeError, match="does not exist"):
        mod._unplanted(tmp_path, str(uuid4()))


# the rig host -> bridge link stalls in bursts (ReadTimeout/ConnectTimeout, seen live).
# Idempotent read-only GETs retry at most twice (1 s, 2 s); a write is never retried.
from hue_bridge_ui.bridge.client import BridgeError  # noqa: E402
from tests.e2e import conftest as e2e  # noqa: E402
from tests.harness import snapshot as snap  # noqa: E402


class _Flaky:
    """A reader whose first `fails` GETs time out; every GET is counted by path."""

    def __init__(self, fails: int) -> None:
        self.fails = fails
        self.calls: list[str] = []

    def _get(self, path: str) -> dict[str, Any]:
        self.calls.append(path)
        if self.fails:
            self.fails -= 1
            raise BridgeError("EC5EEDFFFEAF55DC: ReadTimeout")
        if path == "":
            return {"scenes": {"s1": {"name": "one"}}}
        if path == "lights/8":
            return {"state": {"on": False, "bri": 254, "ct": 350, "colormode": "ct"}}
        return {"lightstates": {"8": {"on": False}}}

    def full(self) -> dict[str, Any]:
        return self._get("")

    def get_class(self, cls: str) -> dict[str, Any]:
        return self._get(cls)


@pytest.fixture
def sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    out: list[float] = []
    monkeypatch.setattr(snap, "_sleep", out.append)
    return out


def test_a_snapshot_survives_one_read_timeout_on_its_first_get(sleeps: list[float]) -> None:
    r = _Flaky(1)
    full = snap.snapshot(r)
    assert full["scenes"]["s1"]["lightstates"] == {"8": {"on": False}}
    assert r.calls == ["", "", "scenes/s1"] and 1.0 in sleeps


def test_a_snapshot_gives_up_after_two_retries(sleeps: list[float]) -> None:
    r = _Flaky(3)
    with pytest.raises(BridgeError, match="ReadTimeout"):
        snap.snapshot(r)
    assert r.calls == ["", "", ""] and [s for s in sleeps if s >= 1.0] == [1.0, 2.0]


def test_a_non_transport_bridge_error_is_not_retried(sleeps: list[float]) -> None:
    class _Denied(_Flaky):
        def _get(self, path: str) -> dict[str, Any]:
            self.calls.append(path)
            raise BridgeError("EC5EEDFFFEAF55DC: HTTP 403")
    r = _Denied(0)
    with pytest.raises(BridgeError, match="403"):
        snap.snapshot(r)
    assert r.calls == [""]


class _Writer:
    """restore_on_exit's view of a writer: no receipts, a flaky reader, and a PUT that times out."""

    def __init__(self, fails: int, on: bool) -> None:
        self.reader = _Flaky(fails)
        self.bridge_id = "EC5EEDFFFEAF55DC"
        self.puts = 0
        self._on = on

        class _Store:
            def all_rows(self) -> list[Any]:
                return []
        self.store = _Store()
        if on:
            self.reader._get = self._lit  # type: ignore[method-assign]

    def _lit(self, path: str) -> dict[str, Any]:
        self.reader.calls.append(path)
        if self.reader.fails:
            self.reader.fails -= 1
            raise BridgeError("EC5EEDFFFEAF55DC: ConnectTimeout")
        return {"state": {"on": True, "bri": 254, "ct": 350, "colormode": "ct"}}

    def execute(self, plan: Any, principal: str) -> None:
        self.puts += 1
        raise BridgeError("EC5EEDFFFEAF55DC: ReadTimeout")


PRE = {"on": False, "bri": 254, "ct": 350, "colormode": "ct"}


def test_the_exit_readback_survives_one_connect_timeout(sleeps: list[float]) -> None:
    w = _Writer(1, on=False)
    assert e2e.restore_on_exit(w, PRE) == []  # type: ignore[arg-type]
    assert w.reader.calls == ["lights/8", "lights/8"] and w.puts == 0


def test_a_timed_out_restore_put_is_never_retried(sleeps: list[float]) -> None:
    w = _Writer(0, on=True)
    with pytest.raises(BridgeError, match="ReadTimeout"):
        e2e.restore_on_exit(w, PRE)  # type: ignore[arg-type]
    assert w.puts == 1
