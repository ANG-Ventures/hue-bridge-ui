"""HTTP path through Runtime.effects_engine(), concrete adapter and real host engine."""
from pathlib import Path

from fastapi.testclient import TestClient

from hue_bridge_ui.config import load
from hue_bridge_ui.runtime import Runtime, build_app
from tests.stream.test_engine import B, ERig, erig  # noqa: F401
from tests.web.test_web import _offline_root
from tests.writer.conftest import wrig  # noqa: F401
from tests._fixtures import HOUSE_ENV


def test_runtime_registers_concrete_effect_routes(erig: ERig, tmp_path: Path) -> None:
    (tmp_path / "secret").write_text("fixture-only-secret")
    settings = load({**HOUSE_ENV, "HUE_BRIDGE_UI_SECRET_FILE": str(tmp_path / "secret"),
                     "HUE_BRIDGE_UI_DB": str(tmp_path / "cache.db"),
                     "HUE_BRIDGE_UI_JOURNAL_DIR": str(tmp_path / "journals")},
                    offline=_offline_root(tmp_path, poison=False))
    with Runtime(settings) as rt:
        assert settings.offline is not None
        rt.start_offline(settings.offline)
        rt.effects[B] = (erig.v2, erig.eng)
        rt.writers[B] = erig.wrig.w
        try:
            adapter = rt.effects_engine()
            assert adapter is not None and rt.effects_engine() is adapter
            with TestClient(build_app(rt), base_url="https://ui.example", headers={
                    "x-hue-bridge-ui-secret": "fixture-only-secret", "x-hue-bridge-ui-principal": "ace",
                    "origin": "https://ui.example"}) as client:
                client.headers["x-hue-bridge-ui-csrf"] = client.get("/api/csrf").json()["csrf"]
                response = client.post("/api/write/effects/run", json={"bridge_id": B, "lights": ["8"],
                    "spec": {"kind": "candle", "colour": [0.52, 0.41], "band": [40, 254], "flicker_s": 0.1}})
                assert response.status_code == 200, response.text
                oid = response.json()["op"]["op_id"]
                page = client.get("/effects?tab=running")
                assert page.status_code == 200 and "Runs on Hue Bridge UI" in page.text and oid in page.text
                stopped = client.post(f"/api/write/effects/{oid}/stop")
                assert stopped.status_code == 200 and stopped.json()["op"]["restore"] == {"8": "ok"}
        finally:
            # erig owns these handles; Runtime owns only its UI store/cache in this fixture.
            rt.effects.clear()
            rt.writers.clear()
