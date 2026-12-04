"""The ONE slot decision and the ONE deferred-restore predicate.

`slot_verdict` is the only reader of entertainment-slot state: start, reconnect, replace, the
reconciler and the supervisor all ask it. `restore_is_safe` is the only staleness rule, for both
residencies.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from hue_bridge_ui.writer.writer import signature_matches

__all__ = ["STALE_AFTER_S", "Slot", "Verdict", "holder_label", "restore_is_safe", "slot_verdict"]

STALE_AFTER_S = 15 * 60.0  # a deferred restore runs only if the effect closed <= 15 min ago


class Slot(StrEnum):
    start_ok = "start_ok"
    ours_running = "ours_running"
    busy = "busy"
    preempted = "preempted"


@dataclass(frozen=True, slots=True)
class Verdict:
    slot: Slot
    holder: str | None = None  # untrusted label of whoever holds the slot (busy / preempted)


def _streamer(cfg: Mapping[str, Any]) -> str | None:
    s = cfg.get("active_streamer")
    rid = s.get("rid") if isinstance(s, Mapping) else None
    return rid if isinstance(rid, str) and rid else None


def holder_label(cfg: Mapping[str, Any]) -> str:
    name = (cfg.get("metadata") or {}).get("name") if isinstance(cfg.get("metadata"), Mapping) else None
    who = _streamer(cfg) or "unknown streamer"
    return f"{name or cfg.get('id', '?')} ({who})"


def slot_verdict(configs: Sequence[Mapping[str, Any]], ours_id: str, our_app_id: str, *, running: bool) -> Verdict:
    """`configs`: every v2 `entertainment_configuration` on the bridge, as just read. `running`: the op
    is `running`/`reconnecting` (it held the slot), as opposed to starting or reconciling.

    - ours active with OUR streamer -> `ours_running`;
    - ours active with any other (or no) streamer -> `preempted` if running, else `busy`;
    - another configuration active -> `preempted` if running, else `busy`;
    - every configuration inactive -> `start_ok` (start, or the reconnect path when running)."""
    ours = next((c for c in configs if c.get("id") == ours_id), None)
    if ours is not None and ours.get("status") == "active":
        if _streamer(ours) == our_app_id:
            return Verdict(Slot.ours_running)
        return Verdict(Slot.preempted if running else Slot.busy, holder_label(ours))
    other = next((c for c in configs if c.get("id") != ours_id and c.get("status") == "active"), None)
    if other is not None:
        return Verdict(Slot.preempted if running else Slot.busy, holder_label(other))
    return Verdict(Slot.start_ok)


def act_refusal(act: str, *, app_id: str | None = None, cfg: Mapping[str, Any] | None = None,
                light_state: Mapping[str, Any] | None = None) -> str | None:
    """INVARIANT (the one predicate): immediately before a bridge-affecting write or a `verified: ok` record,
    the caller re-reads the LIVE object and asks this; a non-None answer is a refusal (fail closed, never a write).

        stop_put     the configuration as read now: active under another streamer -> slot_held_by_another_app (08f0)
        start_put    same holder rule as stop (the start guard's pre-append gap)
        gc_delete    the GC victim as read now: active, or any streamer on it -> gc_victim_active (094f)
        restore_put  the light as read now: reachable must be True -> light_unreachable (90a5)
        verified_ok  the readback the `ok` is recorded from: reachable must be True -> light_unreachable (90a5)

    The holder of OUR lights before a restore is `lifecycle.observe` (`_check_not_taken`) and the staleness rule is
    `restore_is_safe`; both are re-run on the same fresh reads."""
    if act in ("stop_put", "start_put"):  # ours active with no streamer is not ours either (cell 4)
        if cfg is not None and cfg.get("status") == "active" and _streamer(cfg) != app_id:
            return "slot_held_by_another_app"
        return None
    if act == "gc_delete":
        if cfg is not None and (cfg.get("status") == "active" or _streamer(cfg) is not None):
            return "gc_victim_active"
        return None
    if act in ("restore_put", "verified_ok"):
        return None if light_state is not None and light_state.get("reachable") is True else "light_unreachable"
    raise ValueError(f"act {act!r}")


def restore_is_safe(readback: Mapping[str, Any], last_commanded: Mapping[str, Any] | None,
                    closed_at: float, now: float, gamut: Sequence[Sequence[float]] | None = None) -> bool:
    """A DEFERRED restore may write only if the light still shows the last state we commanded (last frame
    for host, last step for bridge) and the effect closed <= 15 min ago. Immediate restores skip this."""
    if last_commanded is None or now - closed_at > STALE_AFTER_S or now < closed_at:
        return False
    return signature_matches(last_commanded, readback, gamut)
