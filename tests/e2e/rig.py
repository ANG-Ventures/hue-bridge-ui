"""Session results of the writer e2e run, shared by `conftest.py` hooks and `test_phase2.py`.

Lives in a plain module because pytest imports `conftest.py` under its own name: a dict defined
there and imported by a test file would be two different objects.
"""

from __future__ import annotations

from typing import Any

RESULTS: dict[str, Any] = {}

# The bridge probes: one raw-JSON evidence file per name. The coordinator's completion record for a
# `tests/e2e/test_p4_probes.py` start must list exactly these (tests/harness/coordinator.py `completed()`).
P4_PROBES: tuple[str, ...] = (
    "f2_oneshot", "f1_w127", "f4_r03", "f5_jitter", "removed_key_schedule", "whitelist_delete",
    "rlink_cap", "rlink_dangling", "rlink_crosskey", "rlink_cascade", "resourcedeleted", "byte_equal",
)


# schedule live: the checks the coordinator's `p4a_schedules` completion record must list
P4A_CHECKS: tuple[str, ...] = ("F1", "F1_excluded", "F2", "F3", "F4", "F5", "F5_control", "rotation", "negatives",
                               "byte_equal")


def group_scope_error(group: str, members: Any, light: str) -> str | None:
    """The live gate writes group `group` and restores light `light` only: it is safe ONLY while
    the group is exactly {light}. Returns why not, or None."""
    have = sorted(str(x) for x in (members or []))
    if have != [str(light)]:
        return f"group {group} lights are {have}, not exactly [{str(light)!r}]: refusing to run"
    return None
