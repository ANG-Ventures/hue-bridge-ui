"""Ack accounting: synthetic keys only, no bridge writes."""
from __future__ import annotations

import pytest

from tests.harness import coordinator as c

PATH, BODY = "/lights/8/state", {"on": False, "bri": 253}
# verbs held in names: validate_ack only classifies replies, it sends nothing (tests/test_exemptions.py)
PUT, POST = "PUT", "POST"


# an ack must cover every requested field at its path
@pytest.mark.parametrize("reply", [
    [{"success": {"/lights/8/state/on": False}}],                                   # bri missing
    [{"success": {"/lights/8/state/on": False}}, {"success": {"/lights/8/state/on": False}}],
    [{"success": {"/lights/8/state/on": False}},
     {"error": {"type": 6, "address": "/lights/8/state/ct", "description": "parameter not available"}}],
])
def test_put_ack_missing_a_requested_field_is_unresolved(reply):
    with pytest.raises(RuntimeError, match="unresolved"):
        c.validate_ack(200, reply, PUT, PATH, BODY)


@pytest.mark.parametrize("reply", [
    [{"success": {"/lights/8/state/on": False}}, {"success": {"/lights/8/state/bri": 253}}],
    [{"success": {"/lights/8/state/on": False, "/lights/8/state/bri": 253}}],
    [{"success": {"/lights/8/state/on": False}},
     {"error": {"type": 201, "address": "/lights/8/state/bri", "description": "device is set to off"}}],
    [{"error": {"type": 3, "address": "/lights/8", "description": "resource, /lights/8, not available"}}],
])
def test_put_ack_accounting_for_every_field_is_definite(reply):
    c.validate_ack(200, reply, PUT, PATH, BODY)


# device_config: a light's `config.startup` is an object; the bridge answers one success per sub-key
# written, at `/lights/N/config/startup/<sub>` (Hue v1 config envelope). Every sub-key must be answered.
STARTUP_PATH = "/lights/8/config"
STARTUP_BODY = {"startup": {"mode": "custom", "customsettings": {"bri": 100}}}


def test_put_ack_nested_startup_is_definite():
    c.validate_ack(200, [{"success": {"/lights/8/config/startup/mode": "custom"}},
                         {"success": {"/lights/8/config/startup/customsettings": {"bri": 100}}}],
                   PUT, STARTUP_PATH, STARTUP_BODY)


def test_put_ack_nested_startup_with_a_subkey_error_is_definite():
    """A mixed answer (one sub-key accepted, one refused) is a definite outcome."""
    c.validate_ack(200, [{"success": {"/lights/8/config/startup/mode": "custom"}},
                         {"error": {"type": 7, "address": "/lights/8/config/startup/customsettings",
                                    "description": "invalid value"}}],
                   PUT, STARTUP_PATH, STARTUP_BODY)


@pytest.mark.parametrize("reply", [
    [{"success": {"/lights/8/config/startup/mode": "custom"}}],                                 # customsettings missing
    [{"success": {"/lights/8/config/startup/mode": "safety"}},                                  # wrong value
     {"success": {"/lights/8/config/startup/customsettings": {"bri": 100}}}],
    [{"success": {"/lights/8/config/startup/mode": "custom"}},                                  # unrequested sub-key
     {"success": {"/lights/8/config/startup/configured": True}}],
])
def test_put_ack_nested_startup_missing_or_wrong_is_unresolved(reply):
    with pytest.raises(RuntimeError, match="unresolved"):
        c.validate_ack(200, reply, PUT, STARTUP_PATH, STARTUP_BODY)


# a create ack naming a $ref placeholder is not a bridge id
def test_post_ack_with_symbolic_ref_id_is_unresolved():
    with pytest.raises(RuntimeError, match="unresolved"):
        c.validate_ack(200, [{"success": {"id": "$ref:x"}}], POST, "/sensors")
    c.validate_ack(200, [{"success": {"id": "111"}}], POST, "/sensors")  # control


# a -k expression is not a file selection
def test_k_expression_does_not_count_as_a_file_selection():
    with pytest.raises(c.CoordinatorRefused, match="unsupported"):
        c.validate_selection(["-k", "tests/compiler/test_goldens.py or not nonexistent",
                              "--mode=acceptance", f"--bridge={c.BRIDGE}"])
    c.validate_selection(["tests/compiler/test_goldens.py::test_golden[24_warn_dim_then_off]", "--mode=acceptance",
                          f"--bridge={c.BRIDGE}"])  # control


# device_config: a v1 bridge echoes a light name normalized (ASCII ' -> U+2019).
# Shape recorded by the operator's inverse PUT /lights/8 {"name": "Sam's Closet Light"}.
REAL_RENAME_ACK = [{"success": {"/lights/8/name": "Sam\u2019s Closet Light"}}]


def test_put_ack_real_rename_echo_is_definite():
    c.validate_ack(200, REAL_RENAME_ACK, PUT, "/lights/8", {"name": "Sam\u2019s Closet Light"})
    # the ASCII apostrophe the bridge echoes as U+2019 is the same name
    c.validate_ack(200, [{"success": {"/lights/8/name": "Sam\u2019s Closet Light"}}], PUT, "/lights/8",
                   {"name": "Sam's Closet Light"})


@pytest.mark.parametrize("reply", [
    [{"success": {"/lights/8/name": ""}}],                     # empty echo
    [{"success": {"/lights/8/name": 7}}],                      # not a name
    [{"success": {"/lights/8/config/name": "x"}}],             # another field
    [{"success": {"/lights/8/name": "Other"}}],                # another name (readback decides)
])
def test_put_ack_bad_rename_echo_is_unresolved(reply):
    with pytest.raises(RuntimeError, match="unresolved"):
        c.validate_ack(200, reply, PUT, "/lights/8", {"name": "Sam's Closet Light"})


def test_put_ack_parent_startup_echo_is_definite():
    """The bridge may answer the object field at its own path."""
    c.validate_ack(200, [{"success": {"/lights/8/config/startup": {"mode": "safety"}}}],
                   PUT, "/lights/8/config", {"startup": {"mode": "safety"}})


# MEASURED (2026-11-02 15:03, proxy log raw reply): a v1 bridge answers
# PUT /lights/8/config {"startup": {"mode": "safety"}} with the `config/` segment doubled.
MEASURED_STARTUP_ACK = [{"success": {"/lights/8/config/config/startup/mode": "safety"}}]
MEASURED_RENAME_ACK = [{"success": {"/lights/8/name": "Jody\u2019s Closet Light"}}]


def test_put_ack_measured_startup_echo_is_definite():
    c.validate_ack(200, MEASURED_STARTUP_ACK, PUT, "/lights/8/config", {"startup": {"mode": "safety"}})


def test_put_ack_measured_rename_echo_is_not_an_answer():
    """Measured: a v1 bridge answered PUT name "Closet test" echoing a different name. That echo does not say
    what was stored, so it is not a definite ack; the recording proxy settles it by its own readback
    (`ok:readback`, test_proxy_gate test_unknown_ack_shape_settles_by_readback)."""
    with pytest.raises(RuntimeError, match="unresolved"):
        c.validate_ack(200, MEASURED_RENAME_ACK, PUT, "/lights/8", {"name": "Closet test"})


@pytest.mark.parametrize("reply", [
    [{"success": {"/lights/8/config/config/startup/mode": "powerfail"}}],     # wrong value
    [{"success": {"/lights/8/config/config/config/startup/mode": "safety"}}],  # tripled: not a field we wrote
    [{"success": {"/lights/8/config/config/startup/configured": True}}],      # unrequested sub-key
])
def test_put_ack_doubled_config_echo_still_checked(reply):
    with pytest.raises(RuntimeError, match="unresolved"):
        c.validate_ack(200, reply, PUT, "/lights/8/config", {"startup": {"mode": "safety"}})


def test_device_config_completion_requires_live_all_restored(tmp_path):
    import json
    run = "00000000-0000-0000-0000-000000000001"
    owner = c.Ownership(tmp_path, run, "device_config")
    owner.acquire()
    try:
        directory = tmp_path / run
        path = directory / "device-config-completed.json"
        base = {"run": run, "tier": "live", "passed": 4, "restored": True}
        for change in ({"run": "other"}, {"tier": "offline"}, {"passed": 3}, {"restored": False}):
            path.write_text(json.dumps(base | change))
            assert not owner.completed(directory)
        path.write_text(json.dumps(base))
        assert owner.completed(directory)
    finally:
        owner.close()


def test_device_config_selection_requires_the_complete_suite():
    c.validate_selection(["tests/e2e/test_c6_device_config.py", "-q", "--proxy"])
    for args in (["tests/e2e/test_c6_device_config.py::test_device_config_light_startup_readback_revert"],
                 ["tests/e2e/test_c6_device_config.py", "tests/compiler/test_goldens.py"],
                 ["tests/e2e/test_c6_device_config.py", "-k", "startup"]):
        with pytest.raises(c.CoordinatorRefused):
            c.validate_selection(args)
