"""Measured on a bridge, 2026-11-02 19:32: a scene PUT carrying `lightstates` is answered one LEAF at a
time (`/scenes/<id>/lightstates/8/on`), measured on the bridge. validate_ack must account for an object field by
its leaves, and still refuse a leaf it was not asked for or a missing one."""
from __future__ import annotations

import pytest

from tests.harness import coordinator as c

PATH = "/scenes/04q9HGADkB2XWxy"
BODY = {"lightstates": {"8": {"bri": 41, "on": True, "xy": [0.5, 0.41]}}, "name": "Hue Bridge UI c4 e2e saved"}
PUT = "PUT"  # a name: validate_ack only classifies replies, it sends nothing (tests/test_exemptions.py)
# verbatim from a v1 bridge (fw 1.7x), a live run's body replayed by hand
MEASURED = [{"success": {PATH + "/lightstates/8/on": True}}, {"success": {PATH + "/lightstates/8/bri": 41}},
            {"success": {PATH + "/lightstates/8/xy": [0.5, 0.41]}}, {"success": {PATH + "/name": "Hue Bridge UI c4 e2e saved"}}]


def test_scene_lightstates_answered_per_leaf_is_definite() -> None:
    c.validate_ack(200, MEASURED, PUT, PATH, BODY)


def test_a_leaf_error_answers_that_leaf() -> None:
    reply = MEASURED[:1] + [{"error": {"type": 7, "address": PATH + "/lightstates/8/bri", "description": "invalid"}}] \
        + MEASURED[2:]
    c.validate_ack(200, reply, PUT, PATH, BODY)


@pytest.mark.parametrize("reply", [
    MEASURED[1:],                                                              # lightstates/8/on never answered
    MEASURED[:1] + [{"success": {PATH + "/lightstates/8/bri": 42}}] + MEASURED[2:],   # wrong value
    MEASURED + [{"success": {PATH + "/lightstates/9/on": True}}],              # a leaf it was not asked for
    MEASURED[:3],                                                              # name never answered
])
def test_scene_lightstates_ack_that_misses_or_invents_a_leaf_is_unresolved(reply: list[dict[str, object]]) -> None:
    with pytest.raises(RuntimeError, match="unresolved"):
        c.validate_ack(200, reply, PUT, PATH, BODY)


def test_a_partial_scene_leaf_selection_is_not_failed_for_the_deselected_case(monkeypatch: pytest.MonkeyPatch) -> None:
    """`pytest tests/e2e/test_c4_scenes.py -k test_12` must not fail the session for the case it
    did not select; it just writes no completion record (the coordinator row runs both and grades on the record)."""
    import types

    import tests.e2e.conftest as conf
    import tests.e2e.test_c4_scenes as c4
    monkeypatch.setattr(c4, "finish_c4_scenes", lambda exitstatus: False)  # the full grade would refuse a subset
    f = "tests/e2e/test_c4_scenes.py"
    t12 = types.SimpleNamespace(fspath=f, name="test_12_scene_depth_try_discard_save_delete")
    t13 = types.SimpleNamespace(fspath=f, name="test_13_duplicate_foreign_scene_as_mine_foreign_byte_equal")
    cfg = types.SimpleNamespace(getoption=lambda name: "acceptance")
    session = types.SimpleNamespace(items=[t12], config=cfg, exitstatus=0)
    conf.pytest_sessionfinish(session, 0)  # type: ignore[arg-type]
    assert session.exitstatus == 0
    session.items = [t12, t13]  # both cases selected: graded, and a failed grade fails the session
    conf.pytest_sessionfinish(session, 0)  # type: ignore[arg-type]
    assert session.exitstatus == pytest.ExitCode.TESTS_FAILED
