"""Effects page seam: what the web layer asks of the effects engine, and the words it shows.

`web/` never imports `stream/` (import contract). The runtime passes an object that
implements `EffectsEngine`; until the engine lands (build 2), `Runtime.effects()` returns None and the
page is read-only. An op is the `HostOpsStore.op()` projection (`stream/journal.py`): `op_id, residency,
bridge_id, lights, spec, state, reconnects, restore{light: result}, close_reason, started_at`, plus two
optional keys the engine adds for the UI: `holder` (the untrusted label of whoever took the slot) and
`dismissed`.

Undo: after Start the toast's Undo is Stop & restore; after Stop there is no Undo, only "Run
again"; a sequence's Install keeps its receipt Undo (= uninstall), and uninstalling a running sequence
is stop + restore first (the engine's job, not the page's).
"""

from __future__ import annotations

import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from hue_bridge_ui.core.receipts import Receipt
from hue_bridge_ui.model.effects import Effect
from hue_bridge_ui.model.effects import Sequence as SequenceSpec

__all__ = [
    "BADGE",
    "BUDGET_CMDS_S",
    "LIVE_STATES",
    "RECENT_S",
    "RECONNECT_ATTEMPTS",
    "TABS",
    "EffectsEngine",
    "ObligationControl",
    "RowView",
    "SequenceView",
    "ct_to_xy",
    "refusal_words",
    "row_view",
    "running_count",
    "sequence_view",
    "since",
    "split_rows",
    "swatches",
]

RECONNECT_ATTEMPTS = 3  # +1, +2, +4 s
BADGE: Mapping[str, tuple[str, str]] = {
    "host": ("Runs on Hue Bridge UI", "stops if Hue Bridge UI stops; restores your lights"),
    "bridge": ("Stored on bridge", "keeps running without Hue Bridge UI"),
}
_NAMES = {"candle": "Candle", "palette_cycle": "Palette cycle", "sequence": "Sequence"}
_LIVE = frozenset({"intent", "activating", "running", "reconnecting"})
LIVE_STATES: frozenset[str] = frozenset({"activating", "running", "reconnecting"})  # direct writes refused
TABS = ("run", "bridge", "running")
BUDGET_CMDS_S = 0.5  #
RECENT_S = 24 * 3600  # a clean stop shows under Recent for a day after it started, then drops off the page


class EffectsEngine(Protocol):
    """Implemented by build 2's `control/EffectsControl` (host ops via `stream/`, bridge ops via the compiler).
    Every refusal raises `hue_bridge_ui.writer.errors.WriteRefused` with a reason from `refusal_words`."""

    def bridges(self) -> frozenset[str]: ...  # writable_bridges AND effects_bridges

    def ops(self) -> list[dict[str, Any]]: ...  # open ops + closed ones that still need the owner (not dismissed)

    def start(self, bridge_id: str, lights: tuple[str, ...], spec: Effect, principal: str) -> dict[str, Any]: ...

    def stop(self, op_id: str, principal: str) -> dict[str, Any]: ...

    def restore(self, op_id: str, principal: str) -> dict[str, Any]: ...  # only for a `failed` light restore

    def dismiss(self, op_id: str, principal: str) -> None: ...

    def sequences(self, bridge_id: str) -> list[dict[str, Any]]: ...

    def install_sequence(self, bridge_id: str, name: str, spec: SequenceSpec, principal: str) -> Receipt: ...

    def start_sequence(self, bridge_id: str, receipt_id: str, principal: str) -> dict[str, Any]: ...

    def uninstall_sequence(self, bridge_id: str, receipt_id: str, principal: str) -> Receipt: ...


class ObligationControl(Protocol):
    """In-server restore / ack of a closed effect's open restore obligations. Implemented by
    the stream service's `Obligations` (the runtime hands it in); ids are `<op_id>-<light>`."""

    def obligations(self) -> list[dict[str, Any]]: ...

    def bridge_of(self, obligation_id: str) -> str | None: ...  # None: no such open obligation

    def restore(self, obligation_id: str, principal: str) -> dict[str, Any]: ...

    def ack(self, obligation_id: str, principal: str, why: str) -> None: ...


@dataclass(frozen=True, slots=True)
class RowView:
    op_id: str
    effect: str
    residency: str
    badge: str
    badge_hint: str
    bridge_id: str
    lights: tuple[str, ...]
    started_at: float | None
    state: str  # the words on the row
    tone: str  # ok | warn | bad (DESIGN.md semantic colours)
    actions: tuple[str, ...]  # stop | restore | run_again | dismiss
    spec: Mapping[str, Any]
    recent: bool = False  # a clean stop ("stopped, lights restored"): nothing left to decide, listed under Recent


@dataclass(frozen=True, slots=True)
class SequenceView:
    receipt_id: str
    name: str
    steps: int
    dwell_s: float
    rules: int
    running: bool
    op_id: str | None
    loop: bool = True


UNKNOWN_OWNER_WORDS = "Stream dropped. Couldn't confirm this light is still yours to restore."


def _effect_name(op: Mapping[str, Any]) -> str:
    spec = op.get("spec")
    kind = spec.get("kind") if isinstance(spec, Mapping) else None
    return _NAMES.get(str(kind), "Effect")


def row_view(op: Mapping[str, Any], light_names: Mapping[str, str] | None = None) -> RowView:
    """The Running row for one op: its state in words and the actions it offers. A preempted row
    offers Dismiss only: there is no override and no "restore anyway"."""
    names = light_names or {}
    state = str(op.get("state") or "")
    reason = op.get("close_reason")
    rr = op.get("restore")
    restore: Mapping[str, Any] = rr if isinstance(rr, Mapping) else {}
    failed = [names.get(lid, f"light {lid}") for lid, r in restore.items() if r == "failed"]
    stale = [lid for lid, r in restore.items() if r == "skipped_stale"]
    acts: tuple[str, ...]
    if state in ("intent", "activating"):
        words, tone, acts = "starting", "warn", ("stop",)
    elif state == "running":
        words, tone, acts = "running", "ok", ("stop",)
    elif state == "reconnecting":
        words, tone, acts = f"reconnecting {int(op.get('reconnects') or 0)}/{RECONNECT_ATTEMPTS}", "warn", ("stop",)
    elif state in ("stopping", "reconciling"):
        words, tone, acts = "stopping, restoring your lights", "warn", ()
    elif state == "preempted" or reason == "preempted":
        holder = str(op.get("holder") or "another app")
        words, tone, acts = f"taken over by {holder}", "warn", ("dismiss",)
    elif failed and set(op.get("unknown_owner") or ()) >= {lid for lid, r in restore.items() if r == "failed"}:
        # Restore = in-server restore to the pre-image (takeover rechecked); Dismiss = Keep (ack, who/why)
        words, tone, acts = UNKNOWN_OWNER_WORDS, "bad", ("restore", "dismiss")
    elif failed:
        words, tone, acts = f"restore failed on {', '.join(failed)}", "bad", ("restore", "dismiss")
    elif stale:
        words, tone, acts = "not restored: lights changed since", "warn", ("dismiss",)
    elif reason == "interrupted":  # restart restores, never resumes
        words, tone, acts = "stopped by restart, run again", "warn", ("run_again", "dismiss")
    elif reason == "failed":
        words, tone, acts = "failed, lights restored", "bad", ("run_again", "dismiss")
    else:
        words, tone, acts = "stopped, lights restored", "ok", ("run_again", "dismiss")
    recent = words == "stopped, lights restored"
    res = str(op.get("residency") or "host")
    badge, hint = BADGE.get(res, BADGE["host"])
    started = op.get("started_at")
    spec = op.get("spec")
    return RowView(op_id=str(op.get("op_id")), effect=_effect_name(op), residency=res, badge=badge, badge_hint=hint,
                   bridge_id=str(op.get("bridge_id") or ""), lights=tuple(str(x) for x in op.get("lights") or ()),
                   started_at=float(started) if isinstance(started, (int, float)) else None, state=words, tone=tone,
                   actions=acts, spec=spec if isinstance(spec, Mapping) else {}, recent=recent)


def split_rows(rows: Sequence[RowView], now: float | None = None) -> tuple[list[RowView], list[RowView]]:
    """(Running list, Recent list) for the Running tab. Live effects and every row that still needs a
    decision (restore failed, taken over, not restored, stopped by a restart, failed) stay in the Running list; clean
    stops go to Recent, and a clean stop that started more than `RECENT_S` ago is left off the page (Hue Bridge UI keeps its
    record until Clear all or Dismiss; nothing is sent to a bridge either way)."""
    t = time.time() if now is None else now
    main = [r for r in rows if not r.recent]
    recent = [r for r in rows if r.recent and (r.started_at is None or t - r.started_at <= RECENT_S)]
    recent.sort(key=lambda r: -(r.started_at or 0))
    return main, recent


def since(t: float, now: float | None = None) -> str:
    """'just now' / '12 min ago' / '3 h ago' for an epoch second (server clock; no timezone to get wrong)."""
    m = round(((time.time() if now is None else now) - t) / 60)
    if m < 1:
        return "just now"
    return f"{m} min ago" if m < 60 else f"{round(m / 60)} h ago"


def running_count(ops: Sequence[Mapping[str, Any]]) -> int:
    """The header count: ops still driving lights (live states). Rows waiting on the owner are not 'running'."""
    return sum(1 for op in ops if op.get("state") in _LIVE)


def sequence_view(doc: Mapping[str, Any]) -> SequenceView:
    sp = doc.get("spec")
    spec: Mapping[str, Any] = sp if isinstance(sp, Mapping) else {}
    steps = len(spec.get("steps") or ())
    return SequenceView(receipt_id=str(doc.get("receipt_id")), name=str(doc.get("name") or "Sequence"), steps=steps,
                        dwell_s=float(spec.get("dwell_s") or 0), rules=steps + 1, running=bool(doc.get("running")),
                        op_id=str(doc["op_id"]) if doc.get("op_id") else None, loop=spec.get("loop") is not False)


# refusal reason -> the sentence shown (the JS has the same table, `FX_WHY` in static/app.js)
_REFUSALS: Mapping[str, str] = {
    "slot_busy": "Entertainment slot in use by {detail}. Nothing was sent.",
    "effect_already_running": "An effect is already running on this bridge ({detail}). One at a time; nothing was sent.",
    "light_in_running_effect": "An effect is driving light {detail}. Stop the effect first; nothing was sent.",
    "light_not_streamable": "{detail} cannot stream. Nothing was sent.",
    "too_many_ours_configs": "Hue Bridge UI already keeps 4 effect setups on this bridge. Nothing was sent.",
    "no_running_effect": "That effect is not running any more. Reload the page.",
    "host_op_active": "Another effect is already driving {detail}. Stop it first; nothing was sent.",
    "not_streamable": "{detail} is an on/off plug or cannot stream. Nothing was sent.",
    "too_many_lights": "An effect drives at most 10 lights. Nothing was sent.",
    "bridge_not_effects": "Effects are switched off on this bridge. Nothing was sent.",
    "bridge_not_writable": "This bridge is read-only for Hue Bridge UI. Nothing was sent.",
    "capacity": "Not enough room on the bridge: {detail}. Nothing was sent.",
    "budget": "Too many sequences stepping at once on this bridge: {detail}. Nothing was sent.",
    "effect_spec": "That effect is not valid: {detail}. Nothing was sent.",
    "not_restorable": "Nothing to restore on this effect.",
    "restore_pending": "Light {detail} still waits for its restore from an earlier effect. Restore or dismiss it first; "
                       "nothing was sent.",
    "restore_not_safe": "Light {detail} is in use by another app or cannot be read right now. Nothing was sent; the "
                        "restore still waits.",
    "ack_needs_why": "Say why it is safe to leave that light as it is. Nothing was recorded.",
    "unknown_op": "That effect is no longer listed. Reload the page.",
}


def ct_to_xy(mireds: int) -> tuple[float, float]:
    """A white's xy on the Planckian locus (Kim et al. cubic spline, 1667..25000 K), 4 decimals."""
    t = max(1667.0, min(25000.0, 1e6 / mireds))
    if t <= 4000:
        x = -0.2661239e9 / t ** 3 - 0.2343589e6 / t ** 2 + 0.8776956e3 / t + 0.179910
    else:
        x = -3.0258469e9 / t ** 3 + 2.1070379e6 / t ** 2 + 0.2226347e3 / t + 0.240390
    if t <= 2222:
        y = -1.1063814 * x ** 3 - 1.34811020 * x ** 2 + 2.18555832 * x - 0.20219683
    elif t <= 4000:
        y = -0.9549476 * x ** 3 - 1.37418593 * x ** 2 + 2.09137015 * x - 0.16748867
    else:
        y = 3.0817580 * x ** 3 - 5.87338670 * x ** 2 + 3.75112997 * x - 0.37001483
    return round(x, 4), round(y, 4)


def swatches(palette: Sequence[tuple[str, int | None, tuple[float, float] | None, Any]]) -> list[dict[str, Any]]:
    """DESIGN tokens for the effect pickers: the scene creator's 12 named colours, each as xy."""
    out = []
    for name, ct, xy, rgb in palette:
        pt = xy if xy is not None else ct_to_xy(int(ct or 370))
        out.append({"name": name, "x": pt[0], "y": pt[1], "rgb": rgb})
    return out


def refusal_words(reason: str, detail: str = "") -> str:
    tmpl = _REFUSALS.get(reason)
    return tmpl.format(detail=detail or "another app") if tmpl else f"Refused ({reason}). Nothing was sent."
