"""The 192-case ownership truth table, collected in the writer suite, plus proof the writer
consults exactly that table rather than a private copy of it."""

from __future__ import annotations

import pytest

from hue_bridge_ui.control import DirectControl
from hue_bridge_ui.core import ownership as core_ownership
from hue_bridge_ui.writer import writer as writer_mod
from hue_bridge_ui.writer.errors import Code, WriteRefused
from tests.test_ownership import CASES, test_case_count, test_truth_table  # noqa: F401  (collected here too)
from tests.writer.conftest import WRig

B = "EC5EEDFFFEAF55DC"


def test_writer_imports_the_core_permission_table() -> None:
    assert getattr(writer_mod, "permitted") is core_ownership.permitted
    assert getattr(writer_mod, "classify") is core_ownership.classify
    assert len(CASES) == 240


def test_writer_refuses_when_the_core_table_says_no(wrig: WRig, monkeypatch: pytest.MonkeyPatch) -> None:
    """Flip the ONE core cell the light write uses: the writer must follow it (no second definition)."""
    real = core_ownership.permitted
    monkeypatch.setattr(writer_mod, "permitted", lambda own, kind, sub, *, cls: False if cls.value == "lights"
                        else real(own, kind, sub, cls=cls))
    with pytest.raises(WriteRefused) as e:
        DirectControl({B: wrig.w}, principal="ace").set_light(B, "8", on=True)
    assert e.value.code is Code.OWNERSHIP and e.value.reason == "shared_unowned_state"
    assert not wrig.fb.writes
