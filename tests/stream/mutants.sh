#!/usr/bin/env bash
# Effects engine mutation gates. Same contract as tests/compiler/mutants.sh: each mutant
# edits ONE production line in a scratch copy and the named test must go RED; the unmutated copy must be GREEN.
#   tests/stream/mutants.sh <python>      -> exit 0 only when every baseline is green and every mutant red
set -u
PY_ARG=${1:-python3}
ROOT=$(cd "$(dirname "$0")/../.." && pwd)
case "$PY_ARG" in
  /*) PY=$PY_ARG ;;
  */*) PY="$(cd "$(dirname "$PY_ARG")" && pwd)/$(basename "$PY_ARG")" ;;
  *) PY=$(command -v "$PY_ARG") || { echo "mutants.sh: interpreter '$PY_ARG' not found" >&2; exit 3; } ;;
esac
"$PY" -c "import pytest" 2>/dev/null || { echo "mutants.sh: $PY cannot import pytest" >&2; exit 3; }
# HUE_MUTANTS_COMPILE_ONLY=1: apply every mutant to the source in memory and require that it compiles; no copy, no
# pytest (tests/lint/test_mutants_compile.py runs this in CI).
CHECK_ONLY=${HUE_MUTANTS_COMPILE_ONLY:-}
W=$(mktemp -d)
trap 'rm -rf "$W"' EXIT
rc=0; killed=0; total=0; applied=0; survived=0

run() {  # name file old new test [file2 old2 new2]: a second edit disables a redundant layer of the invariant
  local name=$1 file=$2 old=$3 new=$4 test=$5 file2=${6:-} old2=${7:-} new2=${8:-}
  if [ -n "${MUTANT_ONLY:-}" ] && [ "$name" != "$MUTANT_ONLY" ]; then return; fi
  local count=1
  case "$name" in reason) count=2 ;; frame-recognition) count=3 ;; esac
  local edits=("$file" "$old" "$new" "$count")
  [ -n "$file2" ] && edits+=("$file2" "$old2" "$new2" "$count")
  if [ "$CHECK_ONLY" = 1 ]; then
    [ -z "$old" ] && return
    total=$((total + 1))
    if "$PY" "$ROOT/tests/lint/mutant_edit.py" "$ROOT" - "${edits[@]}"; then
      applied=$((applied + 1)); echo "MUTANT $name: COMPILES"
    else
      case $? in 5) echo "MUTANT $name: SKIPPED (not shipped)" ;; *) echo "MUTANT $name: REFUSED"; rc=1 ;; esac
    fi
    return
  fi
  rm -rf "$W/t"; mkdir -p "$W/t"
  (cd "$ROOT" && tar --exclude .venv --exclude .git --exclude __pycache__ --exclude .scratch -cf - .) | (cd "$W/t" && tar -xf -)
  if [ -n "$old" ]; then
    total=$((total + 1))
    # exit 2 = anchor miss, 4 = the mutated file does not compile: neither is a mutant, both fail the gate
    "$PY" "$ROOT/tests/lint/mutant_edit.py" "$ROOT" "$W/t" "${edits[@]}" || {
      echo "MUTANT $name: REFUSED (rc $?)"; rc=1; return 2; }
    applied=$((applied + 1))
  fi
  local cmd="$PY -m pytest -q -p no:cacheprovider -p no:randomly $test"
  (cd "$W/t" && $cmd >"$W/out" 2>&1)
  local st=$?
  local tail; tail=$(grep -E "passed|failed|error" "$W/out" | tail -1)
  if [ -z "$old" ]; then
    if [ $st -ne 0 ]; then
      echo "BASELINE $name: NOT GREEN (rc $st)"; tail -25 "$W/out"; exit 3
    fi
    echo "BASELINE $name: GREEN ($tail)"
  elif [ "$st" -eq 1 ] && [ -n "$tail" ] && ! grep -qE 'ERROR collecting|SyntaxError|IndentationError' "$W/out"; then
    case "$name" in
      first-fault-enqueue|resumed-staleness|supervisor-fault|stop-confirm|reconcile-stop-confirm|unresolved-member|restore-takeover|restore-takeover-retry|intent-reconciling|clientkey-before-journal|intent-readbacks|restore-shared-lock|ack-forbid|duplicate-state-retry|skipped-stale-clears-failure|drop-schedule-start|drop-effects-start|drop-schedule-close|drop-effects-close)
        if ! grep -qE '^E +.*(AssertionError|assert |Failed:)' "$W/out" || grep -q 'timed out' "$W/out"; then
          echo "MUTANT $name: INVALID failure"; tail -25 "$W/out"; rc=1; return
        fi ;;
    esac
    echo "MUTANT $name: RED as required ($tail)"; killed=$((killed + 1))
  else
    echo "MUTANT $name: SURVIVED rc $st ($tail)"; rc=1; survived=$((survived + 1))
  fi
}

E=hue_bridge_ui/stream/engine.py
S=hue_bridge_ui/stream/slot.py
WR=hue_bridge_ui/writer/writer.py
TE=tests/stream/test_engine.py
TP=tests/stream/test_pure.py

T="$TE::test_kill_at_boundary_then_reconcile"
run reconciler-stub "" "" "" "$T"
run reconciler-stub "$E" '        for op in self.v2.store.open_ops(self.bridge_id):
            if op.get("residency") != "host":' '        for op in []:  # MUTANT: reconciler is a no-op
            if op.get("residency") != "host":' "$T"

T="$TP::test_slot_verdict_table"
run streamer-identity "" "" "" "$T"
run streamer-identity "$S" '        if _streamer(ours) == our_app_id:' '        if True:  # MUTANT: any streamer on our config counts as ours' "$T"

T="$TE::test_interlock_refuses_direct_and_revert_while_live_then_accepts"
run interlock "" "" "" "$T"
run interlock "$WR" '        self._check_interlock(plan, view)
' '' "$T"

T="$TE::test_restore_handle_refused_while_running_and_after_release"
run restore-window "" "" "" "$T"
# the window is checked by RestoreHandle._recheck, immediately before every PUT
run restore-window "hue_bridge_ui/writer/restore.py" '        if not self._allowed():
            raise WriteRefused(Code.HOST_OP_ACTIVE, "restore_outside_stopping", f"{self.op_id}:{light}")' '        if False:  # MUTANT: restore any time
            raise WriteRefused(Code.HOST_OP_ACTIVE, "restore_outside_stopping", f"{self.op_id}:{light}")' "$T"
run restore-window-batch "hue_bridge_ui/writer/restore.py" '        if not self._allowed():
            raise WriteRefused(Code.HOST_OP_ACTIVE, "restore_outside_stopping", self.op_id)

        def one(' '        if False:  # MUTANT: batch restore any time
            raise WriteRefused(Code.HOST_OP_ACTIVE, "restore_outside_stopping", self.op_id)

        def one(' "$T"

T="$TE::test_deferred_restore_skipped_when_light_changed_since"
run staleness "" "" "" "$T"
run staleness "$E" '                        if not ours and not any(restore_is_safe(rb, c, closed_at, self._now(), gamuts[lid])' '                        if False and not any(restore_is_safe(rb, c, closed_at, self._now(), gamuts[lid])' "$T" "$E" '                        if deferred is not None:' '                        if False:  # redundant validation disabled'

T="$TE::test_reconcile_restores_a_light_the_bridge_left_at_our_last_frame"
run frame-recognition "" "" "" "$T"
run frame-recognition "$E" 'is_effect_frame(effect, rb, gamuts[lid])' 'False' "$T"

T="$TE::test_foreign_goes_active_between_reconnect_attempts_zero_start_puts"
run reconnect-reverdict "" "" "" "$T"
run reconnect-reverdict "$E" '            if v in (Slot.busy, Slot.preempted):
                run.outcome = "preempted"
                return False
            committing_running = False
            try:' '            committing_running = False
            try:' "$T" "hue_bridge_ui/writer/v2.py" '                    if held:
                        raise' '                    if False:
                        raise'

T="$TE::test_preempted_no_reconnect_no_restore"
run preempt-no-restore "" "" "" "$T"
run preempt-no-restore "$E" '            if act is Action.preempt:
                return self._preempted(run)
            if act is Action.close:' '            if False:  # MUTANT: preemption restores like a failure
                return self._preempted(run)
            if act is Action.close:' "$T" \
  "$E" '                    if pending:  # the holder is re-read AFTER the attempt records, right before the PUTs' '                    if False:  # mutant (redundant layer)'

T="$TE::test_membership_change_between_reconnects_fails_and_restores"
run revalidate "" "" "" "$T"
run revalidate "$E" '                        self._check_pinned_map(run)
                    except WriteRefused:' '                        pass  # MUTANT: no confinement re-validation on reconnect
                    except WriteRefused:' "$T"

T="$TE::test_start_refused_while_another_configuration_streams"
run start-verdict "" "" "" "$T"
run start-verdict "$E" '            v = slot_verdict(cfgs, "", self.app_id, running=False)
            if v.slot is not Slot.start_ok:
                raise WriteRefused(Code.SLOT_BUSY, "slot_busy", v.holder or "")
            marks["reads"] = self._mono() - t_in' '            marks["reads"] = self._mono() - t_in' "$T"

T="$TE::test_closed_is_never_published_before_effect_closed_is_durable"
run closed-before-durable "" "" "" "$T"
run closed-before-durable "$E" '            self._close_restored(run.op_id, reason, results, {"frames_sent": run.frames_sent,' '            run.state = "closed"; self._runs.pop(run.op_id, None)  # MUTANT: published before commit
            self._close_restored(run.op_id, reason, results, {"frames_sent": run.frames_sent,' "$T"

# ---- configuration edits and preemption: one arm per finding
T="$TE::test_reconnect_on_ours_running_revalidates_the_channel_map"
run reconnect-ours-running-map "" "" "" "$T"
run reconnect-ours-running-map "$E" '                        self._check_pinned_map(run)
                    except WriteRefused:' '                        pass  # MUTANT: ours_running skips the map check
                    except WriteRefused:' "$T"

T="$TE::test_start_revalidates_the_channel_map_after_activation"
run start-acked-map "" "" "" "$T"
run start-acked-map "$E" '            self._check_pinned_map(run)  # the acked configuration still maps channels as pinned' '            pass  # MUTANT: no check after the acked start  # the acked' "$T"

T="$TE::test_stop_honours_a_takeover_seen_only_at_write_time"
run stop-write-time-streamer "" "" "" "$T"
run stop-write-time-streamer "hue_bridge_ui/writer/v2.py" '            if (body or {}).get("action") == "stop" and' '            if False and (body or {}).get("action") == "stop" and' "$T" "$S" '        if cfg is not None and cfg.get("status") == "active" and _streamer(cfg) != app_id:' '        if False:'

T="$TE::test_resumed_stop_after_a_foreign_takeover_restores_nothing"
run resumed-stop-verdict "" "" "" "$T"
run resumed-stop-verdict "$E" '            act = decide(run.state, obs)' '            act = decide(run.state, obs) if run.state != "stopping" else Action.restore  # MUTANT' "$T"

T="$TE::test_stop_after_a_partly_journaled_preemption_publishes_no_backward_transition"
run no-backward-transition "" "" "" "$T"
run no-backward-transition "$E" '        if state in ("running", "reconnecting"):
            self._state(op, "preempted")' '        if True:  # MUTANT: preempted from any state
            self._state(op, "preempted")' "$T"

T="tests/stream/test_service.py::test_stop_all_fails_and_names_a_light_whose_restore_failed"
run stop-all-names-failed-restore "" "" "" "$T"
run stop-all-names-failed-restore "hue_bridge_ui/stream/service.py" '            + [f"restore failed: op {op} light {lid}" for op, lid in durable_restore_failures(eng)]' '            + []  # MUTANT: failed restores excluded' "$T"

T="$TP::test_palette_brightness_must_match_the_colour_phase"
run palette-bri-phase "" "" "" "$T"
run palette-bri-phase "hue_bridge_ui/stream/render.py" '               and any(abs(bri_at((k + j / FRAME_F_STEPS) / m) - bri) <= FRAME_BRI_TOL for k in slots)' '               and True  # MUTANT: any brightness in the band' "$T"


# ---- lifecycle table: one arm per required mutant
T="$TE::test_live_stop_obeys_the_table_for_every_observation[foreign_on_our_lights]"
run drop-intersect "" "" "" "$T"
run drop-intersect "hue_bridge_ui/stream/lifecycle.py" '        if any(r not in by_rid for r in rids) or mine & {by_rid[r] for r in rids}:' '        if any(r not in by_rid for r in rids):  # MUTANT: no intersect check' "$T"

T="$TE::test_resumed_stop_restores_when_only_an_unrelated_configuration_streams"
run unrelated-is-preemption "" "" "" "$T"
run unrelated-is-preemption "hue_bridge_ui/stream/lifecycle.py" '    return Obs.foreign_elsewhere if seen_elsewhere else Obs.ours_inactive' '    return Obs.foreign_ours if seen_elsewhere else Obs.ours_inactive  # MUTANT' "$T"

T="$TE::test_stop_honours_a_takeover_seen_only_at_write_time"
run restore-after-refusal-finish "" "" "" "$T"
run restore-after-refusal-finish "$E" '                    if self._refused(e) and decide(run.state, obs, refused=True) is Action.preempt:
                        return self._preempted(run)
                    log.warning("effect %s stop PUT failed: %s", run.op_id, type(e).__name__)
                    if decide(run.state, self._confirm_stopped(run.op_id, run.config_id, run.lights)) is Action.preempt:
                        return self._preempted(run)' '                    pass  # MUTANT: restore after a refusal (refusal and failed-stop confirm both ignored)' "$T" \
  "$E" '                    if pending:  # the holder is re-read AFTER the attempt records, right before the PUTs' '                    if False:  # mutant (redundant layer)'

T="$TE::test_reconcile_treats_a_write_time_refusal_as_preemption"
run restore-after-refusal-reconcile "" "" "" "$T"
run restore-after-refusal-reconcile "$E" '                            if self._refused(e) and decide("reconciling", obs, refused=True) is Action.preempt:' '                            if False:  # MUTANT: restore after a refusal' "$T"

T="$TE::test_preemption_of_a_running_op_is_persisted_before_its_close"
run skip-preempted-record "" "" "" "$T"
run skip-preempted-record "$E" '        if state in ("running", "reconnecting"):
            self._state(op, "preempted")' '        if False:  # MUTANT: no preempted record
            self._state(op, "preempted")' "$T"

T="$TE::test_stop_all_verdict_names_a_durable_failed_restore_of_an_unfinished_op"
run drop-durable-failures "" "" "" "$T"
run drop-durable-failures "hue_bridge_ui/stream/service.py" '    return [k for k, (v, seq) in last.items()' '    return [] and [k for k, (v, seq) in last.items()  # MUTANT: durable failures dropped' "$T"

# ---- unreadable bridge, operator ack, and two more findings
T="$TE::test_live_stop_obeys_the_table_for_every_observation[unreadable]"
run unreadable-stop-restores "" "" "" "$T"
run unreadable-stop-restores "hue_bridge_ui/stream/lifecycle.py" '_S, _R, _P, _T, _C = Action.stop_restore, Action.restore, Action.preempt, Action.retry, Action.close' '_S, _R, _P, _T, _C = Action.stop_restore, Action.restore, Action.preempt, Action.stop_restore, Action.close  # MUTANT' "$T"

T="tests/stream/test_service.py::test_ack_failed_clears_one_light_durably_and_writes_nothing"
run ack-skips-journal "" "" "" "$T"
run ack-skips-journal "hue_bridge_ui/stream/service.py" '        j.append(HostKind.operator_ack, {' '        (lambda *a: None)(HostKind.operator_ack, {  # MUTANT: ack not journaled' "$T"

T="$TE::test_stop_judges_a_foreign_streamer_on_ours_even_when_the_light_map_read_fails"
run light-map-failure-is-unreadable "" "" "" "$T"
run light-map-failure-is-unreadable "$E" '            log.warning("light map read before stop failed: %s", type(e).__name__)
            ent = None' '            return Obs.unreadable  # MUTANT: a failed light map hides what the config read proves' "$T"

T="$TE::test_supervisor_preemption_is_decided_on_the_read_that_saw_it"
run supervisor-obs-dropped "" "" "" "$T"
run supervisor-obs-dropped "$E" '                         obs=run.seen_obs if why == "preempted" else None, detail=detail)' '                     obs=None, detail=detail)  # MUTANT: re-read instead of the supervisor read' "$T"

# ---- bounded cleanup retry/staleness and acknowledgement persistence
T="$TE::test_first_cleanup_fault_is_queued_and_resumed_without_overwriting_manual_state[stop]"
run first-fault-enqueue "" "" "" "$T"
run first-fault-enqueue "$E" '            self.retrying.setdefault(op_id, [])' '            pass  # MUTANT: first cleanup fault not queued' "$T"
run resumed-staleness "" "" "" "$T"
run resumed-staleness "$E" '            delayed = disconnected or run.state in ("stopping", "reconciling") or run.op_id in self.retrying' '            delayed = False  # MUTANT: resumed restore is unconditional' "$T"
T="$TE::test_deferred_restore_serializes_state_check_and_write_with_direct_control"
run restore-shared-lock "" "" "" "$T"
run restore-shared-lock "$E" '            with self.w.lock:
                for lid in todo:' '            with __import__("contextlib").nullcontext():
                for lid in todo:' "$T" \
  "$E" 'with run.lock, self._cleanup_attempt(run.op_id, (reason, principal)), self.w.lock:' 'with run.lock, self._cleanup_attempt(run.op_id, (reason, principal)):'
T="tests/stream/test_service.py::test_ack_failed_rejects_the_existing_journal_credential_denylist"
run ack-forbid "" "" "" "$T"
run ack-forbid "hue_bridge_ui/stream/service.py" '    j = HostJournal(_acks_path(eng), forbid=eng.v2.journal._forbid)
    try:
        j.append' '    j = HostJournal(_acks_path(eng))
    try:
        j.append' "$T"

T="$TE::test_cleanup_retry_replays_committed_projection_before_writing"
run duplicate-state-retry "" "" "" "$T"
run duplicate-state-retry "$E" '            if run.op_id in self.retrying:
                # Append/fsync' '            if False:
                # Append/fsync' "$T"
T="$TE::test_skipped_stale_retry_does_not_clear_failed_restore"
run skipped-stale-clears-failure "" "" "" "$T"
run skipped-stale-clears-failure "hue_bridge_ui/stream/journal.py" '    return "failed" if previous == "failed" and observed != "ok" and not cancelled_unsent else observed' '    return observed' "$T"
T="tests/stream/test_service.py::test_a_later_ok_restore_clears_a_durable_failure"
run verdict-stale-clears-failure "" "" "" "$T"
run verdict-stale-clears-failure "hue_bridge_ui/stream/service.py" '            result = restore_result(previous, observed, cancelled_unsent=q.get("cancelled_unsent") is True)' '            result = observed' "$T"
T="tests/stream/test_service.py::test_main_runs_schedules_and_effects_and_closes_both"
run drop-schedule-start "" "" "" "$T"
run drop-schedule-start "hue_bridge_ui/runtime.py" '                rt.start_schedule_checks()' '                pass' "$T"
run drop-effects-start "" "" "" "$T"
run drop-effects-start "hue_bridge_ui/runtime.py" '                    fx[1].start_retry_supervisor()' '                    pass' "$T"
run drop-schedule-close "" "" "" "$T"
run drop-schedule-close "hue_bridge_ui/runtime.py" '        self._sched_stop.set()' '        pass' "$T"
run drop-effects-close "" "" "" "$T"
run drop-effects-close "hue_bridge_ui/runtime.py" '        self.stop_effects("system:sigterm")' '        pass' "$T"

# start stage timings and non-member attribution
T="$TE::test_start_records_stage_timings_in_order_without_journaling_them"
run stage-dropped "" "" "" "$T"
run stage-dropped "$E" '            self._mark(run, "handshake")' '            pass' "$T"
T="tests/e2e/test_probes_offline.py -k a2_"
run unfired-rule-explains "" "" "" "$T"
run unfired-rule-explains "tests/e2e/test_effects_stream.py" 'if n > before.get(r, n) and (lid' 'if (lid' "$T"

# start timing limit and reconnect: the seven findings
T="$TE::test_reconnecting_write_failure_queues_the_op_and_never_kills_the_worker"
run supervisor-fault "" "" "" "$T"
run supervisor-fault "$E" '                    except Exception as e:  # noqa: BLE001  never a dead worker' '                    except ZeroDivisionError as e:  # mutant' "$T"
T="$TE::test_failed_stop_put_confirms_the_stream_ended_before_restoring[False]"
run stop-confirm "" "" "" "$T"
run stop-confirm "$E" '                    if decide(run.state, self._confirm_stopped(run.op_id, run.config_id, run.lights)) is Action.preempt:' '                    if False:' "$T" \
  "$E" '                    if pending:  # the holder is re-read AFTER the attempt records, right before the PUTs' '                    if False:  # mutant (redundant layer)'
T="$TE::test_reconcile_failed_stop_put_confirms_the_stream_ended_before_restoring"
run reconcile-stop-confirm "" "" "" "$T"
run reconcile-stop-confirm "$E" '                            if decide("reconciling", self._confirm_stopped(op_id, cid, lights)) is Action.preempt:' '                            if False:' "$T" \
  "$E" '                    if pending:  # the holder is re-read AFTER the attempt records, right before the PUTs' '                    if False:  # mutant (redundant layer)'
T="$TE::test_channel_map_refuses_an_unresolved_member"
run unresolved-member "" "" "" "$T"
run unresolved-member "$E" '            if unresolved:  # a member we cannot name is never dropped (no pre-image, no restore)' '            if False:  # mutant' "$T" \
  "$E" '            lights = {by_rid[r] for r in rids}' '            lights = {by_rid[r] for r in rids if r in by_rid}'
T="$TE::test_restore_rechecks_a_takeover_right_before_writing"
run restore-takeover "" "" "" "$T"
run restore-takeover "$E" '                    if pending:  # the holder is re-read AFTER the attempt records, right before the PUTs' '                    if False:  # mutant' "$T"
T="$TE::test_restore_retry_rechecks_a_takeover_before_writing_again"
run restore-takeover-retry "" "" "" "$T"
run restore-takeover-retry "$E" '                    if pending:  # the holder is re-read AFTER the attempt records, right before the PUTs' '                    if pending and attempt == 0:  # mutant' "$T"
T="$TE::test_reconcile_of_a_never_activated_intent_never_persists_an_activated_state[1]"
run intent-reconciling "" "" "" "$T"
run intent-reconciling "$E" '                    if act is Action.close:  # never activated: no write at all, readback only (the' '                    if act is Action.close and was != "reconciling":
                        self._state(op_id, "reconciling")
                    if act is Action.close:  # never activated: no write at all, readback only (the' "$T"
T="tests/stream/test_service.py::test_an_unusable_clientkey_still_recovers_and_refuses_starts"
run clientkey-before-journal "" "" "" "$T"
run clientkey-before-journal "hue_bridge_ui/stream/service.py" '            except (OSError, ValueError) as e:  # missing' '            except ZeroDivisionError as e:  # missing' "$T"

T="$TE::test_never_activated_recovery_keeps_each_light_readback_in_its_close"
run intent-readbacks "" "" "" "$T"
run intent-readbacks "$E" '                                                            "readbacks": readbacks})' '                                                            })  # mutant' "$T"
T="tests/e2e/test_probes_offline.py -k a1_cold"
run cold-limit "" "" "" "$T"
run cold-limit "tests/e2e/test_effects_stream.py" '    cold = timings.get("config_created") is True' '    cold = True' "$T"
T="$TE::test_stop_serializes_manual_write_until_restore_finishes"
run stop-atomic "" "" "" "$T"
run stop-atomic "$E" 'with run.lock, self._cleanup_attempt(run.op_id, (reason, principal)), self.w.lock:' 'with run.lock, self._cleanup_attempt(run.op_id, (reason, principal)):' "$T"
T="$TE::test_restore_revocation_is_checked_after_waiting_for_writer_lock"
run revoke "" "" "" "$T"
run revoke hue_bridge_ui/writer/restore.py '        with self._lock if self._lock is not None else _nolock():
            self._write(light, body)' '        self._write(light, body)' "$T" \
  hue_bridge_ui/writer/restore.py '        with self._lock if self._lock is not None else _nolock():
            return self._write_many(bodies)' '        return self._write_many(bodies)'
T="$TE::test_failed_sends_do_not_refresh_crash_staleness"
run freshness "" "" "" "$T"
run freshness "$E" 'effect=effect, config_id=cid, fail_closed=op_id in disconnected or (' 'effect=effect, config_id=cid, fail_closed=False and (' "$T"
T="$TE::test_deferred_restore_rechecks_staleness_before_retry_batch"
run retry-stale "" "" "" "$T"
run retry-stale "$E" '                    if attempt and deferred is not None:' '                    if False:' "$T" "$E" '                        if deferred is not None:' '                        if False:  # redundant validation disabled'
T="$TE::test_invalid_stop_reason_never_appends"
run reason "" "" "" "$T"
run reason "$E" '        if reason not in CLOSE_REASONS:' '        if False:' "$T"
T="$TE::test_partial_restore_put_stays_failed_not_skipped_stale"
run partial-restore "" "" "" "$T"
run partial-restore "$E" '                                recs[lid]["result"] = "failed"' '                                recs[lid]["result"] = "skipped_stale"' "$T"
T="$TE::test_cleanup_retry_never_rewrites_a_durably_restored_light"
run completed-restore "" "" "" "$T"
run completed-restore "$E" ' if x not in completed]' ']' "$T"
T="$TE::test_renewed_send_is_durable_before_the_next_checkpoint"
run renewed-send "" "" "" "$T"
run renewed-send "$E" 'if previous_send_at is None or run.last_successful_send_at - previous_send_at >= CHECKPOINT_S:' 'if False:' "$T"
T="$TE::test_reconnect_projection_failure_is_not_a_transport_retry"
run reconnect-projection "" "" "" "$T"
run reconnect-projection "$E" '                if committing_running:' '                if False:' "$T"
T="$TE::test_restore_failure_is_durable_before_retry_guard_read"
run durable-attempt "" "" "" "$T"
run durable-attempt "$E" '                if lid in attempted and lid not in verified:' '                if False:' "$T" \
  "$E" '                    for lid in pending:  # the attempt is durable BEFORE the batch is sent; a kill' '                    for lid in []:'
T="$TE::test_skipped_stale_is_terminal_across_live_cleanup_retries"
run stale-terminal "" "" "" "$T"
run stale-terminal hue_bridge_ui/stream/journal.py '    return result in ("ok", "skipped_stale") or' '    return result in ("ok",) or' "$T"
T="$TE::test_unverified_failed_attempt_stays_in_the_reconcile_worklist"
run failed-worklist "" "" "" "$T"
run failed-worklist hue_bridge_ui/stream/journal.py '(result == "failed" and acked)' 'result == "failed"' "$T"
run unverified-flag "$E" '{**recs[lid], "result": "failed", "verified": False}' '{**recs[lid], "result": "failed", "verified": True}' "$T"
T="$TE::test_legacy_checkpoint_at_is_read_as_last_successful_send"
run legacy-checkpoint "" "" "" "$T"
run legacy-checkpoint "$E" '                return str(d["op_id"]), float(d["at"])' '                return None' "$T"
T="$TE::test_failed_restore_closes_the_op_and_blocks_only_its_light"
run obligation "" "" "" "$T"
# open-failure / stop-open-failure re-anchored: the failure is carried by the obligation
# record and the restore_pending refusal, no longer by an open op
run open-failure "$E" '            for lid in failed:' '            for lid in []:' "$T"
run stop-open-failure "$E" '            if pending:  # a closed op' '            if False:  # a closed op' "$T"
run close-reason "$E" '"close_reason": "failed" if failed else reason' '"close_reason": reason' "$T"
T="$TE::test_obligation_restore_refuses_while_another_app_streams_the_light"
run obligation-takeover "" "" "" "$T"
run obligation-takeover "$E" '                    not_taken()' '                    pass' "$T"
T="$TE::test_stop_of_a_reconnecting_op_keeps_a_manual_change_made_while_disconnected"
run reconnecting-deferred "" "" "" "$T"
run reconnecting-deferred "$E" '            disconnected = run.cleanup_disconnected or run.state == "reconnecting" or run.reconnects > 0' '            disconnected = False' "$T"
T="$TE::test_a_raising_alert_on_start_failure_still_closes_and_restores"
run alert-sink "" "" "" "$T"
run alert-sink "$E" '        except Exception as e:  # noqa: BLE001  delivery failure is logged, never propagated
            log.warning("notify_failed' '        except ZeroDivisionError as e:  # MUTANT
            log.warning("notify_failed' "$T"
T="$TE::test_a_raising_watchdog_alert_never_kills_the_worker"
run alert-sink-loop "" "" "" "$T"
run alert-sink-loop "$E" '        except Exception as e:  # noqa: BLE001  delivery failure is logged, never propagated
            log.warning("notify_failed' '        except ZeroDivisionError as e:  # MUTANT
            log.warning("notify_failed' "$T"
T="$TE::test_kill_between_restore_send_and_result_leaves_an_obligation"
run attempt-durable "" "" "" "$T"
run attempt-durable "$E" '                    for lid in pending:  # the attempt is durable BEFORE the batch is sent; a kill' '                    for lid in []:' "$T"
T="$TE::test_interlock_holds_until_the_stream_is_confirmed_stopped"
run interlock-held "" "" "" "$T"
run interlock-held "$E" '        return self.v2.store.live_lights(self.bridge_id) | frozenset(held)' '        return self.v2.store.live_lights(self.bridge_id)' "$T"
T="$TE::test_group_action_refused_when_a_driven_light_joins_the_group_mid_plan"
run group-recheck "" "" "" "$T"
run group-recheck "$WR" '                    raise WriteRefused(Code.HOST_OP_ACTIVE, "group_membership_changed", ",".join(sorted(hit)))' '                    pass' "$T" \
  "$WR" '            live = self._read(addr.resource)
            hit = {str(x) for x in (live or {}).get("lights") or []} & self.driven_lights()' '            live = {}
            hit = set()'
T="$TE::test_restore_rechecks_ownership_after_persisting_attempts"
run check-after-attempts "" "" "" "$T"
run check-after-attempts "$E" '                    if pending:  # the holder is re-read AFTER the attempt records, right before the PUTs' '                    if False:' "$T"
T="$TE::test_interlock_exemption_is_revoked_when_ours_is_active_again"
run exemption-revoked "" "" "" "$T"
run exemption-revoked "$E" '            self._stream_ended.discard(op_id)  # ours active again (or unknown): the interlock returns' '            pass  # MUTANT: ours active again' "$T" "$E" '            self._stream_ended.discard(run.op_id)  # confirmed again by THIS attempt or not at all' '            pass'
T="$TE::test_deferred_restore_keeps_a_manual_change_during_attempt_fsync"
run state-after-attempts "" "" "" "$T"
run state-after-attempts "$E" '                        if deferred is not None:' '                        if False:' "$T"
T="$TE::test_restore_rechecks_ownership_after_persisting_attempts"
run cancel-unsent "" "" "" "$T"
run cancel-unsent "$E" '                                if lid not in attempted and lid not in unacked:' '                                if False:' "$T"
T="$TE::test_disconnected_cleanup_never_writes_an_unmatched_light_and_offers_it_for_restore"
run fail-closed "" "" "" "$T"
# drop the frame-match (always restore): both deferred judgement layers, the first read and the post-attempt re-read
run always-restore "$E" '                        if not ours and not any(restore_is_safe(rb, c, closed_at, self._now(), gamuts[lid])' '                        if False and not any(restore_is_safe(rb, c, closed_at, self._now(), gamuts[lid])' "$T" "$E" '                            if not (ours or any(restore_is_safe(rb, c, closed_at, self._now(), gamuts[lid])' '                            if False and not (ours or any(restore_is_safe(rb, c, closed_at, self._now(), gamuts[lid])'
# drop the obligation (silent skip): an unmatched disconnected light goes back to skipped_stale
run silent-skip "$E" '            if fail_closed:' '            if False:' "$T"
T="$TE::test_restore_ownership_check_follows_the_deferred_validation_reads"
run check-after-validation "" "" "" "$T"
# the takeover check moved back above the validation loop
run check-after-validation "$E" '                    for lid in list(pending):
                        rb = self._light(lid).get("state") or {}' '                    if pending:
                        self._check_not_taken(op_id, config_id, lights, marks)
                    for lid in list(pending):
                        rb = self._light(lid).get("state") or {}' "$T" "$E" '                    if pending:  # the holder is re-read AFTER the attempt records, right before the PUTs' '                    if False:'
T="$TE::test_restart_after_disconnect_preserves_unknown_owner_obligation"
run restart-disconnected "" "" "" "$T"
run restart-disconnected "$E" 'fail_closed=op_id in disconnected or (' 'fail_closed=False and (' "$T"
T="$TE::test_stop_rechecks_holder_after_intent_fsync"
run holder "" "" "" "$T"
run holder hue_bridge_ui/writer/v2.py '            if why is not None:
                raise WriteRefused(Code.SLOT_BUSY, why, f"{cid} at send time")' '            if False:
                raise WriteRefused(Code.SLOT_BUSY, why, f"{cid} at send time")' "$T"
T="$TE::test_gc_rechecks_victim_after_intent_fsync"
run gc "" "" "" "$T"
run gc "$S" '        if cfg is not None and (cfg.get("status") == "active" or _streamer(cfg) is not None):' '        if False:' "$T"
T="$TE::test_unreachable_cached_preimage_never_verifies_restore"
run reachable "" "" "" "$T"
run reachable "$S" 'return None if light_state is not None and light_state.get("reachable") is True else "light_unreachable"' 'return None' "$T"
T="$TE::test_failed_sends_before_first_reconnect_preserve_manual_state"
run failed-sends "" "" "" "$T"
run failed-sends "$E" '            if run.state == "running" and inactive_at is not None and (' '            if False and (' "$T"
T="tests/stream/test_service.py::test_ack_teardown_leaves_an_unrelated_crashed_op_untouched"
run ack-teardown "" "" "" "$T"
run ack-teardown hue_bridge_ui/runtime.py '        if stop_effects:
            self.stop_effects("system:sigterm")' '        if True:
            self.stop_effects("system:sigterm")' "$T"
T="tests/stream/test_service.py::test_stop_all_names_disabled_bridges_debt_without_writing"
run disabled-journals "" "" "" "$T"
run disabled-journals hue_bridge_ui/stream/service.py '        bad += disabled_bridge_debt(settings, set(rt.effects))' '        bad += []' "$T"
T="$TE::test_ack_rejects_an_inflight_restore_attempt"
run ack-inflight "" "" "" "$T"
run ack-inflight hue_bridge_ui/stream/service.py '        if op is None or op.get("state") != "closed" or op_id in eng._runs:' '        if False:' "$T"
T="$TP::test_palette_brightness_must_match_the_colour_phase"
run palette-self-pair "" "" "" "$T"
run palette-self-pair hue_bridge_ui/stream/render.py 'tuple(range(m)) if i != j else (m - 1,)' 'tuple(range(m))' "$T"
T="$TE::test_verification_record_rechecks_a_light_after_other_records_fsync"
run verification-record "" "" "" "$T"
run verification-record "$E" '        if out.get("result") == "ok":' '        if False:' "$T"
T="$TE::test_obligation_holder_recheck_follows_its_fresh_light_read"
run obligation-holder-before-put "" "" "" "$T"
run obligation-holder-before-put "$E" '                    not_taken()  # last read before the PUT, after reachable validation' '                    pass' "$T"
T="$TE::test_final_verification_timeout_never_promotes_a_cached_match"
run final-get "" "" "" "$T"
run final-get "$E" '        if out.get("result") == "ok":' '        if False:' "$T"
T="$TE::test_inactive_without_reconnect_stays_fail_closed_after_cleanup_interruption"
run durable-disconnect "" "" "" "$T"
run durable-disconnect "$E" 'cleanup_disconnected=disconnected)' 'cleanup_disconnected=False)' "$T" "$E" 'disconnected = run.cleanup_disconnected or run.state' 'disconnected = False or run.state'
T="$TE::test_group_membership_rechecked_after_intent_fsync"
run group-intent "" "" "" "$T"
run group-intent "$WR" '            live = self._read(addr.resource)
            hit = {str(x) for x in (live or {}).get("lights") or []} & self.driven_lights()' '            live = pre
            hit = {str(x) for x in (live or {}).get("lights") or []} & self.driven_lights()' "$T"
T="$TP::test_random_palette_duplicate_entries_recognised_in_every_slot"
run palette-identity "" "" "" "$T"
run palette-identity hue_bridge_ui/stream/render.py 'if i != j else (m - 1,)' 'if a != b else (m - 1,)' "$T"
T="tests/e2e/test_probes_offline.py::test_stream_module_resolves_inherited_debt_before_first_rep"
run pre-run-debt "" "" "" "$T"
run pre-run-debt tests/e2e/test_effects_stream.py 'RUN["pre_run_cleanup"] = resolve_leftovers(probe, state)' 'RUN["pre_run_cleanup"] = {"ok": True}' "$T"
T="$TE::test_write_many_rechecks_permission_per_light_before_each_send"
run batch-recheck "" "" "" "$T"
run batch-recheck hue_bridge_ui/writer/restore.py '                self._recheck(item[0])  # per light' '                pass  # per light' "$T"
T="$TE::test_restore_never_records_ok_when_another_app_takes_a_light_during_settle"
run verified-holder "" "" "" "$T"
run verified-holder "$E" '        return self._observe(cid, (light,)) in (Obs.ours_inactive, Obs.foreign_elsewhere), rb' '        return True, rb' "$T"
T="$TE::test_obligation_restore_never_records_restored_when_taken_during_settle"
run obligation-holder-verified-read "" "" "" "$T"
run obligation-holder-verified-read "$E" '                    ok, rb = self._verified_now(cid, light, pre)' '                    rb = self._light(light).get("state") or {}; ok = signature_matches(pre, rb)' "$T"
T="$TE::test_a_raising_writer_alert_never_replaces_the_write_failure"
run writer-notify "" "" "" "$T"
run writer-notify "$WR" '        except Exception as e:  # noqa: BLE001  delivery failure is logged, never propagated
            log.warning("alert %s delivery failed' '        except ZeroDivisionError as e:  # MUTANT
            log.warning("alert %s delivery failed' "$T"
T="$TE::test_a_later_verification_failure_never_reopens_a_durably_restored_light"
run settled-restore "" "" "" "$T"
run settled-restore "$E" '                if lid in attempted and lid not in verified:' '                if lid in attempted:' "$T"
T="tests/contracts/test_write_sites_recheck.py::test_every_write_and_verification_site_goes_through_the_recheck"
run ast-contract "" "" "" "$T"
run ast-contract "$E" '                    self._notify("effect_degraded", ' '                    self._on_alert("effect_degraded", self.bridge_id, ' "$T"
echo "mutants: planned $total, applied $applied, killed $killed, survived $survived"
[ "$CHECK_ONLY" = 1 ] || echo "$killed/$total mutants killed"
exit $rc
