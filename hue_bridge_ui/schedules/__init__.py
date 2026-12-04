"""v0.2 clock schedules: the poll-time schedule alerts and the rekey plan.

  * `schedule_alerts()` (PURE): over the live bridge, our receipts, the current `hue_bridge_ui#sched`
    generation and the whitelist readback, three LOUD alerts, as amended by
    bridge probes (a schedule whose username is no
    longer whitelisted STILL FIRES, so a stale key is read from the whitelist, never from a missed fire):
      - `schedule_key_stale`  an ours schedule whose command generation is not the current one, or
                              is absent from the whitelist readback
      - `schedule_key_missing` the current generation is absent from the whitelist readback
      - `missed_fire`          an enabled ours schedule with a computable due time whose clock sensor
                              `lastupdated` has not reached due - jitter by due + jitter + 120 s
  * `rekey_plan()` (PURE): one `PUT /schedules/N {command}` per ours schedule, onto the new generation.
    `scripts/rekey_schedules.py` runs it through `BridgeWriter` (structural write on ours, receipted).

Times: schedule `created`/`starttime` and sensor `lastupdated` are bridge UTC; `localtime` is bridge
local; `utc_minus_local_s` converts (measured 28800 s on a test bridge, PST).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from hue_bridge_ui.core.address import Address, Class, LocaltimeForm, Resource, generation_token, key_token, localtime_form
from hue_bridge_ui.core.ownership import Ownership, OwnershipContext, classify
from hue_bridge_ui.core.refs import schedule_command_locator
from hue_bridge_ui.core.tag import tag_of

__all__ = ["MISSED_FIRE_GRACE_S", "ScheduleAlert", "due_times", "on_generation", "rekey_plan", "schedule_alerts"]

MISSED_FIRE_GRACE_S = 120  # (c): due + random_s + 120 s
_TS = "%Y-%m-%dT%H:%M:%S"


@dataclass(frozen=True, slots=True)
class ScheduleAlert:
    kind: str  # schedule_key_stale | schedule_key_missing | missed_fire
    schedule: str  # canonical address ("" for schedule_key_missing)
    detail: str


def _ts(v: object) -> datetime | None:
    if not isinstance(v, str):
        return None
    try:
        return datetime.strptime(v[:19], _TS)
    except ValueError:
        return None


def due_times(form: LocaltimeForm, body: Mapping[str, Any], *, utc_now: datetime,
              utc_minus_local_s: int) -> list[datetime]:
    """Every nominal due time (bridge UTC) of a schedule from its creation up to `utc_now`, by form.
    W-forms carry no `starttime` (measured): they count from `created`. F3/F4 count from `starttime`."""
    created = _ts(body.get("created"))
    off = timedelta(seconds=utc_minus_local_s)
    out: list[datetime] = []
    if form.form == "F2" and form.time is not None:
        d = datetime.strptime(form.time, _TS) + off
        return [d] if d <= utc_now else []
    if form.form in ("F3", "F4") and form.every_s:
        start = _ts(body.get("starttime")) or created
        if start is None:
            return []
        n = 1
        while True:
            d = start + timedelta(seconds=n * form.every_s)
            if d > utc_now or (form.times is not None and n > form.times):
                return out
            out.append(d)
            n += 1
    if form.form == "F1" and form.time is not None and form.mask is not None and created is not None:
        hh, mm, ss = (int(x) for x in form.time.split(":"))
        local_created = created - off
        day = local_created.replace(hour=hh, minute=mm, second=ss)
        while day - timedelta(days=1) >= local_created:
            day -= timedelta(days=1)
        while day + off <= utc_now:
            if day >= local_created and form.mask & (64 >> day.weekday()):
                out.append(day + off)
            day += timedelta(days=1)
    return out


def _ours(view: Mapping[tuple[Class, str], Resource], ctx: OwnershipContext) -> list[Resource]:
    return [r for (c, _), r in sorted(view.items(), key=lambda kv: (kv[0][0].value, int(kv[0][1])
                                                                    if kv[0][1].isdigit() else 0))
            if c is Class.schedules and classify(r, ctx).ownership is Ownership.ours]


def schedule_alerts(view: Mapping[tuple[Class, str], Resource], ctx: OwnershipContext, *, current: str,
                    whitelist: frozenset[str], utc_now: datetime, utc_minus_local_s: int) -> list[ScheduleAlert]:
    """The three LOUD schedule alerts (see the module doc). `current` = `key:sched@<hmac8>` or "";
    `whitelist` = hmac8 of every username in the last `/config.whitelist` readback."""
    out: list[ScheduleAlert] = []
    cur = key_token(current)
    if cur is not None and cur[1] not in whitelist:
        out.append(ScheduleAlert("schedule_key_missing", "", f"current generation @{cur[1]} is not in the whitelist"))
    for res in _ours(view, ctx):
        where = f"/schedules/{res.id}"
        loc = schedule_command_locator(res.body)
        if loc is not None:
            if cur is None or loc.hmac8 != cur[1]:
                out.append(ScheduleAlert("schedule_key_stale", where,
                                         f"command on @{loc.hmac8}, current @{cur[1] if cur else '-'}"))
            elif loc.hmac8 not in whitelist:
                out.append(ScheduleAlert("schedule_key_stale", where, f"@{loc.hmac8} left the whitelist"))
        form = localtime_form(res.body.get("localtime"))
        if res.body.get("status") != "enabled" or form is None or loc is None or not loc.sensor.isdigit():
            continue
        sensor = view.get((Class.sensors, loc.sensor))
        last = _ts(((sensor.body.get("state") or {}) if sensor is not None else {}).get("lastupdated"))
        late = timedelta(seconds=form.jitter_s + MISSED_FIRE_GRACE_S)
        early = timedelta(seconds=form.jitter_s)
        for due in reversed(due_times(form, res.body, utc_now=utc_now, utc_minus_local_s=utc_minus_local_s)):
            if due + late > utc_now:
                continue  # not overdue yet
            if last is None or last < due - early:
                out.append(ScheduleAlert("missed_fire", where, f"due {due.strftime(_TS)}Z, clock sensor "
                                                               f"{loc.sensor} last {last.strftime(_TS) if last else 'never'}"))
            break  # only the latest overdue fire is judged
    return out


def rekey_plan(view: Mapping[tuple[Class, str], Resource], ctx: OwnershipContext,
               new: str) -> list[tuple[Address, dict[str, Any], str | None]]:
    """`(address, {command}, expect_tag)` for every ours schedule whose command is not on `new`
    (`key:sched@<hmac8>`): the command rewritten to the new generation, everything else unchanged."""
    tok = key_token(new)
    if tok is None:
        raise ValueError(f"not a generation token: {new!r}")
    out: list[tuple[Address, dict[str, Any], str | None]] = []
    for res in _ours(view, ctx):
        loc = schedule_command_locator(res.body)
        if loc is None or loc.hmac8 == tok[1]:
            continue
        cmd = dict(res.body["command"])
        cmd["address"] = f"/api/{generation_token(*tok)}/sensors/{loc.sensor}/state"
        out.append((res.address, {"command": cmd}, tag_of(res)))
    return out


def on_generation(view: Mapping[tuple[Class, str], Resource], ctx: OwnershipContext,
                  hmac8: str) -> Sequence[str]:
    """Canonical addresses of every ours schedule whose command still names generation `hmac8`."""
    return [f"/schedules/{r.id}" for r in _ours(view, ctx)
            if (loc := schedule_command_locator(r.body)) is not None and loc.hmac8 == hmac8]
