"""A helper-read outage on one bridge must not stop the other bridges' sequence reconcile."""
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from hue_bridge_ui.config import load
from hue_bridge_ui.control.sequence import SequenceService
from hue_bridge_ui.runtime import Runtime
from tests.web.test_web import _offline_root
from tests._fixtures import HOUSE_ENV


class _Store:
    def __init__(self, bid: str, visited: list[str], fail: bool) -> None:
        self.bid, self.visited, self.fail = bid, visited, fail

    def open_ops(self, bridge_id: str) -> list[dict[str, Any]]:
        self.visited.append(bridge_id)
        if self.fail:
            raise TimeoutError("helper GET timed out")
        return []


def _engine(bid: str, visited: list[str], fail: bool) -> Any:
    return SimpleNamespace(bridge_id=bid, _lock=threading.RLock(), w=SimpleNamespace(lock=threading.RLock()),
                           v2=SimpleNamespace(store=_Store(bid, visited, fail)))


def test_failing_first_bridge_does_not_starve_later_bridges(tmp_path: Path) -> None:
    (tmp_path / "secret").write_text("fixture-only-secret")
    settings = load({**HOUSE_ENV, "HUE_BRIDGE_UI_SECRET_FILE": str(tmp_path / "secret"), "HUE_BRIDGE_UI_DB": str(tmp_path / "cache.db"),
                     "HUE_BRIDGE_UI_JOURNAL_DIR": str(tmp_path / "journals")},
                    offline=_offline_root(tmp_path, poison=False))
    visited: list[str] = []
    with Runtime(settings) as rt:
        rt._sequence_service = SequenceService(None, {  # type: ignore[arg-type]
            "AAAA": _engine("AAAA", visited, fail=True), "BBBB": _engine("BBBB", visited, fail=False)})
        rt.reconcile_sequences()
        assert visited == ["AAAA", "BBBB"]
        failed = [a for a in rt.alerts if a["kind"] == "sequence_reconcile_failed"]
        assert [(a["bridge_id"], a["detail"]) for a in failed] == [("AAAA", "TimeoutError")]
