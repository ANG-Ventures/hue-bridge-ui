#!/usr/bin/env python3
"""Foreign-delete mutation arms. Each arm: a fresh `git archive` of HEAD, ONE replace in
one file, the foreign-delete tests; the unpatched baseline must be GREEN and every arm must go RED (exit 0 only then).

    python3 tests/cleanup/mutants.py            # from the repo root; run on a CI or worker host

Kept out of tests/compiler/mutants.sh on purpose (that file is shared by many changes)."""
import argparse
import os
import shutil
from concurrent.futures import ThreadPoolExecutor
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "tests" / "lint"))
from mutant_edit import AnchorMiss, NotCompiling, NotShipped, mutate  # noqa: E402
PY = sys.executable
T = ("tests/cleanup/test_predicates.py tests/cleanup/test_door.py tests/cleanup/test_routes.py "
     "tests/private/test_single_definition.py tests/writer/test_proxy_gate.py "
     "tests/private/test_foreign_delete_report.py").split()

ARMS = [
    ("orphan-skips-conditions", "hue_bridge_ui/core/cleanup.py",
     "            out.setdefault(ref.addr.resource, []).append((res.address, ref.where))",
     "            if not ref.where.startswith('conditions'):\n"
     "                out.setdefault(ref.addr.resource, []).append((res.address, ref.where))"),
    ("orphan-skips-schedules", "hue_bridge_ui/core/cleanup.py",
     "    for res in view.values():\n        for ref in refs(res):",
     "    for res in view.values():\n        if res.cls is Class.schedules:\n            continue\n        for ref in refs(res):"),
    ("zombie-ignores-recycle", "hue_bridge_ui/core/cleanup.py",
     "or res.body.get(\"recycle\") is not False:", "or False:"),
    ("zombie-ignores-links", "hue_bridge_ui/core/cleanup.py",
     "    if idx.get(res.address):\n        return False\n    return any(", "    return any("),
    ("fingerprint-ignores-name", "hue_bridge_ui/core/cleanup.py",
     "    body = _strip(dict(res.body), volatile_fields(res, Role.foreign_diff))",
     "    body = _strip(dict(res.body), volatile_fields(res, Role.foreign_diff) | {'name'})"),
    ("recheck-skips-fingerprint", "hue_bridge_ui/core/cleanup.py",
     "    if fingerprint(res) != row.fingerprint:\n        raise RecheckFailed(row, \"fingerprint\")", ""),
    ("recheck-skips-cascade", "hue_bridge_ui/core/cleanup.py",
     "    if grown:\n        raise RecheckFailed(row, \"cascade\", \", \".join(grown))", ""),
    ("cascade-ignores-other-links", "hue_bridge_ui/core/cleanup.py",
     "        if c is Class.resourcelinks and i != addr.id:", "        if False:"),
    ("lint-no-cleanup-def", "tools/lint_single_definition.py",
     "            if _is_core_ann(ann, \"CleanupProof\"):", "            if False:"),
    ("zombie-group0-missing", "hue_bridge_ui/core/cleanup.py",
     " and (r.addr.cls, r.addr.id) not in IMPLICIT)", ")"),
    ("recheck-skips-cascade-victims", "hue_bridge_ui/core/cleanup.py",
     "            _check(by[a], view, idx, owner_of, kept, allowed)", "            pass"),
    # delete order
    ("order-class-only", "hue_bridge_ui/core/cleanup.py",
     "        before[a] |= {ref for ref, _ in idx.get(a, ()) if ref in by and ref != a}", "        pass"),
    ("order-no-cycle-check", "hue_bridge_ui/core/cleanup.py",
     "        if not ready:\n            raise OrderCycle(sorted((by[a] for a in left), key=_order))\n",
     "        if not ready:\n            ready = sorted((by[a] for a in left), key=_order)\n"),
    # a cascade victim's live batch referrers
    ("order-ignores-cascade-referrers", "hue_bridge_ui/core/cleanup.py",
     "            before[a] |= {ref for ref, _ in idx.get(v, ()) if ref in by and ref != a and ref not in victims}",
     "            pass"),
    ("order-victim-edges", "hue_bridge_ui/core/cleanup.py",
     " if ref in by and ref != a and ref not in victims}", " if ref in by and ref not in (a, v)}"),
    ("recheck-skips-victim-referrers", "hue_bridge_ui/core/cleanup.py",
     "                _check(by[ref], view, idx, owner_of, kept, by)\n", "                pass\n"),
    ("recheck-item-accepts-batch-referrers", "hue_bridge_ui/core/cleanup.py",
     "    allowed = by if not item else {a: by[a] for a in (row.address, *victims) if a in by}", "    allowed = by"),
    # the row's own item-level referrers
    ("recheck-item-row-accepts-batch-referrers", "hue_bridge_ui/core/cleanup.py",
     "    _check(row, view, idx, owner_of, kept, allowed)\n", "    _check(row, view, idx, owner_of, kept, by)\n"),
    ("report-group0-missing", "scripts/foreign_delete.py",
     " and (r.addr.cls, r.addr.id) not in IMPLICIT\n", "\n"),
    ('door-no-principal', 'hue_bridge_ui/cleanup/__init__.py', '        if principal != owner():\n            raise WriteRefused(Code.OWNERSHIP, "foreign_delete_principal", f"{principal}: owner only")', ''),
    ('writer-no-principal', 'hue_bridge_ui/writer/writer.py', '        if principal != owner():\n            raise WriteRefused(Code.OWNERSHIP, "foreign_delete_principal", principal)', ''),
    ('door-no-digest', 'hue_bridge_ui/cleanup/__init__.py', '        if digest_hex != want:', '        if False:'),
    ('door-no-cap', 'hue_bridge_ui/cleanup/__init__.py', '        if len(rows) > FOREIGN_DELETE_CAP:', '        if False:'),
    ('writer-no-batch-recheck', 'hue_bridge_ui/writer/writer.py', '            for row in rows:\n                cleanup.recheck(row, batch_id, rows, view, own, kept())', '            pass'),
    ('writer-no-caller-guard', 'hue_bridge_ui/writer/writer.py', '        if not (caller == _DOOR or caller.startswith(_DOOR + ".")):', '        if False:'),
    ('writer-unknown-as-ok', 'hue_bridge_ui/writer/writer.py', '            if not gone:\n                stop =', '            if False:\n                stop ='),
    ('fence-ignores-write', 'hue_bridge_ui/cleanup/__init__.py', '        if bridge_id not in write:', '        if False:'),
    ('writer-no-item-fence', 'hue_bridge_ui/writer/writer.py', '            try:\n                fence()\n                self.allowlist.check_writable(self.bridge_id)\n', '            try:\n                pass\n'),
    ('door-drops-kept', 'hue_bridge_ui/cleanup/__init__.py', '                                kept=lambda: self._kept(lst.bridge_id))', '                                kept=frozenset)'),
    ('door-freezes-kept', 'hue_bridge_ui/cleanup/__init__.py', '                                kept=lambda: self._kept(lst.bridge_id))', '                                kept=(lambda s: lambda: s)(self._kept(lst.bridge_id)))'),
    ('runtime-snapshot-fences', 'hue_bridge_ui/config.py', '        return os.environ if self.from_process else self.env', '        return self.env'),
    ('proxy-ignores-outcome', 'tests/harness/recording_proxy.py', '                open_.pop(key, None)', '                pass'),
    ('proxy-ignores-write-log', 'tests/harness/recording_proxy.py', '                for k in [k for k in open_ if k[0] == rid]:\n                    del open_[k]\n', ''),
    ('proxy-ignores-cascade', 'tests/harness/recording_proxy.py', '                if batch.get(canonical(victim)) != fingerprint(vres):', '                if False:'),
    ('writer-selection-replay', 'hue_bridge_ui/writer/writer.py', '                if selected & consumed:', '                if False:'),
    ('proxy-accepts-live-batch-referrers', 'tests/harness/recording_proxy.py', '                    if referrer.address not in removed:', '                    if canonical(referrer.address) not in batch:'),
    ('writer-skips-victim-intents', 'hue_bridge_ui/writer/writer.py', '            for v in victims:\n', '            for v in []:\n'),
    ('writer-skips-batch-consumption', 'hue_bridge_ui/writer/writer.py', '        if self._batch_executed(batch_id, rows, meta):', '        if False:'),
    ('proxy-skips-victim-outside-refs', 'tests/harness/recording_proxy.py', '                    if referrer.address not in removed:', '                    if False:'),
    ('writer-skips-item-recheck-mode', 'hue_bridge_ui/writer/writer.py', 'proof = cleanup.recheck(row, batch_id, pending, view, own, kept(), item=True)', 'proof = cleanup.recheck(row, batch_id, pending, view, own, kept())'),
    # the bridge-id allowlist parser
    ('allowlist-bypasses-normaliser', 'hue_bridge_ui/writer/allowlist.py', '    return bridge_ids(raw, name)  # the one parser', "    return frozenset(x.strip() for x in (raw or '').split(',') if x.strip())  # the one parser"),
    ('fence-bypasses-normaliser', 'hue_bridge_ui/cleanup/__init__.py', "    return bridge_ids(raw, name)  # the writer allowlist's parser", "    return frozenset(x.strip() for x in (raw or '').split(',') if x.strip())  # the writer allowlist's parser"),
    ('runtime-cleanup-crashes-boot', 'hue_bridge_ui/runtime.py', '            self.alert("cleanup_disabled", "", f"{type(e).__name__}: {e}")\n            return None', '            raise'),
    ('live-guard-skips-is-ours', 'tests/e2e/test_p4c_foreign_delete.py', '            if live is None or mine is None or status != 200 or not planter.is_ours(raw, mine):', '            if live is None:'),
    ('live-guard-skips-victims', 'tests/e2e/test_p4c_foreign_delete.py', 'for c in row.cascade]', 'for c in ()]'),
    ('live-guard-splits-bodies', 'tests/e2e/test_p4c_foreign_delete.py', 'fingerprint(verified) != expected or fingerprint(live) != expected', 'fingerprint(live) != expected'),
    ('proxy-canary-missing-parent', 'tests/e2e/test_p4c_foreign_delete.py', 'for b in [*parents, *victims]:', 'for b in ([*parents, *victims] if not victims else victims):'),
    ('live-guard-skips-write-time', 'tests/e2e/test_p4c_foreign_delete.py', '    writer._snapshot = verified_snapshot', '    writer._snapshot = snapshot'),
    ('recovery-skips-canary-readback', 'tests/harness/p4c_recovery.py', '            if any(planter.is_ours(body, row, links=False) for body in live.values()):', '            if False:'),
    ('live-writer-skips-canary-alias', 'tests/e2e/test_p4c_foreign_delete.py', '    p2.w.reader.learn_aliases([raw])', '    pass'),
    ('live-proxy-skips-canary-alias', 'tests/e2e/test_p4c_foreign_delete.py', '        p2.proxy.reader.learn_aliases([raw])', '        pass'),
    ('recovery-recursive-strip', 'tests/harness/p4c_recovery.py',
     '        return out\n',
     '        def recursive(v):\n            if isinstance(v, dict):\n                return {k: recursive(x) for k, x in v.items() if k != "state"}\n            if isinstance(v, list):\n                return [recursive(x) for x in v]\n            return v\n        return recursive(out)\n'),
    ('recovery-accepts-legacy', 'tests/harness/p4c_recovery.py',
     '    if prestate.get("normaliser_version") != NORMALISER_VERSION:', '    if False:'),
    ('recovery-drops-activation', 'tests/harness/p4c_recovery.py',
     '"schedules": {"starttime"},', '"schedules": {"starttime", "status"},'),
    ('recovery-omits-scene-acquisition', 'tests/harness/p4c_recovery.py',
     'after = normalise(snapshot(reader))', 'after = normalise(reader.full())'),
    ('snapshot-omits-lightstates', 'tests/harness/snapshot.py',
     '    if lightstates:', '    if False:'),
    ('recovery-accepts-v2', 'tests/harness/p4c_recovery.py',
     'prestate.get("normaliser_version") != NORMALISER_VERSION',
     'prestate.get("normaliser_version") not in (2, NORMALISER_VERSION)'),
    ('proxy-canary-by-address', 'tests/e2e/test_p4c_foreign_delete.py', '            if not isinstance(img, dict) or not any(img.get(f) == v for f, v in ids.get(path, [])):', '            if path not in ids:'),
    ('recovery-drops-rule-driven-check', 'tests/harness/p4c_recovery.py',
     '    volatile = rule_driven_schedules(full)\n', '    volatile: list[str] = []\n'),
    ('recovery-volatiles-clock-form', 'tests/harness/p4c_recovery.py',
     ' and \"localtime\" not in full[\"schedules\"][sid])', ')'),
    ('recovery-volatiles-disabled-rule', 'tests/harness/p4c_recovery.py',
     ' or rule.get(\"status\") != \"enabled\":', ':'),
    ('recovery-volatiles-whole-schedule', 'tests/harness/p4c_recovery.py',
     '            out.pop(\"status\", None)', '            out = {}'),
    ('recovery-keeps-stale-record', 'tests/harness/p4c_recovery.py',
     '    (current / RESTORE_RECORD).unlink(missing_ok=True)\n', ''),
    ('adoption-runs-planting-drill', 'tests/e2e/test_p4c_rig_restore.py',
     '@pytest.mark.skipif(os.environ.get(\"HUE_BRIDGE_UI_RIG_RESTORE_ONLY\") == \"1\", reason=\"never plant during adoption\")\n', ''),
]


def run(tag: str, path: str | None, old: str, new: str) -> int:
    d = WORK / tag
    shutil.rmtree(d, ignore_errors=True)
    d.mkdir()
    with tarfile.open(WORK / "src.tar") as t:
        t.extractall(d, filter="data")
    if path is not None:
        try:
            (d / path).write_text(mutate(d, [(path, old, new, 1)])[path])
        except (AnchorMiss, NotCompiling) as e:  # neither is a mutant
            print(f"{tag}: {e}")
            shutil.rmtree(d, ignore_errors=True)
            return -1
    try:
        r = subprocess.run([PY, "-m", "pytest", "-q", "-x", "-p", "no:cacheprovider", "-p", "no:warnings", *T], cwd=d,
                           capture_output=True, text=True, timeout=600)
        rc = r.returncode
        (WORK / f"{tag}.log").write_text(r.stdout + r.stderr)
    except subprocess.TimeoutExpired:
        rc = 124
    shutil.rmtree(d, ignore_errors=True)
    return rc


def verdict(rc: int) -> str:
    """pytest rc 1 (tests failed) is the ONLY kill. rc 0 = the mutant survived; -1 = the anchor missed or the
    mutated file does not compile; any other rc
    (2 interrupted, 3 internal error, 4 usage, 5 no tests, a timeout) is a harness failure, never a kill, and fails
    the gate."""
    if rc == 1:
        return "RED"
    if rc == 0:
        return "GREEN (survived)"
    if rc == -1:
        return "ANCHOR-MISS"
    return f"HARNESS-FAIL rc={rc}"


WORK = Path()


def compile_only() -> int:
    """Apply every arm to the source in memory and require that it compiles (tests/lint/test_mutants_compile.py)."""
    bad = skipped = 0
    for tag, path, old, new in ARMS:
        try:
            mutate(REPO, [(path, old, new, 1)])
            print(f"MUTANT {tag}: COMPILES")
        except NotShipped:
            print(f"MUTANT {tag}: SKIPPED (not shipped)")
            skipped += 1
        except (AnchorMiss, NotCompiling) as e:
            print(f"MUTANT {tag}: REFUSED {e}")
            bad += 1
    print(f"mutants: planned {len(ARMS)}, applied {len(ARMS) - bad - skipped}, killed 0, survived 0")
    return 1 if bad else 0


def main() -> int:
    global WORK
    if os.environ.get("HUE_MUTANTS_COMPILE_ONLY") == "1":
        return compile_only()
    args = argparse.ArgumentParser()
    args.add_argument("--arm", choices=[a[0] for a in ARMS])
    args.add_argument("--jobs", type=int, default=4)
    options = args.parse_args()
    if options.jobs < 1:
        args.error("--jobs must be positive")
    WORK = Path(tempfile.mkdtemp(prefix="p4c-mutants-"))
    subprocess.run(["git", "-C", str(REPO), "archive", "--format=tar", "-o", str(WORK / "src.tar"), "HEAD"],
                   check=True)
    base = run("baseline", None, "", "")
    print(f"baseline: {'GREEN' if base == 0 else f'RED rc={base}'}")
    ok = base == 0
    selected = [a for a in ARMS if options.arm is None or a[0] == options.arm]
    if ok:
        with ThreadPoolExecutor(max_workers=options.jobs) as pool:
            results = list(pool.map(lambda arm: run(*arm), selected))
        for (tag, _, _, _), rc in zip(selected, results):
            v = verdict(rc)
            print(f"{tag}: {v}")
            ok = ok and v == "RED"
        verdicts = [verdict(rc) for rc in results]
        applied = sum(rc != -1 for rc in results)
        print(f"mutants: planned {len(selected)}, applied {applied}, killed {verdicts.count('RED')}, "
              f"survived {verdicts.count('GREEN (survived)')}")
    print("mutants rc", 0 if ok else 1)
    if ok:
        shutil.rmtree(WORK, ignore_errors=True)
    else:
        print(f"logs: {WORK}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
