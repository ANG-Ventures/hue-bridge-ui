"""The ONE stop / preempt / restore decision.

`decide(state, obs, refused)` is the only place that decides what ending an op does. `_finish` (stop, stop_all,
start failure, the supervisor's own end) and `reconcile` all observe once (`observe`) and obey the table; none of
them decides on its own.

    state     the op's journaled state
    obs       ONE configuration read, judged against the op's own lights:
                ours_active        our configuration active with OUR streamer
                ours_inactive      ours inactive and nothing active on any of our lights
                foreign_ours       another streamer on our configuration, or an active configuration whose
                                   members intersect our lights (incl. members we cannot resolve)
                foreign_elsewhere  an active configuration that shares none of our lights (not preemption)
                unreadable         the read failed
    refused   the v2 writer refused our stop PUT at write time (`slot_held_by_another_app`): it positively saw
              another streamer on our configuration

Actions: stop_restore (PUT stop, then restore), restore (no stop PUT), preempt (persist `preempted`, close, no
restore), retry (leave the op open; nothing written), close (nothing to restore). Every cell is written out below;
there is no default branch (`decide` raises KeyError on an unknown state).

How each cell is decided. The principle for every cell: never write over a
light another app may own, and never report success we did not verify.

    cell 1  running/reconnecting x foreign_elsewhere -> restore. A configuration on OTHER lights is not preemption:
        the slot is single-tenant so we cannot stream on, but our lights are still ours; the op closes
        `failed` (`stream_slot_taken_elsewhere`).
    cell 2  any activated state x unreadable -> retry. We cannot tell ours from foreign, so nothing is written; the op
        stays open, the engine retries on its cadence and pages once after 3 consecutive unreadable reads over >= 60 s.
    cell 3  preemption from activating/stopping/reconciling is ONE `effect_closed` carrying `preempted_not_restored` per
        light, with no new journal transition: build 1's journal replay (the rollback image) only knows
        `preempted` from running/reconnecting, and rollback safety beats a tidier journal.
    cell 4  our configuration active with no streamer is foreign_ours: we did not see it go idle by our hand.
    cell 5  a member rid we cannot resolve on a foreign active configuration intersects our lights (fail closed).
    cell 6  a durable failed restore holds `stop --all` at 1 until a later `ok` or an operator ack (service.py).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from enum import StrEnum
from typing import Any

from hue_bridge_ui.stream.slot import _streamer

__all__ = ["Action", "Obs", "STATES", "TABLE", "decide", "observe"]


class Obs(StrEnum):
    ours_active = "ours_active"
    ours_inactive = "ours_inactive"
    foreign_ours = "foreign_ours"
    foreign_elsewhere = "foreign_elsewhere"
    unreadable = "unreadable"


class Action(StrEnum):
    stop_restore = "stop_restore"
    restore = "restore"
    preempt = "preempt"
    retry = "retry"
    close = "close"


STATES = ("intent", "activating", "running", "reconnecting", "stopping", "reconciling", "preempted", "closed")

_S, _R, _P, _T, _C = Action.stop_restore, Action.restore, Action.preempt, Action.retry, Action.close
_O = (Obs.ours_active, Obs.ours_inactive, Obs.foreign_ours, Obs.foreign_elsewhere, Obs.unreadable)


def _row(*a: Action) -> dict[Obs, Action]:
    assert len(a) == len(_O)
    return dict(zip(_O, a, strict=True))


#                                     ours_active ours_inactive foreign_ours foreign_elsewhere unreadable
TABLE: Mapping[tuple[str, bool], Mapping[Obs, Action]] = {
    # never activated: no start PUT was sent, nothing of ours to stop or restore (reconciler: `recovered`)
    ("intent", False):                _row(_C, _C, _C, _C, _C),
    ("intent", True):                 _row(_C, _C, _C, _C, _C),   # unreachable: intent sends no stop PUT
    # activated, in any live or ending state: one rule
    ("activating", False):            _row(_S, _R, _P, _R, _T),
    ("activating", True):             _row(_P, _P, _P, _P, _P),
    ("running", False):               _row(_S, _R, _P, _R, _T),
    ("running", True):                _row(_P, _P, _P, _P, _P),
    ("reconnecting", False):          _row(_S, _R, _P, _R, _T),
    ("reconnecting", True):           _row(_P, _P, _P, _P, _P),
    ("stopping", False):              _row(_S, _R, _P, _R, _T),
    ("stopping", True):               _row(_P, _P, _P, _P, _P),
    ("reconciling", False):           _row(_S, _R, _P, _R, _T),
    ("reconciling", True):            _row(_P, _P, _P, _P, _P),
    # preemption is durable: finish its close, whatever the bridge shows now
    ("preempted", False):             _row(_P, _P, _P, _P, _P),
    ("preempted", True):              _row(_P, _P, _P, _P, _P),
    ("closed", False):                _row(_C, _C, _C, _C, _C),
    ("closed", True):                 _row(_C, _C, _C, _C, _C),
}


def decide(state: str, obs: Obs, refused: bool = False) -> Action:
    return TABLE[(state, refused)][obs]


def _members(cfg: Mapping[str, Any]) -> list[str]:
    """Every entertainment service rid a configuration names (channels and locations)."""
    out: list[str] = []
    for ch in cfg.get("channels") or []:
        for m in (ch.get("members") or []) if isinstance(ch, Mapping) else []:
            if isinstance(m, Mapping):
                out.append(str((m.get("service") or {}).get("rid")))
    locs = cfg.get("locations")
    for sl in (locs.get("service_locations") or []) if isinstance(locs, Mapping) else []:
        if isinstance(sl, Mapping):
            out.append(str((sl.get("service") or {}).get("rid")))
    return out


def observe(configs: Sequence[Mapping[str, Any]], ours_id: str | None, app_id: str, lights: Sequence[str],
            ent: Mapping[str, str] | None) -> Obs:
    """`configs`: every v2 entertainment configuration, as just read; `ent`: v1 light -> entertainment rid, or None
    when that read failed. Ours active with our streamer wins (a bridge streams one configuration at a time). What the
    configuration read alone proves (our own configuration's streamer, nothing active anywhere) needs no `ent`;
    only judging a foreign configuration against our lights does, and without it that is `unreadable`."""
    ours = next((c for c in configs if ours_id is not None and c.get("id") == ours_id), None)
    if ours is not None and ours.get("status") == "active":
        return Obs.ours_active if _streamer(ours) == app_id else Obs.foreign_ours
    mine = set(lights)
    seen_elsewhere = False
    for c in configs:
        if c is ours or c.get("status") != "active":
            continue
        if ent is None:
            return Obs.unreadable
        by_rid = {v: k for k, v in ent.items()}
        rids = _members(c)
        if any(r not in by_rid for r in rids) or mine & {by_rid[r] for r in rids}:
            return Obs.foreign_ours  # a member we cannot resolve is not proof it spares our lights
        seen_elsewhere = True
    return Obs.foreign_elsewhere if seen_elsewhere else Obs.ours_inactive
