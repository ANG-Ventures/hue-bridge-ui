"""Interrupted import-canary fire: recover the adopted run's light, never the post-crash setup snapshot."""
from __future__ import annotations

import json
from types import SimpleNamespace
from uuid import uuid4

import pytest

from hue_bridge_ui.writer.writer import light_signature
from tests.importer.conftest import IRig


def test_import_adoption_restores_old_light_prestate(irig: IRig, monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.e2e import test_p4d_rig_restore as mod
    from tests.e2e.conftest import PRE_STATE
    from tests.harness.coordinator import RESTORE_RECORD
    root = irig.tmp / "runs"
    old, current = root / str(uuid4()), root / str(uuid4())
    (old / "e2e").mkdir(parents=True)
    (old / "e2e" / "p4d-canary.jsonl").write_text("")
    (current / "e2e").mkdir(parents=True)
    (root / "active.json").write_text(json.dumps({"adopts": old.name}))
    (old / "bridge-before.json").write_text(json.dumps({"normaliser_version": 3}))
    original = dict(irig.w.reader.get_class("lights/8")["state"])
    original["on"] = False
    (old / "e2e" / PRE_STATE).write_text(json.dumps({"light": "8", "state": original}))
    irig.rb.dump["lights"]["8"]["state"]["on"] = True  # crash after p4d:fire
    fake_cp = SimpleNamespace(rows={}, adopt=lambda: None, cleanup=lambda: [],
                              _http=SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(mod, "require_owner", lambda *a: current)
    monkeypatch.setattr(mod, "CanaryPlanter", lambda *a, **k: fake_cp)
    monkeypatch.setattr(mod.BridgeWriter, "open", lambda *a, **k: irig.w)
    close = irig.w.close
    monkeypatch.setattr(irig.w, "close", lambda: None)  # fixture owns the real writer
    # This test isolates the light restoration; structural equality has separate TLS canary coverage.
    monkeypatch.setattr(mod, "normalise", lambda _: {})
    proxy = SimpleNamespace(unexplained=lambda: [], reader=irig.w.reader, index=SimpleNamespace(by={}))
    p2 = SimpleNamespace(ip="127.0.0.1", bridge_id=irig.w.bridge_id, proxy=proxy, port=1,
                         canary_key=irig.tmp / "canary.key", ca=irig.tmp / "ca", web_key=irig.tmp / "web.key",
                         w=irig.w, proxy_port=1, proxy_ca=irig.tmp / "ca", tmp=current / "e2e")
    p2.canary_key.write_text("fixture-canary-alias")
    try:
        mod.test_p4d_restore(p2, monkeypatch)
    finally:
        monkeypatch.setattr(irig.w, "close", close)
    assert light_signature(irig.w.reader.get_class("lights/8")["state"]) == light_signature(original)
    assert json.loads((p2.tmp / PRE_STATE).read_text())["state"] == original
    assert (current / RESTORE_RECORD).is_file()


def test_cleanup_uses_adopted_prestate_not_setup_read(irig: IRig, monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.e2e import conftest as e2e
    pre = {"on": False, "bri": 100}
    seen: list[object] = []
    monkeypatch.setattr(e2e, "restore_on_exit", lambda w, state: seen.append(state) or [])
    rig = SimpleNamespace(tier="live", tmp=irig.tmp, light=lambda _: {"on": True, "bri": 100}, w=irig.w)
    close = irig.w.close
    monkeypatch.setattr(irig.w, "close", lambda: None)
    gen = e2e._with_cleanup(rig)
    next(gen)
    from tests.harness.coordinator import save
    save(irig.tmp / e2e.PRE_STATE, {"light": "8", "state": pre})
    try:
        with pytest.raises(StopIteration):
            next(gen)
    finally:
        monkeypatch.setattr(irig.w, "close", close)
    assert seen == [pre]
