"""Import step 7 accounting, the Retire fence, and the runtime's import poll/startup wiring.

Retire is the 4C door's: on a bridge outside `HUE_BRIDGE_UI_FOREIGN_DELETE_BRIDGES` its execute refuses before any write,
even with a `kept` record listing the rows. A `kept` record is journaled `retired` only once every Retire row is
gone; the resources that Retire deleted are history, not `adopted_drift`.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

import pytest

from hue_bridge_ui.cleanup import Door, Fences
from hue_bridge_ui.config import ConfigError, load
from hue_bridge_ui.core.cleanup import Predicate, confirmation, digest
from hue_bridge_ui.importer import flow
from hue_bridge_ui.runtime import Runtime
from tests._fixtures import DEV_BRIDGE, HOUSE_ENV
from hue_bridge_ui.writer.errors import WriteRefused
from tests.importer.conftest import MID_CLOSET, MID_SWITCH, IRig


def _kept(irig: IRig) -> str:
    iid, _ = flow.propose_import(irig.be, DEV_BRIDGE, MID_CLOSET)
    flow.start_trial(irig.be, DEV_BRIDGE, iid)
    for lid in irig.rb.dump["groups"]["91"]["lights"]:
        irig.rb.dump["lights"][lid]["state"]["on"] = True
    irig.rb._group_state("91")
    irig.rb.ext_set(MID_SWITCH, {"buttonevent": 2000})  # ours fire
    flow.keep(irig.be, DEV_BRIDGE, iid)
    return iid


def test_retire_refused_on_a_bridge_outside_the_delete_fence(irig: IRig, tmp_path: Path) -> None:
    iid = _kept(irig)
    env: Mapping[str, str] = {"HUE_BRIDGE_UI_WRITABLE_BRIDGES": DEV_BRIDGE}  # no HUE_BRIDGE_UI_FOREIGN_DELETE_BRIDGES
    door = Door({DEV_BRIDGE: irig.w}, lambda b: "Dev", tmp_path / "lists", fences=Fences(lambda: env),
                kept=flow.kept_addresses(irig.be))
    lst = door.dry_run(DEV_BRIDGE, "ace")
    rows = [r for r in lst.rows if r.predicate is Predicate.retired_adopted]
    assert rows, "a kept import lists its Retire rows"
    before = {c: dict(irig.rb.dump[c]) for c in ("rules", "sensors", "resourcelinks")}
    keys = [f"{r.cls.value}/{r.id}" for r in rows]
    picked = door.select(lst, keys)
    d = digest(picked)
    with pytest.raises(WriteRefused) as e:
        door.execute(lst.list_id, keys, d, confirmation("Dev", d), "ace")
    assert e.value.reason == "foreign_delete_fence"
    assert {c: dict(irig.rb.dump[c]) for c in before} == before  # nothing deleted
    assert irig.w.store.import_record(iid)[1] == "kept"  # type: ignore[index]
    assert not flow.settle_retired(irig.be, DEV_BRIDGE, iid)  # rows still live: stays kept


def test_kept_settles_retired_only_when_every_row_is_gone(irig: IRig) -> None:
    iid = _kept(irig)
    rows = flow.retire_rows(irig.be, DEV_BRIDGE, iid)
    first = rows[0]
    irig.rb.dump[first.address.cls.value].pop(first.address.id)  # the door deleted one row so far
    assert not flow.settle_retired(irig.be, DEV_BRIDGE, iid)
    assert irig.w.store.import_record(iid)[1] == "kept"  # type: ignore[index]
    # Absence alone (an external app deleted it) does not prove our Retire completed.
    irig.rb.dump[first.address.cls.value][first.address.id] = dict(
        irig.w.store.adoption(DEV_BRIDGE, first.address.cls, first.address.id).post_image)  # type: ignore[union-attr,arg-type]
    env = {"HUE_BRIDGE_UI_WRITABLE_BRIDGES": DEV_BRIDGE, "HUE_BRIDGE_UI_FOREIGN_DELETE_BRIDGES": DEV_BRIDGE}
    door = Door({DEV_BRIDGE: irig.w}, lambda b: "Dev", irig.tmp / "retire-lists", fences=Fences(lambda: env),
                kept=flow.kept_addresses(irig.be))
    lst = door.dry_run(DEV_BRIDGE, "ace")
    selected = [r for r in lst.rows if r.predicate is Predicate.retired_adopted]
    keys = [f"{r.cls.value}/{r.id}" for r in selected]
    d = digest(selected)
    door.execute(lst.list_id, keys, d, confirmation("Dev", d), "ace")
    found = flow.check_imports(irig.be, DEV_BRIDGE, lambda *a: None)  # the poll settles it, then checks
    assert irig.w.store.import_record(iid)[1] == "retired"  # type: ignore[index]
    gone = {f"/{r.address.cls.value}/{r.address.id}" for r in rows}
    assert not [d for k, d in found if k == "adopted_drift" and d.split(":")[0] in gone], found
    assert flow.kept_addresses(irig.be)(DEV_BRIDGE) == frozenset()  # a retired record holds no Retire rows


@pytest.mark.parametrize("retained_sensor", [False, True])
def test_missing_or_drifted_originals_do_not_prove_retirement(irig: IRig, retained_sensor: bool) -> None:
    iid = _kept(irig)
    rows = flow.retire_rows(irig.be, DEV_BRIDGE, iid)
    for row in rows:
        if retained_sensor and row.address.cls.value == "sensors":
            # A survivor legitimately retains this sensor; that must not disguise missing rule receipts.
            survivor = irig.rb.dump["resourcelinks"].setdefault(
                "999", {"name": "foreign survivor", "owner": "other", "links": []})
            survivor["links"].append(f"/sensors/{row.address.id}")
        else:
            irig.rb.dump[row.address.cls.value].pop(row.address.id)
    assert flow.retire_rows(irig.be, DEV_BRIDGE, iid) == []
    assert not flow.settle_retired(irig.be, DEV_BRIDGE, iid)  # no delete receipts: external absence is not Retire
    assert irig.w.store.import_record(iid)[1] == "kept"  # type: ignore[index]


def test_runtime_import_poll_alerts_drift(irig: IRig, tmp_path: Path) -> None:
    iid, p = flow.propose_import(irig.be, DEV_BRIDGE, MID_CLOSET)
    flow.start_trial(irig.be, DEV_BRIDGE, iid)
    rt = Runtime(load({**HOUSE_ENV, "HUE_BRIDGE_UI_BRIDGES": f"{DEV_BRIDGE}@127.0.0.1:1", "HUE_BRIDGE_UI_DB": str(tmp_path / "d.db")}))
    try:
        rt.writers = {DEV_BRIDGE: irig.w}
        assert rt.check_imports() == 0
        irig.rb.dump["rules"][p.enabled[0]]["status"] = "enabled"  # a foreign re-enable
        assert rt.check_imports() >= 1
        assert "adopted_drift" in [a["kind"] for a in rt.alerts]
    finally:
        rt.writers = {}  # the rig owns its writer
        rt.close()
    flow.restore(irig.be, DEV_BRIDGE, iid, force=True)


def test_malformed_import_fence_refuses_startup(tmp_path: Path) -> None:
    rt = Runtime(load({**HOUSE_ENV, "HUE_BRIDGE_UI_BRIDGES": f"{DEV_BRIDGE}@127.0.0.1:1", "HUE_BRIDGE_UI_DB": str(tmp_path / "d.db"),
                       "HUE_BRIDGE_UI_WRITABLE_BRIDGES": DEV_BRIDGE, "HUE_BRIDGE_UI_IMPORT_BRIDGES": "not-a-bridge"}))
    try:
        with pytest.raises(ConfigError, match="HUE_BRIDGE_UI_IMPORT_BRIDGES"):
            rt.open_writers()
        assert rt.writers == {}
    finally:
        rt.close()

