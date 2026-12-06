#!/usr/bin/env bash
# Compiler mutation gates. Each mutant edits ONE production line in a scratch
# copy, runs the test that must catch it, and requires RED; the unmutated copy must be GREEN.
#   tests/compiler/mutants.sh <python>
# Exit 0 only when every BASELINE is GREEN and every MUTANT is RED. A baseline that is not green
# stops the script at once (rc 3) with the command, the interpreter and the output tail: a mutant
# "RED" over a broken baseline proves nothing.
set -u
PY_ARG=${1:-python3}
ROOT=$(cd "$(dirname "$0")/../.." && pwd)
# resolve the interpreter to an ABSOLUTE path before leaving $ROOT: the scratch copy has no .venv,
# so a relative `.venv/bin/python` would not exist there (every baseline then "fails" with no output)
case "$PY_ARG" in
  /*) PY=$PY_ARG ;;
  */*) PY="$(cd "$(dirname "$PY_ARG")" && pwd)/$(basename "$PY_ARG")" ;;
  *) PY=$(command -v "$PY_ARG") || { echo "mutants.sh: interpreter '$PY_ARG' not found" >&2; exit 3; } ;;
esac
[ -x "$PY" ] || { echo "mutants.sh: interpreter '$PY' is not executable" >&2; exit 3; }
"$PY" -c "import pytest" 2>/dev/null || {
  echo "mutants.sh: $PY cannot import pytest" >&2; exit 3; }
echo "python: $PY ($("$PY" -c 'import sys; print(sys.version.split()[0])'))"
# HUE_MUTANTS_COMPILE_ONLY=1: apply every mutant to the source in memory and require that it compiles; no copy, no
# pytest (tests/lint/test_mutants_compile.py runs this in CI).
CHECK_ONLY=${HUE_MUTANTS_COMPILE_ONLY:-}
if [ "$CHECK_ONLY" != 1 ] && [ "${2:-}" != --supervised ]; then
  exec "$PY" "$ROOT/tests/compiler/mutation_gate.py" "$PY"
fi
if [ "$CHECK_ONLY" != 1 ]; then
W=$3
"$PY" - "$ROOT" "$W" <<'EOF' || exit 3
from pathlib import Path
import sys
root, work = map(lambda p: Path(p).resolve(), sys.argv[1:])
if work == root or root in work.parents:
    sys.exit("mutants.sh: scratch directory must be outside the source tree")
EOF
fi
rc=0; planned=0; applied=0; killed=0; survived=0

run() {  # name file old new test
  local name=$1 file=$2 old=$3 new=$4 test=$5
  if [ "${HUE_MUTANTS_LIST:-}" = 1 ]; then
    if [ -z "$old" ]; then echo "BASELINE $name"; else echo "MUTANT $name"; fi
    return
  fi
  if [ -n "${HUE_MUTANTS_SELECT:-}" ]; then
    case ",$HUE_MUTANTS_SELECT," in
      *",$name,"*) ;;
      *) return ;;
    esac
  fi
  [ -n "$old" ] && planned=$((planned + 1))
  if [ "$CHECK_ONLY" = 1 ]; then
    [ -z "$old" ] && return
    if "$PY" "$ROOT/tests/lint/mutant_edit.py" "$ROOT" - "$file" "$old" "$new" 1; then
      applied=$((applied + 1)); echo "MUTANT $name: COMPILES"
    else
      case $? in 5) echo "MUTANT $name: SKIPPED (not shipped)" ;; *) echo "MUTANT $name: REFUSED"; rc=1 ;; esac
    fi
    return
  fi
  rm -rf "$W/t"; mkdir -p "$W/t"
  (set -o pipefail; (cd "$ROOT" && tar --exclude .tmp --exclude .venv --exclude .git --exclude __pycache__ -cf - .) | (cd "$W/t" && tar -xf -)) || {
    echo "mutants.sh: scratch copy failed" >&2; exit 3;
  }
  if [ -n "$old" ]; then
    # exit 2 = anchor miss, 4 = the mutated file does not compile: neither is a mutant, both fail the gate
    "$PY" "$ROOT/tests/lint/mutant_edit.py" "$ROOT" "$W/t" "$file" "$old" "$new" 1 || {
      echo "MUTANT $name: REFUSED (rc $?)"; rc=1; return 2; }
    applied=$((applied + 1))
  fi
  local cmd="$PY -m pytest -q -p no:cacheprovider -p no:randomly $test"
  (cd "$W/t" && $cmd >"$W/out" 2>&1)
  local st=$?
  local tail; tail=$(grep -E "passed|failed|error" "$W/out" | tail -1)
  if [ -z "$old" ]; then
    if [ $st -eq 0 ]; then
      echo "BASELINE $name: GREEN ($tail)"
    else
      echo "BASELINE $name: NOT GREEN (rc $st) -- command: (cd <scratch copy> && $cmd)"
      echo "---- output tail ----"; tail -25 "$W/out"; echo "---------------------"
      echo "mutants.sh: aborting, a mutant over a non-green baseline proves nothing" >&2
      exit 3
    fi
  else
    # a kill is a test failure: pytest rc 1 with no collection error or SyntaxError (as tests/stream/mutants.sh)
    if [ $st -eq 1 ] && [ -n "$tail" ] && ! grep -qE 'ERROR collecting|SyntaxError|IndentationError' "$W/out"; then
      echo "MUTANT $name: RED as required ($tail)"; killed=$((killed + 1))
    else
      echo "MUTANT $name: SURVIVED rc $st ($tail)"; rc=1; survived=$((survived + 1))
    fi
  fi
}

C=hue_bridge_ui/backend/hue_v1_rules/compiler.py
T1="tests/compiler/test_refusals.py::test_cycle_through_a_foreign_rule"
T2="tests/compiler/test_refusals.py::test_foreign_action_address"
T3="tests/compiler/test_purity.py"

run cycle "" "" "" "$T1"
run cycle "$C" "    path, wild = _find_cycle(ours, view)" "    path, wild = None, set()  # MUTANT: cycle detection removed" "$T1"
run address "" "" "" "$T2"
run address "$C" "    for v in check_targets(res, ctx):" "    for v in []:  # MUTANT: address validation dropped" "$T2"
run purity "" "" "" "$T3"
run purity "$C" "def _compile_automation(source: Automation, view: BridgeView) -> CompiledPlan:
    c = _Ctx(source, view)" "def _compile_automation(source: Automation, view: BridgeView) -> CompiledPlan:
    import socket as _s; _s.create_connection(('192.0.2.201', 443), timeout=0.5).close()  # MUTANT: compile calls the bridge
    c = _Ctx(source, view)" "$T3"
T5="tests/compiler/test_model_detached_json.py::test_light_and_group_with_the_same_id_keep_their_edge"
run id-collision "" "" "" "$T5"
run id-collision "$C" "    holding = sorted(g for g in _groups(view) if not (a.cls is Class.groups and g == a.id)" "    holding = sorted(g for g in _groups(view) if not (g == a.id)  # MUTANT: light id excludes same-id group" "$T5"
# credentials, cycle graph, cleanup and harness arms
B=hue_bridge_ui/backend/hue_v1_rules/__init__.py
J=hue_bridge_ui/writer/journal.py
CJ=tests/compiler/test_credentials_and_journal.py
T6="$CJ::test_two_separately_compiled_plans_cannot_form_a_loop"
run install-cycle "" "" "" "$T6"
run install-cycle "$B" 'from hue_bridge_ui.backend.hue_v1_rules.compiler import check_cycles, compile_automation' 'from hue_bridge_ui.backend.hue_v1_rules.compiler import compile_automation
check_cycles = lambda *a: None  # MUTANT: no install-time cycle check (symbolic nor concrete)' "$T6"
T7="$CJ::test_pasted_authenticated_address_never_reaches_disk"
run model-api-strip "" "" "" "$T7"
run model-api-strip "hue_bridge_ui/model/automation.py" '        object.__setattr__(self, "address", _API_PREFIX.sub("/", self.address, count=1))' '        pass  # MUTANT: username kept in the source' "$T7"
T8="$CJ::test_journal_refuses_a_known_key_anywhere"
run persist-guard "" "" "" "$T8"
run persist-guard "$J" '    def _check(self, line: str) -> None:
        _guard(line, self._forbid)' '    def _check(self, line: str) -> None:
        pass  # MUTANT: journal guard removed (the writer resolves the core chain guard here)' "$T8"
T9="$CJ::test_landed_last_post_with_failed_rollback_is_reaped"
run cleanup-marker "" "" "" "$T9"
run cleanup-marker "hue_bridge_ui/writer/writer.py" '            snap["cleanup_pending"] = True' '            pass  # MUTANT: no cleanup_pending marker' "$T9"
T10="$CJ::test_all_unknown_install_is_resolved_and_reaped"
run reap-resolves-first "" "" "" "$T10"
run reap-resolves-first "$B" "            w.resolve_unknown()
            r = w.store.get(receipt_id) or r" "            pass  # MUTANT: unknown creates not resolved before eligibility" "$T10"
T11="$CJ::test_all_on_loop_through_a_foreign_rule_is_refused"
run all-on-effect "" "" "" "$T11"
run all-on-effect "$C" '               ("self", ("state",), "all_on", "v")) + _POWER_LIGHT,' '               ) + _POWER_LIGHT,  # MUTANT: group power does not change its all_on' "$T11"
T14="$CJ::test_all_on_through_a_group_holding_the_light"
run all-on-holding "" "" "" "$T14"
run all-on-holding "$C" '                                  ("groups", ("state",), "all_on", "all"))' '                                  )  # MUTANT: a light write does not reach other groups all_on' "$T14"
T12="$CJ::test_an_unknown_key_at_any_level_is_refused"
run unknown-keys "" "" "" "$T12"
run unknown-keys "hue_bridge_ui/model/automation.py" '    _only(str(p.get("kind")), p, allowed)' '    pass  # MUTANT: program keys not checked' "$T12"
T13="$CJ::test_dirty_teardown_fails_the_session"
run teardown-verdict "" "" "" "$T13"
run teardown-verdict "tests/compiler/conftest.py" '        if dirt or RESULTS.get("unexplained")' '        if RESULTS.get("unexplained")' "$T13"
V=hue_bridge_ui/core/volatility.py
T4="tests/compiler/test_goldens.py::test_golden[28_disable_our_sensor]"
run disabled-sensor-overlay "" "" "" "$T4"
run disabled-sensor-overlay "$V" '                        out |= {(tgt, "config.on"), (tgt, "state.status"), (tgt, "state.flag")}' '                        out |= {(tgt, "config.on")}  # MUTANT: state not in the overlay' "$T4"
# receipt-state arms
RST=tests/compiler/test_receipt_state_transitions.py
T15="$RST::test_delete_then_annotate_leaves_created_empty"
run annotate-no-projection "" "" "" "$T15"
run annotate-no-projection "hue_bridge_ui/writer/writer.py" '            self._log(RecordKind.annotation, {"receipt_id": receipt_id, "updates": dict(updates)})' '            self._log(RecordKind.write_log, {"receipt": receipt_to_json(Receipt(r.receipt_id, r.bridge_id, r.automation_id, r.created_at, r.principal, r.ops, {**r.source_snapshot, **updates}))})  # MUTANT: annotate re-journals the receipt' "$T15"
T16="$RST::test_kill_between_finish_and_handler_leaves_cleanup_pending"
run marker-in-close "" "" "" "$T16"
run marker-in-close "hue_bridge_ui/backend/hue_v1_rules/__init__.py" '"poisoned": poisoned}, cleanup_on_failure=True)' '"poisoned": poisoned}, cleanup_on_failure=False)' "$T16"
T17="$RST::test_unknown_rule_create_keeps_its_memory_sensors"
run sensor-dependency "" "" "" "$T17"
run sensor-dependency "hue_bridge_ui/backend/hue_v1_rules/__init__.py" 'if not (rule_pending and a.cls is Class.sensors)),' 'if not (False and a.cls is Class.sensors)),' "$T17"
T18="$RST::test_ct_write_reaches_a_rule_on_xy"
run colour-group "" "" "" "$T18"
run colour-group "hue_bridge_ui/backend/hue_v1_rules/compiler.py" '    fs = {f.split(".", 1)[1] for f in light_fields({k: 0})} | set(extra)' '    fs = {k.removesuffix("_inc"), *({"colormode"} if k in _COLOR else set())} | set(extra)  # MUTANT: named field only' "$T18"
T19="$RST::test_lost_race_disable_is_reported_disable_failed"
run drift-verdict "" "" "" "$T19"
run drift-verdict "hue_bridge_ui/backend/hue_v1_rules/__init__.py" '                    except WriteUnverified as e:
                        bad = getattr(e.receipt, "ops", ())' '                    except WriteUnverified as e:
                        disabled = True  # MUTANT: an unverified disable reported neutralised
                        bad = getattr(e.receipt, "ops", ())' "$T19"
T20="tests/test_exemptions.py::test_only_exempt_files_send_mutating_requests"
run exemption-scan "" "" "" "$T20"
run exemption-scan "tests/compiler/test_live_cycle.py" '        with st.planter.temporary("rules", body) as rid:
            yield str(rid)
        return' '        rid = str(st.planter.create("rules", body))
        try:
            yield rid
        finally:
            st.planter.delete("rules", rid)  # MUTANT: the drill sends its own request
        return' "$T20"
T21="$RST::test_rejournal_never_reprojects_a_deleted_create"
run rejournal-guard "" "" "" "$T21"
run rejournal-guard "hue_bridge_ui/writer/journal.py" '                if not _projected(op) or j in seen:' '                if not _projected(op):  # MUTANT: a re-journal re-projects every ok op' "$T21"
# identity-by-tag arms (one per class mechanism)
ICT=tests/compiler/test_identity_by_creation_tag.py
WR=hue_bridge_ui/writer/writer.py
T22="$ICT::test_every_create_records_its_own_tag"
run per-create-tag "" "" "" "$T22"
run per-create-tag "$WR" '            tag = tag_for(rid, i)' '            tag = tag_for(rid, 0)  # MUTANT: one tag per plan' "$T22"
T23="$ICT::test_drift_catches_an_own_sensor_reused_by_another_install"
run tag-identity "" "" "" "$T23"
run tag-identity "hue_bridge_ui/core/tag.py" '            and op.addr.cls is resource.cls and op.addr.id == resource.id and recorded_tag(op) == live]' '            and op.addr.cls is resource.cls and op.addr.id == resource.id]  # MUTANT: identity by id' "$T23"
T24="$ICT::test_rejournal_never_replays_a_delete"
run rejournal-delete "" "" "" "$T24"
run rejournal-delete "hue_bridge_ui/writer/journal.py" '            seen = {j for j, o in enumerate(prev_ops) if _projected(o)}' '            seen = {j for j, o in enumerate(prev_ops) if landed_create(o)}  # MUTANT: deletes replayed' "$T24"
T25="$ICT::test_writer_refuses_a_write_whose_expected_tag_is_gone"
run expect-tag-at-write "" "" "" "$T25"
run expect-tag-at-write "$WR" '            if tag_of(Resource(addr.cls, addr.id, pre or {})) != want:' '            if False:  # MUTANT: no re-check after the gate' "$T25"
run expect-tag-validate "" "" "" "$T25"
run expect-tag-validate "$WR" '                if tag_of(target) != op.expect_tag:' '                if False:  # MUTANT: validate ignores expect_tag' "$T25"
T26="$ICT::test_unverified_reap_delete_stops_the_cleanup"
run strict-default "" "" "" "$T26"
run strict-default "$WR" 'STRICT: frozenset[OpOutcome] = frozenset()' 'STRICT: frozenset[OpOutcome] = frozenset(OpOutcome)  # MUTANT: lenient default' "$T26"
T27="$ICT::test_trigger_field_must_match_the_sensor_type"
run field-typing "" "" "" "$T27"
run field-typing "$C" '    _check_fields(c, list(ours.values()))' '    pass  # MUTANT: no field-vs-type check' "$T27"
T28="$ICT::test_cycle_through_a_schedule_hop_is_refused"
run schedule-hop "" "" "" "$T28"
run schedule-hop "$C" '        return _schedule_effects(a, body, view, _depth, cmds)' '        return []  # MUTANT: schedules change nothing' "$T28"
# the id-reuse repro now refuses ID_POISONED first; the concrete check is gated on a loop through our own
# earlier install, where poisoned_ids (foreign referrers only) is empty
PJ=tests/web/test_poisoned_referrer_journal.py
T29="$PJ::test_concrete_cycle_through_our_own_install_is_refused_before_the_first_rule"
run concrete-cycle "" "" "" "$T29"
run concrete-cycle "$B" '            if i != first_rule:' '            if True:  # MUTANT: no concrete-id check' "$T29"
T29b="$PJ::test_crash_after_a_poisoned_create_still_reaps_with_the_journaled_map"
run poison-journaled "" "" "" "$T29b"
run poison-journaled "$B" 'source_snapshot={**wp.source_snapshot, "poisoned": poisoned}' 'source_snapshot=dict(wp.source_snapshot)' "$T29b"
T29c="$PJ::test_a_referrer_replaced_under_the_same_id_is_not_waived"
run poison-identity "" "" "" "$T29c"
run poison-identity "$WR" '    return recorded.get(canonical(referrer.address)) == referrer_identity(referrer)' '    return canonical(referrer.address) in recorded  # MUTANT: waiver by address' "$T29c"
T30="$ICT::test_uninstall_names_a_foreign_referrer_as_dependency"
run dependency "" "" "" "$T30"
run dependency "$B" '            if hits:
                raise WriteRefused(Code.DEPENDENCY' '            if False:
                raise WriteRefused(Code.DEPENDENCY' "$T30"
T31="$ICT::test_stale_reap_never_deletes_a_replacement"
run reap-expect-tag "" "" "" "$T31"
run reap-expect-tag "$B" '                               (Op(OpKind.delete, addr, expect_tag=tags[addr]),), {"reaps": receipt_id}),' '                               (Op(OpKind.delete, addr),), {"reaps": receipt_id}),' "$T31"
run writer-expect-tag "" "" "" "$T31"
run writer-expect-tag "$WR" '            if tag_of(Resource(addr.cls, addr.id, pre or {})) != want:' '            if False:  # MUTANT: no write-time identity check' "$T31"
# enforcement arms (class A tag identity, class B verification)
TIE=tests/compiler/test_tag_identity_enforcement.py
T32="$TIE::test_every_op_site_in_hue_bridge_ui_passes_expect_tag"
run expect-tag-site "" "" "" "$T32"
run expect-tag-site "$WR" '                inv.append(Op(OpKind.modify, a, body, expect_tag=was,' '                inv.append(Op(OpKind.modify, a, body,  # MUTANT: expect_tag removed at one site' "$T32"
T33="$TIE::test_op_without_expect_tag_raises"
run expect-tag-required "" "" "" "$T33"
run expect-tag-required "$WR" '        if self.expect_tag is _REQUIRED:
            raise TypeError' '        if False:
            raise TypeError' "$T33"
T34="$TIE::test_inverse_modify_carries_the_tag_and_a_reused_scene_id_refuses_the_revert"
run inverse-tag "" "" "" "$T34"
run inverse-tag "$WR" '            was = tag_of(Resource(a.cls, a.id, op.pre_image or op.post_image or {}))' '            was = None  # MUTANT: inverse not bound to the tag' "$T34"
T35="$TIE::test_identity_is_rechecked_before_every_dependent_rule_post"
run every-rule-post "" "" "" "$T35"
run every-rule-post "$B" '            op = rule_ops.get(i)
            if op is None:' '            op = rule_ops.get(i)
            if op is None or i != first_rule:  # MUTANT: first rule only' "$T35"
T36="$TIE::test_ref_tags_come_from_the_compile_view_not_install"
run compile-ref-tags "" "" "" "$T36"
run compile-ref-tags "$B" '            _check_ref_tags(plan, v0)
' '            import hue_bridge_ui.backend.hue_v1_rules.compiler as _c; plan = replace(plan, source_snapshot={**plan.source_snapshot, "ref_tags": _c.concrete_ref_tags(rules.values(), v0)})  # MUTANT: re-captured at install
' "$T36"
T37="$TIE::test_rejournal_dedup_is_by_op_index_not_address"
run dedup-op-index "" "" "" "$T37"
run dedup-op-index "$J" '                if not _projected(op) or j in seen:' '                if not _projected(op) or (op.kind.value, op.addr.cls.value, op.addr.id) in {(o.kind.value, o.addr.cls.value, o.addr.id) for k, o in enumerate(r.ops) if k in seen}:  # MUTANT: by address' "$T37"
T38="$TIE::test_create_whose_readback_differs_is_lost_race"
run verify-create "" "" "" "$T38"
run verify-create "$WR" '            return _subset_mismatch(readback, body or {})' '            return []  # MUTANT: creates not verified' "$T38"
T39="$TIE::test_verify_has_a_branch_for_every_op_kind"
run verify-kinds "" "" "" "$T39"
run verify-kinds "$WR" '            return [] if readback is None else ["<resource>"]' '            return []  # MUTANT: delete branch verifies nothing' "$T39"
T40="$TIE::test_lost_race_rule_create_is_cleaned_up_not_hidden"
run landed-cleanup "" "" "" "$T40"
run landed-cleanup "hue_bridge_ui/core/receipts.py" 'LANDED_CREATE: frozenset[OpOutcome] = frozenset({OpOutcome.ok, OpOutcome.lost_race})' 'LANDED_CREATE: frozenset[OpOutcome] = frozenset({OpOutcome.ok})  # MUTANT: lost_race creates abandoned' "$T40"
T41="$TIE::test_revert_preflights_a_lost_race_create"
run landed-preflight "" "" "" "$T41"
run landed-preflight "$WR" '            if op.outcome is not OpOutcome.ok and not landed_create(op):
                continue
            res_addr = op.addr.resource' '            if op.outcome is not OpOutcome.ok:  # MUTANT: lost_race creates not pre-flighted
                continue
            res_addr = op.addr.resource' "$T41"
# ---- model validation and enforcement: one arm per mechanism
MVE=tests/compiler/test_model_validation_and_enforcement.py
M=hue_bridge_ui/model/automation.py
T42="$MVE::test_every_int_field_refuses_a_non_int"
run strict-ints "" "" "" "$T42"
run strict-ints "$M" '        for n in ireq:
            _int(' '        for n in ():  # MUTANT: required ints unchecked
            _int(' "$T42"
T43="$MVE::test_command_written_with_the_arm_is_the_one_analysed"
run arm-command "" "" "" "$T43"
run arm-command "$C" '    if "command" in body:
        options: list[object] = [body["command"]]' '    if False:  # MUTANT: the command written in the same PUT is not the one armed
        options: list[object] = [body["command"]]' "$T43"
T44="$MVE::test_legacy_time_attribute_arms_the_schedule"
run legacy-time "" "" "" "$T44"
run legacy-time "$C" '_SCHEDULE_ARM = frozenset({"status", "localtime", "time", "command"})' '_SCHEDULE_ARM = frozenset({"status", "localtime", "command"})  # MUTANT: no legacy time' "$T44"
T45="$MVE::test_foreign_loop_our_rule_sets_off_is_refused"
run reachable-loop "" "" "" "$T45"
run reachable-loop "$C" '    return _reachable_loop(ours, nodes, succ, eff), wild' '    return None, wild  # MUTANT: only loops back to ours' "$T45"
T46="$MVE::test_real_middle_baseline_is_not_refused $MVE::test_foreign_pair_that_needs_a_state_both_ways_is_not_a_loop"
run loop-sustain "" "" "" "$T46"
run loop-sustain "$C" '        if len(vals) > 1 and at not in written' '        if False and len(vals) > 1 and at not in written' "$T46"
T47="$MVE::test_delayed_rule_conditions_are_judged_at_expiry"
run ddx-expiry "" "" "" "$T47"
run ddx-expiry "$C" '        if pinned is not None and ca is not None and ca not in pinned and \' '        if False and pinned is not None and ca is not None and ca not in pinned and \' "$T47"
T48="$MVE::test_hue_tap_is_unsupported"
run tap "" "" "" "$T48"
run tap "$C" '            if _is_tap(c, t.sensor):
                return' '            if False:  # MUTANT: Tap compiled as a thousands-encoded switch
                return' "$T48"
T49="$MVE::test_raw_gate_write_resolves_like_a_typed_one"
run raw-alias "" "" "" "$T49"
run raw-alias "$C" '        addr = parse(_AT.sub(lambda m: c.sensor(m.group(0)), a.address))' '        addr = parse(a.address.replace("@", REF_PREFIX + "v_") if "@" in a.address else a.address)  # MUTANT' "$T49"
T50="$MVE::test_sensor_delete_before_its_referencing_rule_is_refused $MVE::test_revert_of_a_modify_that_added_a_reference_is_not_refused"
run delete-order "" "" "" "$T50"
run delete-order "$WR" '            if i:
                _advance(after, plan.ops[i - 1])' '            if False:  # MUTANT: dependencies judged on the live bridge only
                _advance(after, plan.ops[i - 1])' "$T50"
T51="$MVE::test_revert_holds_the_writer_lock_across_preflight"
run revert-lock "" "" "" "$T51"
run revert-lock "$WR" '        with self.lock:
            return self._revert(' '        if True:  # MUTANT: no lock across preflight
            return self._revert(' "$T51"
T52="$MVE::test_creating_op_never_matches_another_address"
run tag-address "" "" "" "$T52"
run tag-address "hue_bridge_ui/core/tag.py" 'and op.addr.cls is resource.cls and op.addr.id == resource.id and recorded_tag(op) == live]' 'and op.addr.cls is resource.cls and recorded_tag(op) == live]  # MUTANT: tag only' "$T52"
T53="$MVE::test_drift_judges_each_rule_by_its_own_references"
run drift-own-refs "" "" "" "$T53"
run drift-own-refs "$B" '                    if addr not in mine:
                        continue' '                    if False:  # MUTANT: every ref of the install
                        continue' "$T53"
# ---- install-surface hardening: one arm per mechanism
H=tests/compiler/test_install_surface_hardening.py
T54="$H::test_hue_tap_press_compiles_to_its_own_encoding"
run tap-codes "" "" "" "$T54"
run tap-codes "hue_bridge_ui/core/buttons.py" 'TAP_CODES: Mapping[int, int] = MappingProxyType({1: 34, 2: 16, 3: 17, 4: 18})' 'TAP_CODES: Mapping[int, int] = MappingProxyType({1: 1000, 2: 2000, 3: 3000, 4: 4000})  # MUTANT' "$T54"
T55="$H::test_loop_guard_written_by_reachable_helpers_is_a_loop $H::test_loop_guard_nobody_writes_still_stops_the_loop $MVE::test_real_middle_baseline_is_not_refused"
run helper-guard "" "" "" "$T55"
run helper-guard "$C" '    for k in (*cycle, *helpers):' '    for k in cycle:  # MUTANT: helpers ignored' "$T55"
T56="$H::test_command_written_by_an_earlier_action_is_the_one_armed $H::test_unrelated_command_is_still_not_a_loop"
run sched-carry "" "" "" "$T56"
run sched-carry "$C" '        options = [sch.body.get("command") if sch is not None else None, *((cmds or {}).get(a.id) or ())]' '        options = [sch.body.get("command") if sch is not None else None]  # MUTANT: stored command only' "$T56"
T57="$H::test_delete_sees_a_rule_created_earlier_in_the_plan $MVE::test_sensor_delete_before_its_referencing_rule_is_refused"
run plan-creates "" "" "" "$T57"
run plan-creates "$WR" '    if op.kind is OpKind.create:
        state[key] =' '    if op.kind is OpKind.create and False:  # MUTANT: earlier creates unseen
        state[key] =' "$T57"
T58="$H::test_unknown_create_at_a_known_address_is_never_repointed $H::test_unknown_create_at_its_address_is_still_claimed"
run pinned-address "" "" "" "$T58"
run pinned-address "$WR" '                if o.addr.is_ref:  # the POST' '                if True:  # MUTANT: any address with the tag; the POST' "$T58"
T59="$H::test_partial_uninstall_resumes"
run resume-uninstall "" "" "" "$T59"
run resume-uninstall "$WR" '        receipt = self._not_yet_undone(receipt)' '        pass  # MUTANT: no resume' "$T59"
# the poison check runs inside the writer, before the receipt closes
T60="$PJ::test_final_create_on_a_poisoned_id_closes_failed_before_any_crash_window"
run poison-before-close "" "" "" "$T60"
run poison-before-close "$WR" '                if after_create is not None and landed_create(done):' '                if False:  # MUTANT: no post-create hook' "$T60"
# with m=nothing + dim + window, the off follows the dim (@d), not the clock
P=hue_bridge_ui/web/programs.py
T61="$PJ::test_a_dim_started_inside_the_window_gets_its_off_after_the_window $PJ::test_a_dim_the_window_held_back_never_produces_an_off"
run dim-follows "" "" "" "$T61"
run dim-follows "$P" '                follow = (FlagIs("@d", True),) if dimmed else guard' '                follow = guard  # MUTANT: off gated by the clock' "$T61"
# a delete's referrers are re-read right before the DELETE, not only at _validate
T62="$PJ::test_a_waived_referrer_edited_after_validation_is_rechecked_at_delete_time $PJ::test_a_foreign_referrer_added_after_validation_blocks_the_delete"
run delete-recheck "" "" "" "$T62"
run delete-recheck "$WR" '                if op.kind is OpKind.delete:
                    self._recheck_referrers(' '                if False:  # MUTANT: no write-time referrer recheck
                    self._recheck_referrers(' "$T62"
# seen in a live run: the recording proxy applies the writer's ID_POISONED waiver by the SAME predicate,
# identity-scoped; the shared predicate's address-only mutant must also go RED on the proxy's scoping test
PW=tests/writer/test_proxy_poison_waiver.py
PX=tests/harness/recording_proxy.py
T63="$PW::test_install_handed_a_poisoned_id_deletes_it_as_id_poisoned_with_nothing_unexplained"
run proxy-poison-waiver "" "" "" "$T63"
run proxy-poison-waiver "$PX" '                    if poison_waived(stale, referrer):' '                    if False:  # MUTANT: proxy has no poison waiver' "$T63"
T64="$PW::test_the_proxy_waiver_is_identity_scoped"
run proxy-poison-identity "" "" "" "$T64"
run proxy-poison-identity "$WR" '    return recorded.get(canonical(referrer.address)) == referrer_identity(referrer)' '    return canonical(referrer.address) in recorded  # MUTANT: waiver by address' "$T64"
run proxy-poison-created "$PX" '            if hits:
                            named[canonical(x.address)]' '            if True:
                            named[canonical(x.address)]' "$T64"
T65="$PW::test_a_reused_id_does_not_inherit_the_previous_allocations_waiver"
run proxy-poison-reuse "" "" "" "$T65"
run proxy-poison-reuse "$PX" '                        self.index.poisoned[k] = named
                    else:' '                        self.index.poisoned[k] = named
                    else:  # MUTANT: stale waiver kept
                        pass
                    if False:' "$T65"
# an unparseable referrer at the write-time recheck closes the plan (WriteFailed), never a bare RefsError
# a bridge-probe start is clean only on the probe suite's own completion record
TC=tests/compiler/test_coordinator.py
T69="$TC::test_probe_completion_record_gates_clean"
run completion "" "" "" "$T69"
run completion "tests/harness/coordinator.py" '    return bool(record.get("probes") == sorted(P4_PROBES) and record.get("passed") == sorted(P4_PROBES))' '    return True  # MUTANT: any probe record clears a probe start' "$T69"
# the whitelist probe never builds a URL from a non-component username
TG=tests/compiler/test_rig_guard.py
T71="$TG::test_whitelist_delete_probe_refuses_a_non_component_username"
run whitelist-component "" "" "" "$T71"
run whitelist-component "tests/harness/canary.py" '        if not _USERNAME_COMPONENT.fullmatch(username):' '        if False:  # MUTANT: any username' "$T71"
# a refused schedule delete keeps the clock sensor it writes
T72="$TC::test_refused_schedule_delete_keeps_its_clock_sensor"
run sched-keeps-sensor "" "" "" "$T72"
run sched-keeps-sensor "tests/harness/canary.py" '    "schedules": frozenset({"sensors", "scenes", "groups", "lights", "resourcelinks"}),' '    "schedules": frozenset({"scenes", "groups", "lights", "resourcelinks"}),  # MUTANT: schedules read no sensor' "$T72"
T73="$TC::test_probe_made_close_keeps_the_clock_sensor_after_a_refused_schedule_delete"
run made-keeps-sensor "" "" "" "$T73"
run made-keeps-sensor "tests/e2e/test_p4_probes.py" '        errors = self.p.cleanup(lambda x: x in mine)' '        errors = self.p.cleanup()  # MUTANT: one probe closes every probe items' "$T73"
# the live-rig harness
TR3=tests/compiler/test_rig_recovery_and_locks.py
T74="$TC::test_refused_rule_delete_keeps_the_schedule_and_sensor_it_references $TC::test_probe_made_close_keeps_schedule_and_sensor_after_a_refused_rule_delete"
run rule-keeps-schedule "" "" "" "$T74"
run rule-keeps-schedule "tests/harness/canary.py" '    "rules": frozenset({"sensors", "schedules", "scenes", "groups", "lights", "resourcelinks"}),' '    "rules": frozenset({"sensors", "scenes", "groups", "lights", "resourcelinks"}),  # MUTANT: a rule never targets a schedule' "$T74"
T75="$TR3::test_canary_planter_init_failure_still_restores_light_8_and_sweeps"
run planter-after-light "" "" "" "$T75"
run planter-after-light "tests/compiler/conftest.py" '    p: CanaryPlanter | None = None
    try:' '    p: CanaryPlanter | None = planter()  # MUTANT: built before the protected path
    try:' "$T75"
T76="$TC::test_probe_gone_sends_no_delete_for_a_cascaded_resource $TG::test_forget_is_ledger_only_and_refuses_a_resource_still_present"
run gone-ledger-only "" "" "" "$T76"
run gone-ledger-only "tests/e2e/test_p4_probes.py" '        self.p.forget(cls, rid)' '        self.p.remove(cls, rid)  # MUTANT: a second DELETE' "$TC::test_probe_gone_sends_no_delete_for_a_cascaded_resource"
run gone-ledger-only "tests/harness/canary.py" '        if self._own(cls, rid) is not None:
            raise CanaryError(f"refused forget' '        if False:  # MUTANT: forget without proof
            raise CanaryError(f"refused forget' "$TG::test_forget_is_ledger_only_and_refuses_a_resource_still_present"
T78="$TC::test_probe_schedule_due_and_baseline_are_read_per_schedule_before_its_post"
run per-schedule-due "" "" "" "$T78"
run per-schedule-due "tests/e2e/test_p4_probes.py" '        d = (br.local_now() + timedelta(seconds=LEAD_S + stagger)).replace(microsecond=0)' '        self.t0 = getattr(self, "t0", None) or br.local_now()  # MUTANT: one clock read for the batch
        d = (self.t0 + timedelta(seconds=LEAD_S + stagger)).replace(microsecond=0)' "$T78"
# consolidation:
# ONE identity predicate, ONE retention rule, ONE ledger reconcile; the F4 poller starts per schedule
MX="$TG::test_every_canary_delete_and_settle_reads_identity_first"
T79="$MX $TG::test_cascaded_targets_are_reconciled_from_the_ledger_never_re_deleted $TG::test_failed_reader_delete_keeps_its_links_and_everything_they_could_cascade $TG::test_resourcelink_delete_refused_when_its_links_changed $TC::test_probe_poller_watches_each_schedule_from_its_own_post"
run canary-consolidation "" "" "" "$T79"
run identity-nonce "tests/harness/canary.py" '        if not isinstance(body, dict) or body.get(row["field"]) != row["value"]:
            return False' '        if not isinstance(body, dict):  # MUTANT: the id alone is identity
            return False' "$MX"
run identity-owner "tests/harness/canary.py" '        if row["cls"] in _OWNED and body.get("owner") != self.__key:
            return False' '        if False:  # MUTANT: any owner
            return False' "$MX"
run identity-links "tests/harness/canary.py" '            return isinstance(live, list) and {str(x) for x in live} <= set(row["links"])' '            return isinstance(live, list)  # MUTANT: a grown link is still ours' "$TG::test_resourcelink_delete_refused_when_its_links_changed"
run delete-reads-first "tests/harness/canary.py" '        if self._own(cls, rid) is None:
            return
        with admitted' '        pass  # MUTANT: DELETE by id, no identity read
        with admitted' "$MX"
run reconcile-foreign "tests/harness/canary.py" '        elif status == 200:
            how = "foreign_at_id"' '        elif status == 200:
            return cur  # MUTANT: a foreign resource at our id is treated as ours' "$MX"
run reconcile-ledger "tests/harness/canary.py" '        del self.rows[(cls, rid)]
        self._note({"op": "deleted", "cls": cls, "id": rid, "how": how})
        return None' '        return None  # MUTANT: settled on the bridge, never in the ledger: the next cleanup re-DELETEs the id' "$MX $TG::test_cascaded_targets_are_reconciled_from_the_ledger_never_re_deleted"
run keep-links-after-failed-reader "tests/harness/canary.py" '    "rules": frozenset({"sensors", "schedules", "scenes", "groups", "lights", "resourcelinks"}),
    "schedules": frozenset({"sensors", "scenes", "groups", "lights", "resourcelinks"}),' '    "rules": frozenset({"sensors", "schedules", "scenes", "groups", "lights"}),  # MUTANT: links deletable
    "schedules": frozenset({"sensors", "scenes", "groups", "lights"}),' "$TG::test_failed_reader_delete_keeps_its_links_and_everything_they_could_cascade"
run keep-rule "tests/harness/canary.py" '                failed |= {cls} & READERS' '                pass  # MUTANT: a failed reader delete keeps nothing' "$TG::test_failed_reader_delete_keeps_its_links_and_everything_they_could_cascade"
run poller-per-schedule "tests/e2e/test_p4_probes.py" '        self.b, self.sensors, self.schedules = b, sensors, schedules' '        self.b, self.sensors, self.schedules = b, sensors, dict(schedules)  # MUTANT: a snapshot: a later POST is never watched' "$TC::test_probe_poller_watches_each_schedule_from_its_own_post"
T66="tests/writer/test_delete_referrer_recheck.py::test_unparseable_resource_appearing_mid_plan_closes_the_plan_failed"
run recheck-unparseable "" "" "" "$T66"
run recheck-unparseable "$WR" '        except RefsError as e:  # an unparseable resource: refused, so the receipt closes' '        except ZeroDivisionError as e:  # MUTANT: RefsError escapes' "$T66"
# foreign_delete needs a CleanupProof for THIS address and the ownership's predicate
TO=tests/test_ownership.py
OW=hue_bridge_ui/core/ownership.py
T67="$TO::test_foreign_delete_proof_is_for_this_address_and_bridge $TO::test_foreign_delete_needs_the_ownerships_predicate"
run fdelete-proof "" "" "" "$T67"
run fdelete-proof "$OW" '            and proof.address == target.resource and proof.bridge_id == bridge_id.upper()' '            and True  # MUTANT: any proof, any address' "$T67"
run fdelete-predicate "$OW" '            and proof.predicate in _FOREIGN_DELETE_PREDICATES.get(own, frozenset()))' '            and True)  # MUTANT: any predicate' "$T67"
T68="$TO::test_adopted_structural_status_only_on_rules_and_schedules"
run adopted-status "" "" "" "$T68"
run adopted-status "$OW" '            return kind is WriteKind.structural and field == "status" and cls in _ADOPTED_STATUS_CLASSES' '            return kind is WriteKind.structural  # MUTANT: any field, any class' "$T68"
# ONE predicate says what a valid proof is
CL=hue_bridge_ui/core/cleanup.py
T70="$TO::test_replaced_proof_is_rejected $TO::test_look_alike_proof_is_rejected"
run proof-genuine "" "" "" "$T70"
run proof-genuine "$OW" '    return (genuine(proof) and target is not None and bridge_id is not None' '    return (proof is not None and target is not None and bridge_id is not None  # MUTANT: no seal check' "$T70"
run proof-type "$CL" '    if type(proof) is not CleanupProof:' '    if False:  # MUTANT: any type' "$TO::test_look_alike_proof_is_rejected"
run proof-seal-fields "$CL" '    msg = "\x1f".join((bridge_id, address.cls.value, address.id, "/".join(address.subpath),
                        fingerprint, batch_id, predicate)).encode()' '    msg = b"x"  # MUTANT: seal covers no field' "$TO::test_replaced_proof_is_rejected"
# effects consolidation: the v2 settlement primitives, the host-ops projection and the probe ledger
V2=hue_bridge_ui/writer/v2.py
SJ=hue_bridge_ui/stream/journal.py
PE=tests/e2e/probes_effects.py
T85="tests/writer/test_v2_writer.py::test_acknowledged_create_is_never_resolved_by_tag"
run v2-claim-by-id "" "" "" "$T85"
run v2-claim-by-id "$V2" '        pool = list(live.values()) if at.is_ref else [live[at.id]] if at.id in live else []' '        pool = list(live.values())  # MUTANT: an acknowledged id is resolved by tag' "$T85"
T86="tests/writer/test_v2_writer.py::test_resolving_one_unknown_create_does_not_resurrect_a_deleted_sibling"
run host-rejournal-dedup "" "" "" "$T86"
run host-rejournal-dedup "$SJ" '                if not self._projected(op) or j in seen:' '                if not self._projected(op):  # MUTANT: a re-journal re-projects every landed create' "$T86"
T87="tests/writer/test_v2_writer.py::test_delete_refuses_while_a_foreign_rule_names_the_v1_mirror"
run v2-mirror-referrers "" "" "" "$T87"
run v2-mirror-referrers "$V2" '        if isinstance(v1, str) and v1.startswith("/groups/"):
            self.w._refuse_referrers(plan, op, parse(v1), view, ctx, when)' '        if False:  # MUTANT: no reverse-reference check on the v1 mirror
            self.w._refuse_referrers(plan, op, parse(v1), view, ctx, when)' "$T87"
run v2-mirror-recheck "$V2" '                if op.kind is OpKind.delete:  # a referrer may have appeared since `_validate`' '                if False:  # MUTANT: no write-time recheck' "$T87"
T88="tests/e2e/test_probes_offline.py::test_e9_retires_a_light_obligation_once_its_readback_matches"
run ledger-retire-light "" "" "" "$T88"
run ledger-retire-light "$PE" '        if ok:
            p.ledger.retire_light(lid, rep["lights"][lid])' '        if False:  # MUTANT: a paid light stays an obligation
            p.ledger.retire_light(lid, rep["lights"][lid])' "$T88"
T89="tests/e2e/test_probes_offline.py::test_e9_retires_a_configuration_only_when_the_final_readback_shows_it_gone"
run ledger-retire-config "" "" "" "$T89"
run ledger-retire-config "$PE" '    p.ledger.retire_configs(mine - after)' '    p.ledger.retire_configs(mine)  # MUTANT: the ack retires the configuration' "$T89"
T90="tests/e2e/test_probes_offline.py::test_canary_configuration_marks_its_member_light_touched_before_the_post"
run ledger-canary-touch "" "" "" "$T90"
run ledger-canary-touch "$PE" '        self.ledger.touch(light, self.light)
        e = self.ledger.intend("canary", name)' '        e = self.ledger.intend("canary", name)  # MUTANT: the canary member light is not owed' "$T90"
T91="tests/e2e/test_probes_offline.py::test_recovery_resolves_unknown_creates_before_collecting_the_cleanup_set"
run ledger-resolve-first "" "" "" "$T91"
run ledger-resolve-first "$PE" '    p.v2.resolve_unknown()
    p.ledger.resolve(p.configs())' '    p.ledger.resolve(p.configs())  # MUTANT: unknown creates are not claimed before cleanup' "$T91"
T92="tests/e2e/test_probes_offline.py::test_p0_5_fails_when_the_web_sender_dies_before_the_competing_start"
run sender-death "" "" "" "$T92"
run sender-death "$PE" '        if died or not sender.is_alive() or sent[0] == before:  # the competing start needs a LIVE web stream' '        if False:  # MUTANT: a dead web stream is not a finding' "$T92"
T93="tests/writer/test_proxy_gate.py::test_v2_start_is_judged_on_the_live_members"
run proxy-start-live-members "" "" "" "$T93"
run proxy-start-live-members "$PX" '        elif isinstance(body, Mapping) and body.get("action") == "start":' '        elif False:  # MUTANT: a start is not judged on the live members' "$T93"
T94="tests/writer/test_proxy_gate.py::test_v2_delete_ack_keeps_the_creation_record_until_a_read_shows_it_gone"
run proxy-delete-readback "" "" "" "$T94"
run proxy-delete-readback "$PX" '            if not still:
                self.index.by.pop((self.bridge_id, a.cls, a.id), None)' '            if True:  # MUTANT: the ack alone forgets the creation
                self.index.by.pop((self.bridge_id, a.cls, a.id), None)' "$T94"
T95="tests/writer/test_v2_writer.py::test_acknowledged_id_is_journaled_before_the_readback"
run v2-acked-id-durable "" "" "" "$T95"
run v2-acked-id-durable "$V2" '            self._log(HostKind.config_intent, intent)  # settlement (in-line or after a crash) looks only here' '            pass  # MUTANT: the acknowledged id lives only in memory' "$T95"
T96="tests/e2e/test_probes_offline.py::test_e9_rechecks_the_stream_holder_before_each_destructive_step"
run recheck-holder "" "" "" "$T96"
run recheck-holder "$PE" '        live = live_or_refuse()
        if cid not in live:
            continue' '        if cid not in live:  # MUTANT: one snapshot for the whole cleanup
            continue' "$T96"
T97="tests/e2e/test_probes_offline.py::test_e9_refuses_an_active_configuration_with_no_streamer_identity"
run fail-closed-streamer "" "" "" "$T97"
run fail-closed-streamer "$PE" '            if c.get("status") == "active" and (cid not in app or (c.get("active_streamer") or {}).get("rid") != app[cid]):' '            if c.get("status") == "active" and (c.get("active_streamer") or {}).get("rid") != app.get(cid):  # MUTANT' "$T97"
T98="tests/e2e/test_probes_offline.py::test_e9_keeps_an_unresolved_create_intent_as_an_obligation"
run unresolved-intent "" "" "" "$T98"
run unresolved-intent "$PE" '    rep["unresolved_intents"] = [c["name"] for c in p.ledger.configs if c["id"] is None]' '    rep["unresolved_intents"] = []  # MUTANT: an unaccounted POST is not a debt' "$T98"
T99="tests/writer/test_proxy_gate.py::test_v2_delete_is_judged_on_the_mirror_groups_referrers"
run proxy-delete-mirror-refs "" "" "" "$T99"
run proxy-delete-mirror-refs "$PX" '        if method == "DELETE":  # deleting a configuration deletes its v1 mirror group: the writer'"'"'s referrer gate' '        if False:  # MUTANT: no referrer check on the mirror group' "$T99"
# ONE identity predicate before every act of the bridge probe harness
CN=tests/harness/canary.py
P4F=tests/e2e/test_p4_probes.py
T100="$TG::test_unrecognizable_200_is_unreadable_never_foreign $TG::test_fence_is_rechecked_after_the_identity_read $TG::test_whitelist_probe_rechecks_the_fence_after_its_config_read $TG::test_link_delete_refused_when_a_recyclable_target_is_no_longer_ours $TG::test_link_delete_allowed_over_our_own_and_non_recyclable_targets $TG::test_rules_are_deleted_before_a_newer_schedule_they_target $TG::test_adopt_refuses_a_ledger_value_that_does_not_carry_its_nonce $TG::test_schedule_baseline_is_read_right_after_its_own_post $TG::test_schedule_baseline_refuses_a_readback_that_is_not_ours $TG::test_schedule_baseline_carries_no_key_into_evidence $TG::test_poller_traces_only_schedules_registered_before_its_read $TG::test_probe_success_is_recorded_only_after_its_cleanup $TR3::test_recovery_adopts_stand_in_referrers_only_after_quiescence"
run identity-before-act "" "" "" "$T100"
run unproven-replacement "$CN" '        elif not self._shaped(cls, cur):' '        elif False:  # MUTANT: any 200 dict proves a replacement' "$TG::test_unrecognizable_200_is_unreadable_never_foreign"
run fence-after-read "$CN" '            self._fenced(f"/{cls}/{rid}")  # the lease may have gone while we read' '            pass  # MUTANT: no fence after the identity GET' "$TG::test_fence_is_rechecked_after_the_identity_read"
run fence-after-config "$CN" '        self._fenced("probe whitelist delete")  # the lease may have gone during' '        pass  # MUTANT: no fence after the config read' "$TG::test_whitelist_probe_rechecks_the_fence_after_its_config_read"
run link-targets-ours "$CN" '                self._targets_ours(rid, cur)' '                pass  # MUTANT: an unchanged entry proves its target' "$TG::test_link_delete_refused_when_a_recyclable_target_is_no_longer_ours"
run rules-before-schedules "$CN" 'TIER = {"rules": 0, "schedules": 1, "resourcelinks": 2}' 'TIER = {"rules": 0, "schedules": 0, "resourcelinks": 2}  # MUTANT: one reader tier' "$TG::test_rules_are_deleted_before_a_newer_schedule_they_target"
run adopt-nonce-in-value "$CN" '            if str(row["nonce"]) not in str(row["value"]):' '            if False:  # MUTANT: a value without its nonce is identity' "$TG::test_adopt_refuses_a_ledger_value_that_does_not_carry_its_nonce"
run baseline-identity "$P4F" '        self.created[k] = made.p.read("schedules", sid)' '        self.created[k] = br.get(f"schedules/{sid}")  # MUTANT: the id alone' "$TG::test_schedule_baseline_refuses_a_readback_that_is_not_ours"
run read-masks-key "$CN" '        return KEY_SHAPE.sub("<key-shaped>", text.replace(self.__key, "<canary>"))' '        return text  # MUTANT: the raw key rides into evidence' "$TG::test_schedule_baseline_carries_no_key_into_evidence"
run read-masks-foreign-key "$CN" '        return KEY_SHAPE.sub("<key-shaped>", text.replace(self.__key, "<canary>"))' '        return text.replace(self.__key, "<canary>")  # MUTANT: only our key masked' "$TG::test_schedule_baseline_carries_no_key_into_evidence"
run poller-snapshot-first "$P4F" '        watched = dict(self.schedules)
        full = self.b.full()' '        full = self.b.full()
        watched = dict(self.schedules)  # MUTANT: the registry after the read' "$TG::test_poller_traces_only_schedules_registered_before_its_read"
run success-after-cleanup "$P4F" '    if made is not None:
        made.passing.append(name)' '    _results()[name] = True  # MUTANT: success before cleanup' "$TG::test_probe_success_is_recorded_only_after_its_cleanup"
run settle-before-adopt "tests/compiler/conftest.py" '            why = settle() if settle is not None else "no quiescence proof"
            # a stand-in rule/schedule/resourcelink naming one of our resources makes its revert refuse reverse_ref;
            # the stand-in cleanup below runs only after a clean sweep, so those go first (cross-key)
            referrers = _drop_standin_referrers(p)' '            referrers = _drop_standin_referrers(p)
            why = settle() if settle is not None else "no quiescence proof"  # MUTANT: adopt before quiescence' "$TR3::test_recovery_adopts_stand_in_referrers_only_after_quiescence"
T101="$TG::test_canary_diagnostics_mask_resource_credentials $TG::test_absent_key_probe_only_accepts_definite_post_refusal"
run probe-error-paths "" "" "" "$T101"
run read-error-redaction "$CN" '        raise CanaryError(f"refused read /{cls}/{rid}: not ours ({status} {self._redact(json.dumps(cur))[:200]})")' '        raise CanaryError(f"refused read /{cls}/{rid}: not ours ({status} {json.dumps(cur)[:200]})")' "$TG::test_canary_diagnostics_mask_resource_credentials[identity]"
run definite-post-refusal "$P4F" '            except CanaryRefused as e:' '            except CanaryError as e:  # MUTANT: readback errors counted as POST refusals' "$TG::test_absent_key_probe_only_accepts_definite_post_refusal"
T102="$TG::test_unrecognizable_200_is_unreadable_never_foreign $TG::test_link_delete_refuses_unreadable_target_recycle $TG::test_link_delete_allowed_over_our_own_and_non_recyclable_targets $TG::test_every_canary_delete_and_settle_reads_identity_first"
run readable-resource "" "" "" "$T102"
run resource-field-types "$CN" '        return all(isinstance(cur.get(k), typ) for k, typ in required.items())' '        return all(k in cur for k in _SHAPE.get(cls, {}))  # MUTANT: presence alone proves readability' "$TG::test_unrecognizable_200_is_unreadable_never_foreign"
run owned-resource-readable "$CN" '        if status == 200 and self._shaped(cls, cur) and self.is_ours(cur, row):' '        if status == 200 and isinstance(cur, dict) and self.is_ours(cur, row):  # MUTANT: nonce bypasses structural validation' "$TG::test_unrecognizable_200_is_unreadable_never_foreign"
run unknown-recycle-is-false "$CN" '            if not self._shaped(tcls, body, victim=True):
                raise CanaryError(f"refused delete /resourcelinks/{rid}: target {entry} unreadable")' '            if not self._shaped(tcls, body, victim=True):
                continue  # MUTANT: unreadable target treated as recycle:false' "$TG::test_link_delete_refuses_unreadable_target_recycle"
# bounded adoption / nested-link safety
T103="$TG::test_unreadable_recorded_rule_retains_recovery_obligations $TG::test_nested_recyclable_link_is_unsupported"
run adoption-nested "" "" "" "$T103"
run adoption-readable "$CN" '                if "id" in rec and not self._shaped(cls, body):' '                if False:  # MUTANT: adoption skips unreadable known IDs' "$TG::test_unreadable_recorded_rule_retains_recovery_obligations"
run read-readable "$CN" '        if status == 200 and not self._shaped(cls, cur):' '        if False:  # MUTANT: readback trusts identity alone' "$TG::test_unreadable_recorded_rule_retains_recovery_obligations"
run recovery-adoption-abort "tests/compiler/conftest.py" '            if any(x.startswith("FAILED") for x in referrers):' '            if False:  # MUTANT: sweep despite incomplete adoption' "$TG::test_unreadable_recorded_rule_retains_recovery_obligations"
run nested-cascade "$CN" '            if tcls == "resourcelinks":' '            if False:  # MUTANT: allow unsupported nested GC' "$TG::test_nested_recyclable_link_is_unsupported"
# schedules: key leg, EMBED scan, substitution locator, generation tokens, alerts
TU=tests/schedules/test_units.py
TR=tests/private/test_rotation.py
RF=hue_bridge_ui/core/refs.py
SE=hue_bridge_ui/writer/session.py
SC=hue_bridge_ui/schedules/__init__.py
T100="$TU::test_command_rewritten_to_foreign_key_is_foreign_conflict"
run sched-key-leg "" "" "" "$T100"
run sched-key-leg "$OW" '    return tok is not None and tok[0] in OUR_SCHEDULE_LABELS' '    return True  # MUTANT: no key leg' "$T100"
T101="$TU::test_embed_refused"
run embed-outside-field "" "" "" "$T101"
run embed-outside-field "$RF" '        if _key_bearing(s):
            out.append' '        if False:  # MUTANT: no scan outside command.address
            out.append' "$T101"
run embed-generation "$RF" '        elif loc.hmac8 not in held:' '        elif False:  # MUTANT: any generation' "$T101"
T102="$TU::test_embed_refused_at_the_writer_and_the_wire"
run embed-writer "" "" "" "$T102"
run embed-writer "$WR" '        bad = embed_violations(body, self.sched_generations)' '        bad = []  # MUTANT: writer skips the EMBED scan' "$T102"
T103="tests/schedules/test_clock_install.py::test_install_fire_uninstall_byte_equal"
run sched-substitute "" "" "" "$T103"
run sched-substitute "$SE" '        out["command"]["address"] = f"/api/{self.__sched[loc.hmac8]}/sensors/{loc.sensor}/state"' '        pass  # MUTANT: no raw-key substitution' "$T103"
T104="$TU::test_client_generation_tokens"
run gen-token "" "" "" "$T104"
run gen-token "hue_bridge_ui/bridge/client.py" '        return generation_token(OUR_LABEL if raw == self.__key else self._labels.get(h, h), h)' '        return generation_token("sched", "00000000")  # MUTANT: generations collapse' "$T104"
T105="$TR::test_missed_fire $TU::test_missed_fire_pure"
run missed-fire "" "" "" "$T105"
run missed-fire "$SC" '            if last is None or last < due - early:' '            if False:  # MUTANT: never missed' "$T105"
T106="$TR::test_stale_missing_and_missed_fire $TU::test_stale_and_missing_pure"
run key-stale "" "" "" "$T106"
run key-stale "$SC" '            if cur is None or loc.hmac8 != cur[1]:' '            if False:  # MUTANT: generation never compared' "$T106"
run key-missing "$SC" '    if cur is not None and cur[1] not in whitelist:' '    if False:  # MUTANT: whitelist never read' "$T106"
T107="$TU::test_schedule_capacity_boundary"
run sched-capacity "" "" "" "$T107"
run sched-capacity "hue_bridge_ui/backend/hue_v1_rules/compiler.py" '    delta = {"sensors": len(c.memory), "rules": len(c.rules), "schedules": len(c.schedules),' '    delta = {"sensors": len(c.memory), "rules": len(c.rules),  # MUTANT: schedules not counted' "$T107"
T108="$TR::test_removal_refused_while_a_schedule_is_on_old $TR::test_rotation_drill"
run rekey-removal "" "" "" "$T108"
run rekey-removal "scripts/rekey_schedules.py" '    if old in gens or new not in gens:' '    if False:  # MUTANT: removal never verified' "$T108"
T109="$TU::test_rekeyed_only"
run rekeyed-only "" "" "" "$T109"
run rekeyed-only "$RF" '    return a.sensor == b.sensor and ca.get("body") == cb.get("body") and ca.get("method") == cb.get("method")' '    return True  # MUTANT: any command change is a rotation' "$T109"
T110="$TU::test_compiled_schedule_shape tests/schedules/test_clock_goldens.py::test_clock_golden"
run unbounded-autodelete "" "" "" "$T110"
run unbounded-autodelete "$RF" 'UNBOUNDED_FORMS: frozenset[str] = frozenset({"F1", "F3"})' 'UNBOUNDED_FORMS: frozenset[str] = frozenset({"F1"})  # MUTANT: R/ keeps autodelete' "$T110"
T111="tests/schedules/test_clock_install.py::test_install_fire_uninstall_byte_equal $TR::test_rotation_drill"
run cloud-key-alias "" "" "" "$T111"
run cloud-key-alias "hue_bridge_ui/writer/writer.py" '        reader.learn_aliases(raws)  # a cloud-minted sched key is stored by its app id (whitelist + command)' '        pass  # MUTANT: cloud-minted sched key not aliased' "$T111"
T112="tests/schedules/test_clock_install.py::test_reap_deletes_the_schedule_before_the_sensor_it_writes"
run reap-sched-order "" "" "" "$T112"
run reap-sched-order "$B" '                                     a.cls is Class.sensors))' '                                     False))  # MUTANT: schedules may follow their sensor' "$T112"
# bundles: the bundle links exactly the plan's creates, LINK_CAP / LINK_FOREIGN /
# RECYCLE_TARGET, the writer's bundle shape, REVERSE_REF_LINK at uninstall and at the writer, bundle-first order
TRF=tests/compiler/test_refusals.py
TI=tests/compiler/test_install.py
T113="$TRF::test_bundle_is_the_last_create_and_links_exactly_the_plans_creates"
run bundle-links "" "" "" "$T113"
run bundle-links "$C" '    return [canonical(o.addr) for o in ops if o.kind is OpKind.create and o.addr.cls is not Class.resourcelinks]' '    return [canonical(o.addr) for o in ops if o.kind is OpKind.create and o.addr.cls is Class.rules]  # MUTANT: rules only' "$T113"
T114="$TRF::test_link_cap_refused_over_64_entries"
run link-cap "" "" "" "$T114"
run link-cap "$C" '    if len(links) > BUNDLE_LINK_CAP:' '    if False:  # MUTANT: no LINK_CAP' "$T114"
T115="$TRF::test_link_to_a_foreign_resource_refused_link_foreign $TRF::test_link_to_a_foreign_recycle_true_resource_keeps_recycle_target"
run link-foreign "" "" "" "$T115"
run link-foreign "$C" '    for v in viol:
        live = view.get(v.ref.addr.resource)
        where = f"bundle' '    for v in viol[:0]:  # MUTANT: link targets never judged
        live = view.get(v.ref.addr.resource)
        where = f"bundle' "$T115"
run link-recycle "$C" '        if live is not None and live.body.get("recycle") is True:
            raise CompileError(Reason.RECYCLE_TARGET, f"{where}: non-ours recycle:true resource")
        raise CompileError(Reason.LINK_FOREIGN' '        raise CompileError(Reason.LINK_FOREIGN' "$TRF::test_link_to_a_foreign_recycle_true_resource_keeps_recycle_target"
T116="$TI::test_writer_refuses_a_resourcelink_create_that_is_not_a_bundle"
run writer-bundle-shape "" "" "" "$T116"
run writer-bundle-shape "$WR" '                    bad = bundle_problems(body)' '                    bad: list[str] = []  # MUTANT: any resourcelink body' "$T116"
T117="$TI::test_writer_refuses_a_bundle_linking_foreign_link_foreign_and_recycle_target"
run writer-link-reason "" "" "" "$T117"
run writer-link-reason "$WR" '            if v.ref.kind is RefKind.link and v.code == "OWNERSHIP":' '            if False:  # MUTANT: link refusals carry the generic reason' "$T117"
T118="$TI::test_foreign_link_naming_our_rule_refuses_uninstall_then_succeeds_once_removed"
run uninstall-reverse-link "" "" "" "$T118"
run uninstall-reverse-link "$B" '            if links:
                raise WriteRefused(Code.OWNERSHIP, "reverse_ref_link"' '            if False:  # MUTANT: no REVERSE_REF_LINK pre-check
                raise WriteRefused(Code.OWNERSHIP, "reverse_ref_link"' "$T118"
T119="$TI::test_writer_refuses_reverse_ref_link_at_delete_time"
run writer-reverse-link "" "" "" "$T119"
run writer-reverse-link "$WR" '"reverse_ref_link" if ref.kind is RefKind.link else "reverse_ref",' '"reverse_ref",  # MUTANT: a foreign bundle is an ordinary referrer' "$T119"
# bundle cascade on delete, link identity at POST
T120="$TI::test_bundle_delete_refuses_a_foreign_recycle_target_added_since_install $TI::test_cleanup_refuses_a_bundle_whose_links_gained_a_foreign_recycle_target"
run bundle-cascade "" "" "" "$T120"
run bundle-cascade "$WR" '                self._refuse_bundle_cascade(addr, pre or {})' '                pass  # MUTANT: a bundle delete never checks what it would garbage-collect' "$T120"
T121="$TI::test_bundle_post_refuses_a_link_whose_create_was_replaced"
run bundle-link-recheck "" "" "" "$T121"
run bundle-link-recheck "$WR" '                self._recheck_bundle_targets(op, created, tags)' '                pass  # MUTANT: bundle links not re-read before the POST' "$T121"
# schedules: key-bearing dict keys redacted, revoked key tolerated, schedule rename keeps
# its tag, unresolved schedule create holds its sensor, clock-sensor identity before the schedule POST, command
# field per sensor type, runtime schedule checks
TUS=tests/schedules/test_units.py
TCI=tests/schedules/test_clock_install.py
TRO=tests/private/test_rotation.py
T122="$TUS::test_embed_diagnostic_never_carries_the_key"
run embed-key-redact "" "" "" "$T122"
run embed-key-redact "hue_bridge_ui/core/refs.py" '            name = "<key-bearing key>" if _key_bearing(str(k)) else str(k)' '            name = str(k)  # MUTANT: the key goes into the diagnostic' "$T122"
T123="$TRO::test_verify_removed_runs_once_the_old_key_is_revoked"
run revoked-alias "" "" "" "$T123"
run revoked-alias "hue_bridge_ui/bridge/client.py" '                except KeyRevoked:
                    app = ""' '                except ZeroDivisionError:  # MUTANT: a revoked key aborts the open
                    app = ""' "$T123"
T124="$TUS::test_schedule_rename_keeps_the_ownership_tag"
run sched-rename-tag "" "" "" "$T124"
run sched-rename-tag "$WR" '            if op.kind is OpKind.modify and addr.cls in (Class.rules, Class.sensors, Class.schedules) \' '            if op.kind is OpKind.modify and addr.cls in (Class.rules, Class.sensors) \' "$T124"
T125="$TCI::test_unknown_schedule_create_keeps_its_clock_sensor"
run sched-pending-hold "" "" "" "$T125"
run sched-pending-hold "$B" '                           and o.addr.cls in (Class.rules, Class.schedules) for o in r.ops)' '                           and o.addr.cls is Class.rules for o in r.ops)  # MUTANT' "$T125"
T126="$TCI::test_clock_sensor_replaced_before_the_schedule_post_aborts"
run sched-concrete "" "" "" "$T126"
run sched-concrete "$B" '                    if have_s != want_s:' '                    if False:  # MUTANT: clock sensor never rechecked' "$T126"
T127="$TUS::test_command_field_matches_the_sensor_type"
run sched-cmd-field "" "" "" "$T127"
run sched-cmd-field "$WR" '        if isinstance(cbody, Mapping) and set(cbody) != {_MEMORY_FIELD[str(typ)]}:' '        if False:  # MUTANT: any field on any memory sensor' "$T127"
T128="$TRO::test_runtime_wires_sched_keys_and_runs_the_checks"
run runtime-sched-checks "" "" "" "$T128"
run runtime-sched-checks "hue_bridge_ui/runtime.py" '                n += len(be.check_schedules(b))' '                pass  # MUTANT: checks never run' "$T128"
# schedules: only 401/403 skips a key; transient failures retry then raise
TBC=tests/bridge/test_bridge_client.py
T129="$TBC::test_learn_aliases_retries_a_transient_failure $TBC::test_learn_aliases_raises_after_three_server_errors"
run alias-transient "" "" "" "$T129"
run alias-transient "hue_bridge_ui/bridge/client.py" '                except KeyRevoked:
                    app = ""' '                except BridgeError:  # MUTANT: any failure reads as revoked
                    app = ""' "$T129"
# importer preview: one arm per mechanism
TIMP=tests/importer/test_importer.py
T130="$TIMP::test_decompile_refuses_a_disabled_memory"
run decompile-lossless "" "" "" "$T130"
run decompile-lossless hue_bridge_ui/importer/decompile.py '        if (dc.sensors[m].get("config") or {}).get("on") is False:' '        if False:  # MUTANT: a disabled memory imports as an enabled Virtual' "$T130"
T131="$TIMP::test_sim_a_loop_on_both_sides_is_a_divergence"
run sim-loop "" "" "" "$T131"
run sim-loop hue_bridge_ui/sim/diff.py '                    hit = Divergence(on, tuple(s.name for s in seq), "*", "rule_loop", True, True)' '                    hit = None  # MUTANT: loops compare equal' "$T131"
T132="$TIMP::test_closure_a_outside_rule_on_the_same_trigger_refuses"
run closure-a "" "" "" "$T132"
run closure-a hue_bridge_ui/importer/cluster.py '        if same:' '        if False:  # MUTANT: a same-trigger outside rule imports' "$T132"
T133="$TIMP::test_closure_b_outside_rule_reading_what_the_cluster_writes_refuses"
run closure-b "" "" "" "$T133"
run closure-b hue_bridge_ui/importer/cluster.py '        if rhit:' '        if False:  # MUTANT: an outside reader of our writes imports' "$T133"
T134="$TIMP::test_closure_c_outside_rule_writing_what_the_cluster_reads_refuses"
run closure-c "" "" "" "$T134"
run closure-c hue_bridge_ui/importer/cluster.py '        if whit:' '        if False:  # MUTANT: an outside writer of our reads imports' "$T134"
T135="$TIMP::test_closure_commuting_write_only_overlap_is_allowed_and_shown"
run closure-also "" "" "" "$T135"
run closure-also hue_bridge_ui/importer/cluster.py '            also.append(' '            (lambda *_: None)(' "$T135"
T136="$TIMP::test_outside_light_reader_refuses_even_at_equal_depth"
run outside-light-reader "" "" "" "$T136"
run outside-light-reader hue_bridge_ui/importer/cluster.py '        if rl & writes_l or _direct(ra & writes_a):' '        if False:  # MUTANT: outside light readers accepted' "$T136"
T137="$TIMP::test_eq_only_shared_input_is_not_independent"
run implicit-input "" "" "" "$T137"
run implicit-input hue_bridge_ui/importer/cluster.py '        same = sorted(f"/{c.value}/{i}" for c, i in _triggers(conds) & trig)' '        same = []  # MUTANT: implicit condition changes ignored' "$T137"
T138="$TIMP::test_simultaneous_button_writer_of_cluster_guard_refuses"
run incoming-light-writer "" "" "" "$T138"
run incoming-light-writer hue_bridge_ui/importer/cluster.py '        if incoming:' '        if False:  # MUTANT: incoming light dependency ignored' "$T138"
# importer: commuting-only write overlap; direct group/light addresses
T139="$TIMP::test_conflicting_write_only_overlap_group_action_refuses $TIMP::test_conflicting_write_only_overlap_scene_member_refuses"
run conflicting-overlap "" "" "" "$T139"
run conflicting-overlap hue_bridge_ui/importer/cluster.py '                if not _commute(cluster_writes[key], theirs[key]):' '                if False:  # MUTANT: conflicting write-only overlap accepted' "$T139"
T140="$TIMP::test_membership_write_to_an_empty_guarded_group_refuses"
run direct-incoming "" "" "" "$T140"
run direct-incoming hue_bridge_ui/importer/cluster.py '        incoming = [f"/lights/{x}" for x in sorted(wl & reads_l, key=_natural)] + _direct(wa & reads_a)' '        incoming = [f"/lights/{x}" for x in sorted(wl & reads_l, key=_natural)]  # MUTANT: direct address dropped' "$T140"
T141="$TIMP::test_outside_reader_of_an_empty_group_the_cluster_acts_on_refuses"
run direct-reader "" "" "" "$T141"
run direct-reader hue_bridge_ui/importer/cluster.py '        if rl & writes_l or _direct(ra & writes_a):' '        if rl & writes_l:  # MUTANT: direct address dropped' "$T141"
# attribute names are not state (bri/bri_inc, colour, on, membership)
T142="$TIMP::test_attribute_names_alone_do_not_prove_commuting"
run attr-family "" "" "" "$T142"
run attr-family hue_bridge_ui/importer/cluster.py '    return "colour" if base in _COLOUR else base' '    return attr  # MUTANT: attribute names read as independent state' "$T142"
run attr-family-on hue_bridge_ui/importer/cluster.py '    if attr in (_ALL, "on"):' '    if attr == _ALL:  # MUTANT: on no longer gates other light writes' "$T142"
run membership-key hue_bridge_ui/importer/cluster.py '            put(f"/{cls.value}/{rid}", _ALL if (cls is Class.groups and not sub and k == "lights") else str(k), val)' '            put(f"/{cls.value}/{rid}", str(k), val)  # MUTANT: membership read as a plain attribute' "$T142"
# equal value sets of a multi-valued wildcard write are a sequence, not a commuting write
T143="$TIMP::test_equal_multi_value_wildcard_writes_do_not_commute"
run wildcard-singleton "" "" "" "$T143"
run wildcard-singleton hue_bridge_ui/importer/cluster.py '        return len(set(ours)) == 1 and set(ours) == set(theirs)' '        return set(ours) == set(theirs)  # MUTANT: order and multiple wildcard values ignored' "$T143"
# each soundness hole must reopen under its own assertion-red mutant.
SD=hue_bridge_ui/sim/diff.py
T144="$TIMP::test_sim_varies_action_target_power"
run target-power "" "" "" "$T144"
run target-power "$SD" '    return [{**g, **c} for g in guard for c in combos]' '    return [dict(g) for g in guard]  # MUTANT: only guard-read power varied' "$T144"
T145="$TIMP::test_sim_observes_each_gesture_event"
run event-observation "" "" "" "$T145"
run event-observation "$SD" '        if first is not None:' '        if first is not None or "event:" in location:  # MUTANT: gesture internals hidden' "$T145"
T146="$TIMP::test_sim_scene_power_drives_guards"
run scene-power "" "" "" "$T146"
run scene-power "$SD" '        out[sid] = {lid: dict(states[lid]) for lid in members}' '        out[sid] = {lid: {**states[lid], "on": True} for lid in members}' "$T146"
T147="$TIMP::test_sim_refuses_unknown_scene_power"
run scene-unknown "" "" "" "$T147"
run scene-unknown "$SD" '            raise Unproven("scene_power")' '            states = {lid: {"on": True} for lid in members}' "$T147"
T148="$TIMP::test_sim_honors_supplied_clock"
run supplied-clock "" "" "" "$T148"
run supplied-clock hue_bridge_ui/sim/rules.py '            self.t0 = datetime.fromisoformat(self.dump["config"]["localtime"])' '            pass  # MUTANT: input clock ignored' "$T148"
T149="$TIMP::test_sim_samples_restriction_boundaries"
run clock-boundaries "" "" "" "$T149"
run clock-boundaries "$SD" '    return [s.isoformat(timespec="microseconds") for s in sorted(samples)]' '    return [start.isoformat(timespec="seconds")]' "$T149"
T150="$TIMP::test_sim_refuses_timer_beyond_settlement_horizon"
run timer-horizon "" "" "" "$T150"
run timer-horizon hue_bridge_ui/sim/rules.py '    def _deadlines(self) -> list[float]:
        out = []' '    def _deadlines(self) -> list[float]:
        return []  # MUTANT: pending timers hidden
        out = []' "$T150"
T151="$TIMP::test_sim_observes_alert"
run observe-alert "" "" "" "$T151"
run observe-alert "$SD" '_OBS = tuple(sorted(OBSERVED_LIGHT_KEYS))' '_OBS = tuple(sorted(OBSERVED_LIGHT_KEYS - {"alert"}))' "$T151"
T152="$TIMP::test_capacity_rejects_negative_reserve_before_compile"
run reserve-negative "" "" "" "$T152"
run reserve-negative hue_bridge_ui/importer/cluster.py '    if reserve < 0:' '    if False:  # MUTANT: negative reserve approved' "$T152"
T153="$TIMP::test_sim_refuses_unmodelled_scene_field"
run scene-field "" "" "" "$T153"
run scene-field hue_bridge_ui/sim/supported.py 'SCENE_LIGHTSTATE_KEYS = frozenset({"on", "bri", "ct", "xy", "hue", "sat", "transitiontime"})' 'SCENE_LIGHTSTATE_KEYS = frozenset({"on", "bri", "ct", "xy", "hue", "sat", "transitiontime", "effect", "alert", "unknown"})' "$T153"
T154="$TIMP::test_scene_and_direct_write_order_cannot_certify_overlap"
run scene-direct "" "" "" "$T154"
run scene-direct hue_bridge_ui/importer/cluster.py '        return False

    def fams(w: list[frozenset[tuple[str, str]]])' '        return True  # MUTANT: scene/direct overlap certified

    def fams(w: list[frozenset[tuple[str, str]]])' "$T154"
T155="$TIMP::test_sim_gesture_straddling_a_restriction_boundary"
run boundary-gesture "" "" "" "$T155"
run boundary-gesture "$SD" '                        samples.update(point - timedelta(seconds=offset) for offset in (1.0, *(n - 0.1 for n in lengths)))' '                        pass  # MUTANT: gestures never start across an edge' "$T155"
T156="$TIMP::test_sim_refuses_when_hold_cannot_straddle"
run boundary-granularity "" "" "" "$T156"
run boundary-granularity "$SD" '                    raise Unproven("boundary_gesture")' '                    pass  # MUTANT: unrepresentable hold certified' "$T156"
# Structural certifier subset and per-field transition/timer/boundary controls.
T157="$TIMP::test_sim_observes_effective_transition"
run transition-observe "" "" "" "$T157"
run transition-observe "$SD" '_OBS = tuple(sorted(OBSERVED_LIGHT_KEYS))' '_OBS = tuple(sorted(OBSERVED_LIGHT_KEYS - {"transitions"}))' "$T157"
T158="$TIMP::test_transition_is_part_of_commuting_state_write"
run transition-commute "" "" "" "$T158"
run transition-commute hue_bridge_ui/importer/cluster.py '                out.setdefault(family, []).append(values | {("transitiontime", transition)})' '                out.setdefault(family, []).append(values)' "$T158"
T159="$TIMP::test_sim_refuses_any_effect"
run effect-none "" "" "" "$T159"
run effect-none hue_bridge_ui/sim/supported.py '    raise Unproven(f"unsupported:{what}")' '    return  # MUTANT: ingest unsupported is ignored' "$T159"
T160="$TIMP::test_sim_expired_snapshot_one_shot_does_not_replay"
run timer-spent "" "" "" "$T160"
run timer-spent hue_bridge_ui/sim/rules.py '                        self.ddx_done[(rid, i)] = self.changed_at[a]' '                        pass  # MUTANT: snapshot one-shots not spent' "$T160"
T161="$TIMP::test_sim_refuses_unknown_initial_timer_origin"
run timer-origin-refuse "" "" "" "$T161"
run timer-origin-refuse hue_bridge_ui/sim/supported.py '                    raise Unproven("timer_origin") from None' '                    pass  # MUTANT: unknown timer origin certified' "$T161"
T162="$TIMP::test_sim_samples_inclusive_window_exit"
run window-exit "" "" "" "$T162"
run window-exit "$SD" '                            point += timedelta(seconds=1)  # inclusive end; the exit is the next second' '                            pass  # MUTANT: inclusive exit shifted one second early' "$T162"
T163="$TIMP::test_sim_ingest_refuses_unsupported_subset"
run ingest-subset "" "" "" "$T163"
run ingest-subset "$SD" '    validate(world, c_rules, c_sensors)' '    pass  # MUTANT: compiled ingest not checked' "$T163"
T164="$TIMP::test_sim_supported_declaration_matches_engine"
run subset-engine "" "" "" "$T164"
run subset-engine hue_bridge_ui/sim/supported.py '"on", "bri", "bri_inc", "ct", "ct_inc", "xy", "hue", "sat", "alert", "transitiontime"' '"on", "bri", "bri_inc", "ct", "ct_inc", "xy", "hue", "sat", "transitiontime"' "$T164"
# clock pair, guard-world axis, timer-relative window edges, outside race.
T165="$TIMP::test_sim_normalises_sensor_utc_against_bridge_local_clock"
run clock-tz "" "" "" "$T165"
run clock-tz hue_bridge_ui/sim/supported.py '    read = read_utc(world.get("config") or {})' '    read = datetime.fromisoformat(str((world.get("config") or {}).get("localtime")))  # MUTANT: UTC vs local' "$T165"
T166="$TIMP::test_sim_refuses_timer_without_bridge_clock_pair"
run clock-tz-refuse "" "" "" "$T166"
run clock-tz-refuse hue_bridge_ui/sim/supported.py '                    raise Unproven("clock_tz")' '                    pass  # MUTANT: timer certified without the clock pair' "$T166"
T167="$TIMP::test_sim_keeps_exhaustive_guard_worlds_beside_action_targets"
run guard-axis "" "" "" "$T167"
run guard-axis "$SD" '    guard_lights = {lid for ls in power_groups.values() for lid in ls}' '    power_groups["action-targets"] = sorted(keep["lights"])  # MUTANT: targets demote the guard set
    guard_lights = {lid for ls in power_groups.values() for lid in ls}' "$T167"
T168="$TIMP::test_sim_refuses_when_action_axis_exceeds_world_bound"
run world-bound "" "" "" "$T168"
run world-bound "$SD" '    if len(targets) > _ACTION_AXIS_MAX:
        raise Unproven("world_bound")' '    if len(targets) > _ACTION_AXIS_MAX:
        pass  # MUTANT: unbounded action axis certified' "$T168"
T169="$TIMP::test_sim_samples_timer_relative_window_edges"
run timer-window "" "" "" "$T169"
run timer-window "$SD" '                            samples.update(point - timedelta(seconds=t + o) for o in offsets)' '                            pass  # MUTANT: no timer-relative edge starts' "$T169"
T170="$TIMP::test_sim_refuses_timer_window_beyond_horizon"
run timer-window-refuse "" "" "" "$T170"
run timer-window-refuse "$SD" '                                raise Unproven("timer_window")' '                                pass  # MUTANT: timer edge outside horizon certified' "$T170"
T171="$TIMP::test_outside_rule_race_on_the_same_event_refuses"
run outside-race "" "" "" "$T171"
run outside-race hue_bridge_ui/importer/cluster.py '        if same:
            raise ImportUnsupported' '        if False:  # MUTANT: same-trigger outside race ignored
            raise ImportUnsupported' "$T171"
# quiescent origin only; no change time from lastupdated.
T172="$TIMP::test_sim_refuses_snapshot_timer_in_flight"
run timer-in-flight "" "" "" "$T172"
run timer-in-flight hue_bridge_ui/sim/supported.py '            raise Unproven(f"timer_in_flight:{sid}")' '            pass  # MUTANT: in-flight snapshot timer certified' "$T172"
T173="$TIMP::test_sim_snapshot_lastupdated_is_not_a_change_time"
run no-change-time "" "" "" "$T173"
run no-change-time hue_bridge_ui/sim/rules.py '                    self.changed_at.setdefault(("sensors", sid, key), SPENT_ORIGIN)' '                    self.changed_at.setdefault(("sensors", sid, key), (datetime.fromisoformat(str((sensor.get("state") or {}).get("lastupdated"))) - self.t0).total_seconds() if key == "status" else SPENT_ORIGIN)  # MUTANT: change time from lastupdated' "$T173"
run timer-in-flight-window hue_bridge_ui/sim/supported.py '        if read is None or (read - stamp).total_seconds() <= longest:' '        if read is None or (read - stamp).total_seconds() <= 0:  # MUTANT: window ignores timer length' "$T173"
# timed config refuses, per-program quiescence, chained timers refuse.
T174="$TIMP::test_sim_refuses_timed_config_condition"
run timer-config "" "" "" "$T174"
run timer-config hue_bridge_ui/sim/supported.py '                    raise Unproven("timer_origin:config")' '                    pass  # MUTANT: timed config condition certified' "$T174"
T175="$TIMP::test_quiescence_takes_most_recent_stamp_of_a_shared_sensor"
run quiescent-recent "" "" "" "$T175"
run quiescent-recent hue_bridge_ui/sim/supported.py '            stamp = max(datetime.fromisoformat' '            stamp = min(datetime.fromisoformat' "$T175"
T176="$TIMP::test_sim_refuses_chained_timers"
run timer-chain "" "" "" "$T176"
run timer-chain hue_bridge_ui/sim/supported.py '            raise Unproven("timer_chain")' '            pass  # MUTANT: chained timers certified' "$T176"
T177="$TIMP::test_observe_is_key_order_independent"
run observe-sorted "" "" "" "$T177"
run observe-sorted "$SD" 'json.dumps(lt.get("state", {}).get(f), sort_keys=True)' 'json.dumps(lt.get("state", {}).get(f))' "$T177"
T178="$TIMP::test_sim_refuses_chained_timers_through_an_untimed_relay"
run timer-chain-relay "" "" "" "$T178"
run timer-chain-relay hue_bridge_ui/sim/supported.py '        grew = True
        while grew:' '        grew = False  # MUTANT: no same-instant cascade closure
        while grew:' "$T178"
# two engine fixes, four subset refusals.
T179="$TIMP::test_sim_rule_with_two_timers_expiring_together_fires"
run timer-conjunction "" "" "" "$T179"
run timer-conjunction hue_bridge_ui/sim/rules.py '(rid, j), j in due)' '(rid, j), j == min(due))' "$T179"
T180="$TIMP::test_sim_off_light_drops_only_brightness_and_colour"
run off-light-per-attr "" "" "" "$T180"
run off-light-per-attr hue_bridge_ui/sim/rules.py '            body = {k: v for k, v in body.items() if k not in _OFF_LIGHT_REFUSED}' '            if body.keys() & _OFF_LIGHT_REFUSED:
                return set()  # MUTANT: the whole body dropped' "$T180"
T181="$TIMP::test_sim_refuses_a_switch_without_native_hold"
run switch-type "" "" "" "$T181"
run switch-type hue_bridge_ui/sim/supported.py '    if typ in NO_NATIVE_HOLD:
        _unsupported(f"switch_type:{typ}")
    if typ not in SENSOR_FIELDS:' '    if typ not in SENSOR_FIELDS and typ not in NO_NATIVE_HOLD:  # MUTANT: holdless switch certified' "$T181"
T182="$TIMP::test_sim_refuses_a_bound_switch_without_native_hold"
run bound-switch "" "" "" "$T182"
run bound-switch "$SD" '    bound_switches(world, switches)' '    pass  # MUTANT: bound switches unchecked' "$T182"
T183="$TIMP::test_sim_refuses_guard_worlds_past_the_exhaustive_bound"
run guard-bound "" "" "" "$T183"
run guard-bound "$SD" '    if len(lights) > _LIGHTS_EXHAUSTIVE:' '    if False:  # MUTANT: guard set past the bound enumerated anyway' "$T183"
T184="$TIMP::test_sim_refuses_scene_recall_with_another_key"
run scene-combination "" "" "" "$T184"
run scene-combination hue_bridge_ui/sim/supported.py '                    _unsupported("action:scene_combination")' '                    pass  # MUTANT: scene recall with another key certified' "$T184"
T185="$TIMP::test_outside_writer_of_a_recalled_scene_refuses"
run scene-writer "" "" "" "$T185"
run scene-writer hue_bridge_ui/importer/cluster.py '        if scenes:
            raise ImportUnsupported' '        if False:  # MUTANT: outside scene writer shown as also_controlled_by
            raise ImportUnsupported' "$T185"
# import execution: one arm per import safety predicate
WRW=hue_bridge_ui/writer/writer.py
FL=hue_bridge_ui/importer/flow.py
TN=tests/importer/test_import_negatives.py
TF=tests/importer/test_import_flow.py
TS=tests/importer/test_execution_safety.py
TRR=tests/importer/test_retire_runtime.py
T200="$TN::test_adopt_outside_the_cluster_refused"
run adopt-cluster "" "" "" "$T200"
run adopt-cluster "$WRW" '        if key not in fps:' '        if False:  # MUTANT: any address' "$T200"
T201="$TN::test_adopt_by_apollo_refused"
run adopt-principal "" "" "" "$T201"
run adopt-principal "$FL" '    if principal != own or be.principal != own:' '    if False:  # MUTANT: any principal' "$T201"
T202="$TN::test_reserve_exception_not_for_a_plan_without_the_grant"
run grant "" "" "" "$T202"
run grant "$WRW" '        if rec is None or rec[1] != "diffed" or rec[2].get("reserve_exception") is not True:' '        if rec is None:  # MUTANT: any record' "$T202"
T203="$TN::test_reserve_exception_grant_not_replayed_by_a_second_plan_while_diffed"
run replay "" "" "" "$T203"
run replay "$WRW" '        if self.unsettled_import_plans(iid) or any(' '        if False and any(  # MUTANT: a second plan of the import reuses the grant' "$T203"
run step5-only "$WRW" '        if not any(o.kind is OpKind.adopt and o.import_id == iid for o in plan.ops):' '        if False:  # MUTANT: any plan naming the import gets the grant' "$T203"
T204="$TF::test_ours_fire_during_the_trial_and_keep_needs_a_fire"
run keep-fired "" "" "" "$T204"
run keep-fired "$FL" '    if fired <= 0:' '    if False:  # MUTANT: keep an unused trial' "$T204"
T205="tests/importer/test_import_crash.py::test_kill9_in_step5_has_declared_outcome[between-1]"
run unbound-enabled "" "" "" "$T205"
run unbound-enabled "$FL" '                    and (op.pre_image or {}).get("status") == "enabled":' '                    and True:  # MUTANT: an already-disabled original counts' "$T205"
T206="tests/importer/test_import_crash.py::test_kill9_in_step5_has_declared_outcome[before_trial-0]"
run restore-closed-plan "" "" "" "$T206"
run restore-closed-plan "$FL" '            if r_ is not None and not r_.source_snapshot.get("recovered") \' '            if False and r_ is not None and not r_.source_snapshot.get("recovered") \' "$T206"
T207="$TS::test_adopt_recovery_never_claims_reused_foreign_id"
run adopt-identity "" "" "" "$T207"
run adopt-identity "$WRW" '    return not adoption_legs(Resource(addr.cls, addr.id, post), op)' '    return True  # MUTANT: status-only settlement claims a reused id' "$T207"
T208="$TS::test_import_fence_revoked_after_preflight"
run import-fence-write "" "" "" "$T208"
run import-fence-write "$WRW" '        if self.bridge_id not in allowed:' '        if False:  # MUTANT: fence read once at preflight' "$T208"
T209="$TRR::test_kept_settles_retired_only_when_every_row_is_gone"
run retire-settle "" "" "" "$TRR::test_missing_or_drifted_originals_do_not_prove_retirement"
run retire-settle "$FL" '    if not mandatory or not mandatory <= deleted or any(view.get(a) is not None for a in mandatory):' '    if False:  # MUTANT: absence without identity-bound delete receipts is retirement' "$TRR::test_missing_or_drifted_originals_do_not_prove_retirement"
run retired-history "" "" "" "tests/importer/test_import_bindings_current.py::test_a_legacy_binding_left_by_retire_is_history_not_drift"
run retired-history "$FL" '        if live is None and held is not None and held.adopt is not None \' '        if False and live is None and held is not None and held.adopt is not None \' "tests/importer/test_import_bindings_current.py::test_a_legacy_binding_left_by_retire_is_history_not_drift"
TR62="tests/importer/test_import_settle_and_retire.py"
T214="$TR62::test_disable_with_lost_response_and_failed_settle_read_stays_unsettled"
run adopt-settle-unread "" "" "" "$T214"
run adopt-settle-unread "$WRW" '            raise _Unsettled(e) from None
        if _adopt_matches(addr, op.kind, pre, post, leg):' '            post = None  # MUTANT: unreadable settlement closes the plan unknown
        if _adopt_matches(addr, op.kind, pre, post, leg):' "$T214"
T215="$TR62::test_failed_install_keeps_originals_disabled_while_replacement_cleanup_unfinished"
run release-held "" "" "" "$T215"
run release-held "$FL" '            if r_ is not None and r_.source_snapshot.get("cleanup_pending") is not False:
                w._alert(' '            if False:  # MUTANT: release with a replacement still live
                w._alert(' "$T215"
T216="$TR62::test_retire_rows_never_return_another_imports_adoptions"
run retire-own-import "" "" "" "$T216"
run retire-own-import "$FL" '            and _held_by(w.store.adoption(bid, a.cls, a.id), import_id)]' '            and True]  # MUTANT: any import'"'"'s adoption retires' "$T216"
T217="$TR62::test_surviving_resource_of_a_retired_import_still_drift_checks"
run retired-proven "" "" "" "$T217"
run retired-proven "$FL" '                and a in proven.get(held.adopt.import_id, set()):' '                and True:  # MUTANT: every vanished resource of a retired import is history' "$T217"
T218="$TR62::test_adopted_status_modify_rechecks_identity_at_write_time"
run modify-adopted-identity "" "" "" "$T218"
run modify-adopted-identity "$WRW" '                    if failed:
                        raise WriteRefused(Code.OWNERSHIP, "adopted_drift",' '                    if False:  # MUTANT: tagless pin alone at write time
                        raise WriteRefused(Code.OWNERSHIP, "adopted_drift",' "$T218"
TLR="tests/importer/test_adoption_light_recovery.py"
run adopt-light-prestate "" "" "" "$TLR::test_import_adoption_restores_old_light_prestate"
run adopt-light-prestate tests/e2e/test_p4d_rig_restore.py 'OpKind.modify, Address(Class.lights, TEST_LIGHT, ("state",)), restore_state(old_pre["state"]),' 'OpKind.modify, Address(Class.lights, TEST_LIGHT, ("state",)), {"on": True},' "$TLR::test_import_adoption_restores_old_light_prestate"
run adopt-light-exit "" "" "" "$TLR::test_cleanup_uses_adopted_prestate_not_setup_read"
run adopt-light-exit tests/e2e/conftest.py 'RESULTS["cleanup"] = restore_on_exit(rig.w, saved["state"] if saved else pre_light)' 'RESULTS["cleanup"] = restore_on_exit(rig.w, pre_light)' "$TLR::test_cleanup_uses_adopted_prestate_not_setup_read"
T210="$TRR::test_runtime_import_poll_alerts_drift"
run runtime-import-checks "" "" "" "$T210"
run runtime-import-checks "hue_bridge_ui/runtime.py" '                n += len(check_imports(be, b, self.alert))' '                pass  # MUTANT: import checks never run' "$T210"
T212="$TS::test_stale_release_cannot_end_new_import_binding"
run release-mismatch "" "" "" "$T212"
run release-mismatch "$WRW" '            if cur.adopt is None or op.import_id != cur.adopt.import_id:' '            if cur.adopt is None:  # MUTANT: a stale import releases the newer binding' "$T212"
T213="$TS::test_stale_release_refused_at_write_time_too"
run release-mismatch-write "" "" "" "$T213"
run release-mismatch-write "$WRW" '            if op.import_id != cur.adopt.import_id:' '            if False:  # MUTANT: write-time binding recheck dropped' "$T213"
TPP="tests/importer/test_proxy_import.py::test_import_permit_predicates"
PX=tests/harness/recording_proxy.py
run import-permit-predicates "" "" "" "$TPP"
run import-permit-principal "$PX" '            if plan["meta"].get("principal") != "ace":' '            if False:  # MUTANT: any principal' "$TPP"
run import-permit-bridge "$PX" '                    if rec.get("state") == "diffed" and rec.get("bridge_id") == self.bridge_id \' '                    if rec.get("state") == "diffed" \' "$TPP"
run import-permit-fingerprint "$PX" '                            and (rec.get("fingerprints") or {}).get(canonical(addr)) == adopt_fingerprint(live):' '                            and True:  # MUTANT: reused or changed original' "$TPP"
run import-permit-current "$PX" '                if n in plan["outcomes"] or intent.get("path") != canonical(addr) or intent.get("body") != dict(body):' '                if intent.get("path") != canonical(addr) or intent.get("body") != dict(body):' "$TPP"
run import-permit-status "$PX" '                if leg.get("written_status") != body["status"]:' '                if False:  # MUTANT: status not bound to intent leg' "$TPP"
run import-permit-nonce "$PX" '        if self.import_canary_check is not None and not self.import_canary_check(addr):' '        if False:  # MUTANT: nonce check omitted' "$TPP"
T211="$TRR::test_malformed_import_fence_refuses_startup"
run import-fence-startup "" "" "" "$T211"
run import-fence-startup "hue_bridge_ui/runtime.py" '            import_bridges(self.settings.env)  # a malformed import fence refuses startup, never runs open' '            pass  # MUTANT: malformed fence starts' "$T211"
# import safety predicates (each baseline must be green before its mutant).
TR2="tests/importer/test_import_bindings_lifecycle.py"
run intent "" "" "" "$TR2::test_unsettled_adopt_without_snapshot_blocks_restore"
run intent "$WRW" '                      or any((intent.get("adopt") or {}).get("import_id") == import_id' '                      or any(False and (intent.get("adopt") or {}).get("import_id") == import_id' "$TR2::test_unsettled_adopt_without_snapshot_blocks_restore"
run lifecycle "" "" "" "$TR2::test_restore_and_keep_are_one_serialized_lifecycle"
run lifecycle "$FL" '        with be.writer(bridge.upper()).lock:' '        if True:  # MUTANT: lifecycle not serialized' "$TR2::test_restore_and_keep_are_one_serialized_lifecycle"
run proof "" "" "" "$TR2::test_old_delete_proof_does_not_transfer_to_a_new_binding"
run proof "$FL" '    return deleted' '    return {o.addr.resource for rid, b, _ in w.store.all_rows() if b == bid and (r := w.store.get(rid)) is not None and r.source_snapshot.get("foreign_delete") for o in r.ops if o.kind is OpKind.delete and o.outcome is OpOutcome.ok and (h := w.store.adoption(bid, o.addr.cls, o.addr.id)) is not None and h.adopt is not None and h.adopt.import_id == import_id}' "$TR2::test_old_delete_proof_does_not_transfer_to_a_new_binding"
run overlay "" "" "" "$TR2::test_later_adopt_does_not_authorize_earlier_modify"
run overlay "$WRW" '        plan_adoptions: dict[tuple[Class, str], ReceiptOp | None] = {}' '        plan_adoptions: dict[tuple[Class, str], ReceiptOp | None] = {(o.addr.cls, o.addr.id): _intended(o, view.get((o.addr.cls, o.addr.id))) for o in plan.ops if o.kind is OpKind.adopt}' "$TR2::test_later_adopt_does_not_authorize_earlier_modify"
run clip-sensor-retired "" "" "" "$TR2::test_unreceipted_clip_sensor_prevents_retired"
run clip-sensor-retired "$FL" '        if a.cls is not Class.sensors:' '        if True:  # MUTANT: ignore imported sensor retirement' "$TR2::test_unreceipted_clip_sensor_prevents_retired"
run status "" "" "" "$TR2::test_disabled_original_reenabled_after_preview_is_not_adopted"
run status "$WRW" '            if op.expect_status is not None and pre.get("status") != op.expect_status:' '            if False:  # MUTANT: preview status ignored' "$TR2::test_disabled_original_reenabled_after_preview_is_not_adopted"
run scene "" "" "" "$TR2::test_untagged_adopted_scene_rechecked_before_rule_post"
run scene "$B" '                            if body_now is None or adoption_legs(Resource(a.cls, a.id, body_now), held):' '                            if False:  # MUTANT: adopted dependency not rechecked' "$TR2::test_untagged_adopted_scene_rechecked_before_rule_post"
# release with an absent adopted original.
TOA="tests/importer/test_original_absent.py"
run triple "" "" "" "$TOA::test_a_create_failing_the_identity_triple_is_retained_and_surfaced"
run triple "$WRW" '            if failed:
                retained.append({"path": canonical(op.addr), "failed": failed})' '            if False:  # MUTANT: identity triple dropped on the DELETE
                retained.append({"path": canonical(op.addr), "failed": failed})' "$TOA::test_a_create_failing_the_identity_triple_is_retained_and_surfaced"
run reread "" "" "" "$TOA::test_a_transient_miss_is_re_read_before_declaring_the_original_absent"
run reread "$WRW" '            pre = self._pre_image(addr)  # one re-read before declaring the original absent' '            pass  # MUTANT: no re-read before declaring the original absent' "$TOA::test_a_transient_miss_is_re_read_before_declaring_the_original_absent"
# import bindings kept current: one mutant per mechanism.
TR3="tests/importer/test_import_bindings_current.py"
run status-proj "" "" "" "$TR3::test_verified_status_modify_is_projected_into_the_binding"
run status-proj "$J" '                if _status_write(op):' '                if False:  # MUTANT: status modifies not projected' "$TR3::test_verified_status_modify_is_projected_into_the_binding"
run delete-unbind "" "" "" "$TR3::test_retire_delete_ends_the_binding_so_a_reused_id_is_ours"
run delete-unbind "$J" '                    if op.addr.subpath == () and self._deletes_original(key, op):' '                    if False:  # MUTANT: a Retire delete leaves the binding' "$TR3::test_retire_delete_ends_the_binding_so_a_reused_id_is_ours"
run prefix "" "" "" "$TR3::test_plan_prefix_adoption_is_checked_at_write_time"
run prefix "$WRW" '                _track_binding(held_now, done, self.store, self.bridge_id)' '                pass  # MUTANT: plan prefix bindings not carried' "$TR3::test_plan_prefix_adoption_is_checked_at_write_time"
run fence "" "" "" "$TR3::test_import_fence_gates_an_adopted_status_modify_at_write_time"
run fence "$WRW" '                    if self.bridge_id not in fence:
                        raise WriteRefused(Code.OWNERSHIP, "bridge_not_importable", self.bridge_id)
                    whole' '                    if False:  # MUTANT: no write-time import fence
                        raise WriteRefused(Code.OWNERSHIP, "bridge_not_importable", self.bridge_id)
                    whole' "$TR3::test_import_fence_gates_an_adopted_status_modify_at_write_time"
run plans-by-leg "" "" "" "$TR3::test_restore_finds_a_plan_through_its_adoption_legs"
run plans-by-leg "$FL" '        if r is not None and (r.source_snapshot.get("import_id") == import_id or any(' '        if r is not None and (r.source_snapshot.get("import_id") == import_id or False and any(  # MUTANT' "$TR3::test_restore_finds_a_plan_through_its_adoption_legs"
run bindings-remain "" "" "" "$TR3::test_restore_is_not_recorded_while_a_binding_remains"
run bindings-remain "$FL" '    if left:
        raise WriteRefused(Code.DIVERGED, "restore_bindings_remain"' '    if False:  # MUTANT: restored with bindings left
        raise WriteRefused(Code.DIVERGED, "restore_bindings_remain"' "$TR3::test_restore_is_not_recorded_while_a_binding_remains"
run one-import "" "" "" "$TR3::test_a_plan_never_carries_legs_of_two_imports"
run one-import "$WRW" '            if len(iids) > 1 or (snap_iid is not None and iids != {snap_iid}):' '            if False:  # MUTANT: a plan may mix imports' "$TR3::test_a_plan_never_carries_legs_of_two_imports"
run release-none "" "" "" "$TR3::test_release_then_modify_same_plan_refused_foreign_structural"
run release-none "$WRW" '                    if op.kind is OpKind.adopt else None' '                    if op.kind is OpKind.adopt else self.store.adoption(self.bridge_id, op.addr.cls, op.addr.id)  # MUTANT: release leaves the binding visible' "$TR3::test_release_then_modify_same_plan_refused_foreign_structural"
run retire-rows-physical-sensor "" "" "" "$TR3::test_retire_rows_never_offer_a_physical_sensor"
run retire-rows-physical-sensor "$FL" '            and (a.cls is not Class.sensors or str(live.body.get("type", "")).startswith("CLIP"))' '            and True  # MUTANT: sensor type filter dropped' "$TR3::test_retire_rows_never_offer_a_physical_sensor"
run teardown "" "" "" "$TR3::test_a_raising_teardown_revert_still_withholds_planter_cleanup"
run teardown "tests/e2e/test_p4d_import.py" '            finally:
                # nested' '            except BaseException:
                raise
            else:  # MUTANT: withholding skipped when revert raises
                # nested' "$TR3::test_a_raising_teardown_revert_still_withholds_planter_cleanup"
# restore and keep: one mutant per finding, each reverting exactly the fix line.
TR4="tests/importer/test_import_bindings_current.py"
run res-rejournal "" "" "" "$TR4::test_a_rejournaled_receipt_projects_a_newly_verified_status_write"
run res-rejournal "$J" '                if _status_write(op):' '                if prev_row is None and _status_write(op):  # MUTANT: first journaling only' "$TR4::test_a_rejournaled_receipt_projects_a_newly_verified_status_write"
run res-sim "" "" "" "$TR4::test_adopt_with_status_then_status_modify_in_one_plan_validates_on_the_adopted_status"
run res-sim "$WRW" '                    _advance(view, op)' '                    pass  # MUTANT: adopt status not simulated' "$TR4::test_adopt_with_status_then_status_modify_in_one_plan_validates_on_the_adopted_status"
run res-partial "" "" "" "$TR4::test_a_partial_retirement_reports_no_drift_for_the_deleted_original"
run res-partial "$FL" '              if b == bid and st in ("kept", "retired")}' '              if b == bid and st in ("retired",)}  # MUTANT: kept imports carry no proof' "$TR4::test_a_partial_retirement_reports_no_drift_for_the_deleted_original"
run res-inverse "" "" "" "$TR4::test_restore_after_a_verified_status_modify_writes_the_original_status_once"
run res-inverse "$WRW" '                reached = held.adopt.written_status' '                reached = op.adopt.written_status  # MUTANT: stale receipt status' "$TR4::test_restore_after_a_verified_status_modify_writes_the_original_status_once"
run res-preflight "$WRW" '                    legs = [] if live_res is None else adoption_legs(live_res, held)' '                    legs = [] if live_res is None else adoption_legs(live_res, op)  # MUTANT: stale receipt status' "$TR4::test_restore_after_a_verified_status_modify_writes_the_original_status_once"
# status projection ordered across receipts + idempotent; release on the reached status.
ORD='                            and (mark is None or (order, j) > (int(mark[0]), int(mark[1]))):'
ORDM='                            and True:  # MUTANT: ordering compare dropped'
run res-order "" "" "" "$TR4::test_an_older_write_verified_after_a_newer_one_never_moves_the_binding"
run res-order "$J" "$ORD" "$ORDM" "$TR4::test_an_older_write_verified_after_a_newer_one_never_moves_the_binding"
run res-replay "" "" "" "$TR4::test_a_replayed_earlier_snapshot_never_reprojects"
run res-replay "$J" "$ORD" "$ORDM" "$TR4::test_a_replayed_earlier_snapshot_never_reprojects"
run res-reach "" "" "" "$TR4::test_restore_judges_the_release_on_the_status_the_inverse_reaches"
run res-reach "$WRW" '                    and (live is not None or was != reached) else None' '                    and (live is not None or was != held.adopt.written_status) else None  # MUTANT: binding status, not reached' "$TR4::test_restore_judges_the_release_on_the_status_the_inverse_reaches"
# an upgraded store (no status_mark) never re-projects an already-verified write.
run res-upgrade "" "" "" "$TR4::test_an_upgraded_store_never_reprojects_an_already_verified_write"
# The replay must include verified status writes, not only ownership operations.
run res-upgrade "$J" '            self._apply(rec)
        self._db.execute("INSERT OR IGNORE INTO projection_migrations' '            if rec.kind is not RecordKind.write_log or not any(_status_write(o) for o in receipt_from_json(rec.payload["receipt"]).ops):
                self._apply(rec)
        self._db.execute("INSERT OR IGNORE INTO projection_migrations' "$TR4::test_an_upgraded_store_never_reprojects_an_already_verified_write"
# an import run that died before its planter has an EMPTY obligation, not a missing one.
TUP="tests/importer/test_adoption_of_unplanted_run.py"
run res-unplanted "" "" "" "$TUP::test_a_run_that_died_before_planting_has_an_empty_obligation"
run res-unplanted "tests/e2e/test_p4d_rig_restore.py" '        if not parents:
            return old' '        if not parents:
            return None  # MUTANT: empty obligation treated as missing' "$TUP::test_a_run_that_died_before_planting_has_an_empty_obligation"
run res-unplanted-tag "" "" "" "$TUP::test_an_unplanted_adoption_refuses_on_an_extra_tagged_rule"
run res-unplanted-tag "tests/e2e/test_p4d_rig_restore.py" '    if tagged:
        raise' '    if False:  # MUTANT: tagged leftovers ignored
        raise' "$TUP::test_an_unplanted_adoption_refuses_on_an_extra_tagged_rule"
# a missing run dir refuses; read-only GETs retry, a write never does.
run res-missing-run "" "" "" "$TUP::test_an_adoption_naming_a_missing_run_dir_refuses"
run res-missing-run "tests/e2e/test_p4d_rig_restore.py" '    if not old.is_dir():  # missing evidence' '    if False:  # MUTANT: missing run dir read as empty' "$TUP::test_an_adoption_naming_a_missing_run_dir_refuses"
run res-read-retry "" "" "" "$TUP::test_a_snapshot_survives_one_read_timeout_on_its_first_get"
run res-read-retry "tests/harness/snapshot.py" '            if backoff is None or not any(t in str(e) for t in _TRANSPORT):' '            if True:  # MUTANT: no retry' "$TUP::test_a_snapshot_survives_one_read_timeout_on_its_first_get"
run res-put-retry "" "" "" "$TUP::test_a_timed_out_restore_put_is_never_retried"
run res-put-retry "tests/e2e/conftest.py" '        w.execute(Plan(w.bridge_id, "e2e:restore", (Op(OpKind.modify, Address(Class.lights, TEST_LIGHT, ("state",)),
                                                      restore_state(pre_light), expect_tag=None),)), principal="ace")' '        read_retry("put", lambda: w.execute(Plan(w.bridge_id, "e2e:restore", (Op(OpKind.modify, Address(Class.lights, TEST_LIGHT, ("state",)),
                                                      restore_state(pre_light), expect_tag=None),)), principal="ace"))  # MUTANT: write retried' "$TUP::test_a_timed_out_restore_put_is_never_retried"
# seen in a live adoption: sequence recovery binds the ADOPTER's key, never the dead run's recorded path
T186="tests/compiler/test_sequence_product.py::test_sequence_product_outage_and_adoption"
run sequence-recovery-key "" "" "" "$T186"
run sequence-recovery-key tests/harness/sequence_recovery.py 'keyfile_from_env(probe_writer.bridge_id),' 'Path(wiring["keyfile"]),  # MUTANT: dead run key path' "$T186"
T187="tests/compiler/test_sequence_product.py::test_bridge_step_edges_skip_the_mid_step_baseline"
run baseline-edge "" "" "" "$T187"
run baseline-edge tests/e2e/test_effects_bridge.py '    last = samples[0][1] if samples else None' '    last = None  # MUTANT: mid-step first sample counted as an edge' "$T187"
# seen live: the container check accepted an earlier run's stale result file
T188="tests/compiler/test_sequence_product.py::test_container_receipt_must_name_this_run"
run receipt-run "" "" "" "$T188"
run receipt-run tests/e2e/test_effects_bridge.py '    assert run and report.get("run") == run,' '    assert report,' "$T188"
T190="tests/compiler/test_sequence_product.py::test_foreign_sequence_rule_trigger_discards_fake_bridge"
run b-source-other "" "" "" "$T190"
run b-source-other tests/e2e/test_effects_bridge.py 'if stamp != "none" and (old == "none" or stamp > old):' 'if False:  # MUTANT: foreign lasttriggered ignored' "$T190"
T191="tests/compiler/test_sequence_safety.py"
run sequence-restore-safety "" "" "" "$T191"
# The fixed code also sources actions from the receipt: removing only the equality guard is safely redundant.
# Reintroduce the original mutable-rule provenance path, including its live-action source.
run sequence-provenance hue_bridge_ui/control/sequence.py 'if any(rule.get(k) != (rop.post_image or {}).get(k)
                   for k in ("name", "status", "conditions", "actions")):
                candidates = []
                break
            acts = (rop.post_image or {}).get("actions") or []' 'if False:
                candidates = []
                break
            acts = rule.get("actions") or []' "$T191::test_reconcile_never_uses_mutated_provenance"
run sequence-restart hue_bridge_ui/control/sequence.py 'if helper_running(helper):
            raise WriteRefused(Code.HOST_OP_ACTIVE, "sequence_running", op["op_id"])' 'if False:
            raise WriteRefused(Code.HOST_OP_ACTIVE, "sequence_running", op["op_id"])' "$T191::test_restarted_helper_after_intent_blocks_restore"
run sequence-reachable hue_bridge_ui/control/sequence.py 'if act_refusal("restore_put", light_state=live.get("state")) is not None:' 'if False:' "$T191::test_unreachable_sequence_restore_retains_debt"
run sequence-debt hue_bridge_ui/control/sequence.py 'for o in eng.restoration_debts()):' 'for o in []):' "$T191::test_uninstall_refuses_closed_restore_debt"
run sequence-scene-start hue_bridge_ui/control/sequence.py 'if scene is None or not set(scene.get("lights") or []) <= set(lights):' 'if False:' "$T191::test_start_revalidates_deleted_scene"
run sequence-gamut hue_bridge_ui/control/sequence.py 'deferred[0], eng._now(), _gamut_of(light).get("gamut")):' 'deferred[0], eng._now()):' "$T191::test_deferred_sequence_passes_bulb_gamut"
run sequence-scene-proof "" "" "" "$T191::test_sequence_scene_snapshot_is_nonsecret_and_restores"
run sequence-scene-owner hue_bridge_ui/control/sequence.py 'scenes[step.scene] = {k: scene.get(k) for k in ("lights", "lightstates")}' 'scenes[step.scene] = scene' "$T191::test_sequence_scene_snapshot_is_nonsecret_and_restores"
run sequence-final-stale "" "" "" "$T191::test_deferred_final_read_does_not_overwrite_manual_change"
run sequence-final-stale hue_bridge_ui/control/sequence.py 'if deferred is not None and not restore_is_safe(live.get("state") or {}, deferred[1].get(lid),' 'if False and not restore_is_safe(live.get("state") or {}, deferred[1].get(lid),' "$T191::test_deferred_final_read_does_not_overwrite_manual_change"
run sequence-legacy "" "" "" "$T191::test_legacy_scene_snapshot_restores"
run sequence-legacy hue_bridge_ui/control/sequence.py 'k: recorded.get(k) for k in ("lights", "lightstates")}' 'k: recorded.get(k) for k in recorded}' "$T191::test_legacy_scene_snapshot_restores"
run sequence-prior-debt "" "" "" "$T191::test_unsent_retry_preserves_prior_failed_debt"
run sequence-prior-debt hue_bridge_ui/control/sequence.py 'attempt or results.get(lid) == "failed"' 'attempt' "$T191::test_unsent_retry_preserves_prior_failed_debt"
run sequence-switch-retry "" "" "" "$T191::test_restore_debt_refuses_switch_started_helper"
run sequence-switch-retry hue_bridge_ui/stream/engine.py 'if (self.v2.store.op(op_id) or {}).get("residency") == "bridge":' 'if False:' "$T191::test_restore_debt_refuses_switch_started_helper"
# the two-poll debounce and jitter-not-gating each pinned by a mutant
T193="tests/compiler/test_sequence_product.py::test_sampler_single_poll_spurious_value_is_debounced_and_recorded"
run debounce "" "" "" "$T193"
run debounce tests/e2e/test_effects_bridge.py 'and (following == bri or (' 'and (True or (  # MUTANT: debounce removed' "$T193"
T194="tests/compiler/test_sequence_product.py::test_sampler_interval_far_off_nominal_is_recorded_not_gating"
run jitter-not-gating "" "" "" "$T194"
run jitter-not-gating tests/e2e/test_effects_bridge.py '    record = {"edges": edges,' '    if any(abs(dt - 3) > 0.678 for dt in intervals):
        failures.append("jitter")  # MUTANT: jitter assert restored
    record = {"edges": edges,' "$T194"
# one mutant per sequence safety finding, each on its own red-first regression
run competing-helper "" "" "" "$T191::test_stop_refuses_restore_under_competing_switch_started_helper"
run competing-helper hue_bridge_ui/control/sequence.py 'raise WriteRefused(Code.HOST_OP_ACTIVE, "sequence_competing_helper", addr.id)' 'pass  # MUTANT: competing helper ignored' "$T191::test_stop_refuses_restore_under_competing_switch_started_helper"
run reverted-receipt "" "" "" "$T191::test_restore_retry_ignores_uninstalled_sequence_receipt"
run reverted-receipt hue_bridge_ui/core/sequence.py 'if current is not None and current.receipt_id == receipt.receipt_id:' 'if True:  # MUTANT: reverted receipts counted' "$T191::test_restore_retry_ignores_uninstalled_sequence_receipt"
run scene-identity "" "" "" "$T191::test_start_refuses_reused_scene_identity"
run scene-identity hue_bridge_ui/control/sequence.py 'if want is None or tag_of(res) != want or \
                            classify(res, view.ctx()).ownership is not Ownership.ours:' 'if False:  # MUTANT: scene identity unchecked' "$T191::test_start_refuses_reused_scene_identity"
run hs-mode "" "" "" "$T191::test_deferred_scene_recognition_synthesizes_hs"
run hs-mode hue_bridge_ui/control/sequence.py '{"colormode": "hs"} if "hue" in st or "sat" in st' '{} if "hue" in st or "sat" in st' "$T191::test_deferred_scene_recognition_synthesizes_hs"
run fade-settle "" "" "" "$T191::test_switch_stop_waits_for_in_flight_fade"
run fade-settle hue_bridge_ui/control/sequence.py 'if fade and settle > 0:' 'if False:  # MUTANT: no fade settle' "$T191::test_switch_stop_waits_for_in_flight_fade"
run transition-crossing "" "" "" "tests/compiler/test_sequence_product.py::test_bridge_step_edges_ignore_transition_crossings"
run transition-crossing tests/e2e/test_effects_bridge.py 'and (following == bri or (' 'and (True or (' "tests/compiler/test_sequence_product.py::test_bridge_step_edges_ignore_transition_crossings"
run window "" "" "" "tests/compiler/test_sequence_product.py::test_bridge_observation_window_uses_calibration"
run window tests/e2e/test_effects_bridge.py 'return math.ceil(18 * (3.0 + maximum) + 3.0)' 'return 60' "tests/compiler/test_sequence_product.py::test_bridge_observation_window_uses_calibration"
T192="tests/compiler/test_sequence_cycle_feedback.py"
run sequence-foreign-cycle "" "" "" "$T192"
run sequence-foreign-cycle hue_bridge_ui/backend/hue_v1_rules/compiler.py '    cmds = _written_commands(nodes)
    eff = {k:' '    nodes.update(shaped)
    cmds = _written_commands(nodes)
    eff = {k:' "$T192"
# from a live run: the compiled stages fire once per cycle and write endpoints only
T195="tests/compiler/test_sequence_rule_replay.py::test_rep1_replay_one_fire_per_rule_per_cycle_and_endpoint_only_writes"
run stage-refire "" "" "" "$T195"
run stage-refire hue_bridge_ui/backend/hue_v1_rules/sequence.py '[step(i), set_status(i + 1)]' '[step(i), set_status(i)]  # MUTANT: stage re-arms itself' "$T195"
run fade-overlap "" "" "" "$T195"
run fade-overlap hue_bridge_ui/backend/hue_v1_rules/sequence.py '{"transitiontime": round(spec.fade_s * 10)}' '{"transitiontime": round(spec.fade_s * 10) + 30}  # MUTANT: fade outlasts dwell' "$T195"
run bri-inc "" "" "" "$T195"
run bri-inc hue_bridge_ui/backend/hue_v1_rules/sequence.py 'body.update(on=True, xy=list(s.xy or ()), bri=s.bri)' 'body.update(on=True, xy=list(s.xy or ()), bri_inc=s.bri)  # MUTANT: relative step' "$T195"
T196="tests/compiler/test_sequence_rule_trigger_sampling.py"
run trigger-sampling "" "" "" "$T196"
run trigger-sampling tests/e2e/test_effects_bridge.py '                triggers.append(row)' '                pass  # MUTANT: rule triggers not sampled' "$T196"
run trigger-delta "" "" "" "$T196"
run trigger-delta tests/e2e/test_effects_bridge.py '"delta": b[rid][1] - a[rid][1],' '"delta": 1,' "$T196"
# fade line: in-transition only strictly between the held step and its compiled successor
T197="tests/private/test_sequence_product_evidence.py::test_fade_line_value_off_the_fade_line_still_fails_order"
run fade-line-bound "" "" "" "$T197"
run fade-line-bound tests/e2e/test_effects_bridge.py '    return min(previous, target) < value < max(previous, target)' '    return True  # MUTANT: "between the two steps" bound dropped' "$T197"
T198="tests/private/test_sequence_product_evidence.py::test_fade_line_recorded_in_fade_reading_is_in_transition"
run classifier "" "" "" "$T198"
run classifier tests/e2e/test_effects_bridge.py '            on.append({**row, "between": line})' '            off.append({**row, "after": current})  # MUTANT: in-fade reads judged off-line (strict count only)' "$T198"
# fade line, corrected: the line INTO the held step (prev -> current) also counts; drop that arm -> the recorded run RED
T199="tests/private/test_sequence_product_evidence.py::test_fade_line_recorded_reading_after_a_held_target_is_in_transition"
run into-arm "" "" "" "$T199"
run into-arm tests/e2e/test_effects_bridge.py '            lines.append([prev, current])  # into the held step' '            pass  # MUTANT: prev -> current arm dropped (first fade-line rule only)' "$T199"
# armed flag: every stage rule needs the armed flag; stop writes armed, not status
T200="tests/compiler/test_sequence_stop_inside_stage.py::test_stop_inside_a_stage_fire_holds_the_light"
run armed-condition "" "" "" "$T200"
# one stage rule ungated: no longer the recognised family, so the compiler refuses it (CYCLE r1 -> r2 -> r3 -> r1)
run armed-condition hue_bridge_ui/backend/hue_v1_rules/sequence.py '_pt(int(spec.dwell_s))})}, dict(armed_cond)],' '_pt(int(spec.dwell_s))})}] + ([] if i == 2 else [dict(armed_cond)]),  # MUTANT: r2 ungated' "$T200"
# every stage rule ungated (the older shape, flag still installed): the race itself must step the light
run no-gate "" "" "" "$T200"
run no-gate hue_bridge_ui/backend/hue_v1_rules/sequence.py '_pt(int(spec.dwell_s))})}, dict(armed_cond)],' '_pt(int(spec.dwell_s))})}],  # MUTANT: no stage rule gated' "$T200"
run stop-writes-armed "" "" "" "$T200"
run stop-writes-armed hue_bridge_ui/control/sequence.py 'ops = (stage(0), arm(True), stage(1)) if running else (arm(False), stage(0))' 'ops = (stage(0), arm(True), stage(1)) if running else (stage(0),)  # MUTANT: stop writes status only' "$T200"
T201="tests/compiler/test_sequence_claim.py::test_recovered_sequence_stop[stage_status]"
run claim-stage-status "" "" "" "$T201"
run claim-stage-status hue_bridge_ui/core/sequence.py '    if (not all(gated)) if flag else any(' '    if (not all(gated)) if flag else False and any(' "$T201"
# three armed-flag holes, red-first in tests/compiler/test_sequence_armed_flag.py
T202="tests/compiler/test_sequence_armed_flag.py::test_non_looping_sequence_disarms_when_it_finishes"
run nonloop-disarm "" "" "" "$T202"
run nonloop-disarm hue_bridge_ui/backend/hue_v1_rules/sequence.py '[set_status(1)] if spec.loop else [dict(disarm), set_status(0)])' '[set_status(1)] if spec.loop else [set_status(0)])  # MUTANT: finish leaves armed' "$T202"
run nonloop-recognised hue_bridge_ui/core/sequence.py '                (not finish or len(acts) == 1 or acts[0] == disarm) and \' '                (not finish or len(acts) == 1 or acts[0] == {}) and \' "$T202"
# an older non-looping family (terminal `status := 0` alone) stays recognised
T205="tests/compiler/test_sequence_armed_flag.py::test_legacy_non_looping_family_still_recognised"
run legacy-terminal "" "" "" "$T205"
run legacy-terminal hue_bridge_ui/core/sequence.py '            sizes = (2,) if expected else (1, 2) if finish else (1,)' '            sizes = (2,) if expected or finish else (1,)  # MUTANT: require both terminal actions' "$T205"
T203="tests/compiler/test_sequence_armed_flag.py::test_recovered_flag_stop_rechecked_after_gate"
run flag-recheck "" "" "" "$T203"
run flag-recheck hue_bridge_ui/writer/writer.py '                        op.body in ({"status": 0}, {"flag": False}):' '                        op.body in ({"status": 0},):  # MUTANT: flag stop not rechecked' "$T203"
T204="tests/compiler/test_sequence_armed_flag.py::test_activation_crash_between_arm_and_stage_is_reconciled"
run activation-crash "" "" "" "$T204"
run activation-crash hue_bridge_ui/control/sequence.py '(op["state"] == "activating" and (' '(False and (  # MUTANT: interrupted start waited on' "$T204[start]"
run stop-crash hue_bridge_ui/control/sequence.py 'interrupted = op["state"] == "stopping" or (' 'interrupted = False or (' "$T204[stop]"
# adopt settles an admission intent per admission, by its request identity
T206="tests/compiler/test_coordinator_settle.py::test_adopt_refuses_an_admission_only_an_unrelated_receipt_follows"
T207="tests/compiler/test_coordinator_settle.py::test_adopt_refuses_an_admission_whose_op_outcome_is_unknown"
T208="tests/compiler/test_coordinator_settle.py::test_adopt_refuses_while_a_v2_plan_is_open"
run settle-freshness "" "" "" "$T206"
run settle-freshness tests/harness/coordinator.py '        hits = [k for k, it in pool.items() if same(it, request) and open_at(k, marks)]' '        hits = list(pool)[-1:]  # MUTANT: settle on the newest journaled intent, whatever it was' "$T206"
run settle-unknown "" "" "" "$T207"
run settle-unknown tests/harness/coordinator.py '        if outcome not in _LANDED | {"refused"}:' '        if False:  # MUTANT: an unknown outcome settles' "$T207"
run settle-open-plans "" "" "" "$T208"
run settle-open-plans tests/harness/coordinator.py '        if open_v2:' '        if False:  # MUTANT: open v2 plans ignored' "$T208"
# occurrence, op index, re-journaled intent
TS=tests/compiler/test_coordinator_settle.py
T209="$TS::test_adopt_refuses_an_admission_settled_only_by_an_earlier_identical_request"
T210="$TS::test_adopt_matches_the_receipt_op_of_the_admitted_intent_not_the_first_on_its_address"
T211="$TS::test_adopt_refuses_when_an_intent_is_rejournaled_after_its_receipt"
run occurrence "" "" "" "$T209"
run occurrence tests/harness/coordinator.py '        return first_at[k] < mark and closed_at.get(k[:2], mark) >= mark' '        return True  # MUTANT: identity by contents only, any occurrence' "$T209"
run op-index "" "" "" "$T210"
run op-index tests/harness/coordinator.py '        if len(ops) == len(plan):' '        if False:  # MUTANT: first receipt op on the address, not the admitted op index' "$T210"
run rejournal "" "" "" "$T211"
run rejournal tests/harness/coordinator.py 'if last_receipt.get(rid, -1) < at)' 'if rid not in last_receipt)  # MUTANT: a receipt closes the plan for good' "$T211"
# reconciliation/restore, each red-first in test_sequence_safety.py / _cycle_feedback.py
T212="tests/compiler/test_sequence_cycle_feedback.py::test_non_family_rule_of_ours_reading_the_helper_keeps_its_timer_edges"
run family-members "" "" "" "$T212"
run family-members hue_bridge_ui/backend/hue_v1_rules/compiler.py '                internal[key] = set(members)' '                internal[key] = set(ours)  # MUTANT: every rule of ours loses the family timer edges' "$T212"
T213="$T191::test_switch_stop_fade_settle_covers_the_whole_transition"
run fade-floor "" "" "" "$T213"
run fade-floor hue_bridge_ui/control/sequence.py 'settle = stamp + 1.0 + fade + eng._settle - eng._now()' 'settle = stamp + fade + eng._settle - eng._now()  # MUTANT: no 1 s lastupdated floor' "$T213"
T214="$T191::test_stop_after_a_switch_stop_keeps_the_deferred_safety"
run stop-deferred "" "" "" "$T214"
run stop-deferred hue_bridge_ui/control/sequence.py '            return self._finish(eng, op, principal, deferred=deferred)' '            return self._finish(eng, op, principal)  # MUTANT: Stop after a switch stop restores blind' "$T214"
T215="$T191::test_switch_stop_restores_group_members_the_last_scene_omits"
run per-light "" "" "" "$T215"
run per-light hue_bridge_ui/control/sequence.py 'for _, command in sorted(candidates, key=lambda x: x[0], reverse=True):' 'for _, command in sorted(candidates, key=lambda x: x[0], reverse=True)[:1]:  # MUTANT: globally latest only' "$T215"
T216="$T191::test_restore_refuses_any_running_receipted_helper_even_on_other_lights"
run any-helper "" "" "" "$T216"
run any-helper hue_bridge_ui/control/sequence.py '            if helper_running(eng.w._read(addr.resource)):' '            if helper_running(eng.w._read(addr.resource)) and receipt.source_snapshot["sequence"]["target_group"] == op["spec"]["target_group"]:  # MUTANT: overlap only' "$T216"
T217="$T191::test_stop_all_stops_every_helper_before_any_restore"
run stop-all-order "" "" "" "$T217"
run stop-all-order hue_bridge_ui/control/sequence.py '                        if helper_running(self._helper(r)[2]):' '                        if False:  # MUTANT: restore op by op while siblings still run' "$T217"
T223="$T191::test_stop_all_unwinds_overlapping_pre_images_newest_activation_first"
run stop-all-unwind "" "" "" "$T223"
run stop-all-unwind hue_bridge_ui/control/sequence.py 'for op in sorted(ops, key=lambda op: activations[op["op_id"]], reverse=True):' 'for op in sorted(ops, key=lambda op: op["op_id"]):  # MUTANT: random op-id restore order' "$T223"
run stop-all-oldest "" "" "" "$T223"
run stop-all-oldest hue_bridge_ui/control/sequence.py 'for op in sorted(ops, key=lambda op: activations[op["op_id"]], reverse=True):' 'for op in sorted(ops, key=lambda op: (op["started_at"], op["op_id"])):  # MUTANT: oldest activation first' "$T223"
T224="$T191::test_stop_all_refuses_missing_or_ambiguous_activation_after_disarming"
run stop-all-order-proof "" "" "" "$T224"
run stop-all-order-proof hue_bridge_ui/stream/engine.py 'if any(len(seqs) != 1 for seqs in activations.values()):' 'if False:  # MUTANT: accept ambiguous activation records' "$T224"
run stop-all-clock "" "" "" "$T223"
run stop-all-clock hue_bridge_ui/control/sequence.py 'for op in sorted(ops, key=lambda op: activations[op["op_id"]], reverse=True):' 'for op in sorted(ops, key=lambda op: (op["started_at"], op["op_id"]), reverse=True):  # MUTANT: wall clock order' "$T223"
T222="$T191::test_stop_all_disarms_restarted_helpers_before_overlapping_restore"
run stop-all-restarted "" "" "" "$T222"
run stop-all-restarted hue_bridge_ui/control/sequence.py '                        if helper_running(self._helper(r)[2]):' '                        if helper_running(self._helper(r)[2]) and op["state"] not in ("stopping", "reconciling"):  # MUTANT: skip restarted helpers' "$T222"
# stop stamp persisted with `stopping`, activation marks
T218="$T191::test_retried_stop_after_a_failed_stop_write_keeps_the_deferred_safety"
run persisted-stamp "" "" "" "$T218"
run persisted-stamp hue_bridge_ui/control/sequence.py '            elif isinstance(op.get("deferred_at"), (int, float)):' '            elif False:  # MUTANT: a retried Stop forgets the switch-stop stamp' "$T218"
T219="$T191::test_per_light_fallback_ignores_commands_from_an_earlier_activation"
run activation-marks "" "" "" "$T219"
run activation-marks hue_bridge_ui/control/sequence.py 'fired = _fired_since(rule, marks.get(rop.addr.id) if isinstance(marks, Mapping) else _NO_MARK)' 'fired = _fired_since(rule, _NO_MARK)  # MUTANT: earlier activations count' "$T219"
# stamp persisted with `reconciling`, activation marks by trigger counter
T220="$T191::test_reconcile_persists_the_switch_stop_stamp_for_a_later_stop"
run reconciling-stamp "" "" "" "$T220"
run reconciling-stamp hue_bridge_ui/control/sequence.py '                            eng._state(op["op_id"], "reconciling", deferred_at=deferred[0])' '                            eng._state(op["op_id"], "reconciling")  # MUTANT: reconcile forgets the switch-stop stamp' "$T220"
T221="$T191::test_activation_marks_use_the_trigger_counter_not_the_second"
run trigger-counter "" "" "" "$T221"
run trigger-counter hue_bridge_ui/control/sequence.py '    if isinstance(now, int) and isinstance(then, int):' '    if False:  # MUTANT: compare lasttriggered only' "$T221"
T225="$T191::test_stop_all_preserves_overlapping_restore_dependency"
run unwind-dependency "" "" "" "$T225"
run unwind-dependency hue_bridge_ui/control/sequence.py '                if eng.sequence_restore_blocked(oid, lid):' '                if False:  # MUTANT: consume older snapshot over newer debt' "$T225"
run unwind-persistence "" "" "" "$T225"
run unwind-persistence hue_bridge_ui/stream/engine.py 'pending = {oid for oid, lid in durable_restore_failures(self) if lid == light}' 'pending = set()  # MUTANT: forget closed newer obligations' "$T225"
run unwind-retry "" "" "" "$T225"
run unwind-retry hue_bridge_ui/stream/engine.py '                    if self.sequence_restore_blocked(op_id, light):' '                    if False:  # MUTANT: older obligation can retry before newer' "$T225"
# legacy store ordering backfill, forced release on live status
TR8U="$TR4::test_an_upgraded_store_orders_a_late_legacy_write_behind_a_newer_verified_one"
TR8F="$TR4::test_a_forced_restore_releases_on_the_live_status"
run backfill "" "" "" "$TR8U"
run backfill hue_bridge_ui/writer/journal.py '                self._backfill_order([r for r in recs if r.seq <= seq])' '                pass  # MUTANT: no ordering backfill on a legacy store' "$TR8U"
run forced-live "" "" "" "$TR8F"
run forced-live hue_bridge_ui/writer/writer.py '                    and (live is not None or was != reached) else None' '                    and was != reached else None  # MUTANT: a forced release may be metadata-only' "$TR8F"
# a forced release always writes the original status;
# a legacy store rebuilds every status mark, sentinel (-1, *) marks included
TR9F="$TR4::test_a_forced_restore_always_writes_the_original_status"
TR9S="$TR4::test_an_upgraded_store_rebuilds_a_legacy_sentinel_mark"
run forced-always "" "" "" "$TR9F"
run forced-always hue_bridge_ui/writer/writer.py '                    and (live is not None or was != reached) else None' '                    and was != (now(op.addr.resource).get("status") if live is not None else reached) else None  # MUTANT: r8 shape, forced release metadata-only on live status' "$TR9F"
run sentinel "" "" "" "$TR9S"
run sentinel "$J" '"adopted_status", "receipt_seq", "status_mark",' '"adopted_status", "status_mark",  # MUTANT: retain sentinel receipt order' "$TR9S"
# rebuild the status value together with its journal-order mark, including the adopt-only fallback.
TR11="$TR4::test_legacy_rebuild_pairs_the_status_with_its_mark"
run status-pair "" "" "" "$TR11"
run status-pair "$J" '        verify_chain(applied)' '        return  # MUTANT: retain stale status/mark pair' "$TR11"
# complete ordering rows are not evidence that the paired status repair ran.
run pair-migration "" "" "" "$TR11"
run pair-migration "$J" '        if paired is not None and self._db.execute(' '        if self._db.execute(  # MUTANT: skip paired repair on complete ordering rows' "$TR11"
# reducing to the last receipt snapshot loses verified writes followed by unknown replay.
TR13="$TR4::test_rebuild_matches_incremental_status_projection"
run replay-equivalence "" "" "" "$TR13"
run replay-equivalence "$J" '        for rec in applied:
            self._apply(rec)' '        for n, rec in enumerate(applied):
            if rec.kind is RecordKind.write_log and any(r.kind is RecordKind.write_log and r.payload["receipt"]["receipt_id"] == rec.payload["receipt"]["receipt_id"] for r in applied[n + 1:]):
                continue  # MUTANT: last snapshot only
            self._apply(rec)' "$TR13"
echo "mutants: planned $planned, applied $applied, killed $killed, survived $survived"
if [ "$CHECK_ONLY" = 1 ]; then
  [ $rc -eq 0 ] && echo "mutants.sh: every mutant compiles" || echo "mutants.sh: FAILED (rc $rc)"
  exit $rc
fi
[ $rc -eq 0 ] && echo "mutants.sh: all baselines GREEN, all mutants RED" || echo "mutants.sh: FAILED (rc $rc)"
exit $rc
