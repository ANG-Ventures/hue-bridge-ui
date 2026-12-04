"""Engine mutation canaries. Each mutant edits production lines in a scratch copy of the repo and runs
the named test that must catch it: RED required. The unmutated copy must be GREEN first.

    bash tests/engine/mutants.sh [python]       -> last line `7/7 mutants killed`
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests" / "lint"))
from mutant_edit import AnchorMiss, NotCompiling, NotShipped, mutate  # noqa: E402
ENGINE_CORE = "hue_bridge_ui/engine/core.py"
SAFETY = "tests/engine/test_safety.py"
UNIT = "tests/engine/test_rules_unit.py"

# (name, file, [(old, new), ...], test)
MUTANTS: list[tuple[str, str, list[tuple[str, str]], str]] = [
    ("dx-true-on-unchanged", ENGINE_CORE,
     [("        if op == \"dx\":\n            return a in changed\n", "        if op == \"dx\":\n            return True\n")],
     f"{UNIT}::test_dx_only_on_change"),
    ("retained-action-accepted", ENGINE_CORE,
     [("            self._alert(\"retained_action\", dev.ieee)\n            return\n",
       "            self._alert(\"retained_action\", dev.ieee)\n")],
     f"{SAFETY}::test_retained_action_is_dropped_and_counted"),
    ("transport-gate-removed", ENGINE_CORE,
     [("        \"\"\"Why the transport gate is shut, or None.\"\"\"\n",
       "        \"\"\"Why the transport gate is shut, or None.\"\"\"\n        return None\n")],
     f"{SAFETY}::test_write_door_refuses_under_transport_down"),
    ("off-light-rule-removed", ENGINE_CORE,
     [("            return set(), \"none\"  # error 201 on an off light", "            pass  # error 201 on an off light")],
     f"{UNIT}::test_bri_on_an_off_light_changes_nothing"),
    ("hit-order-reversed", ENGINE_CORE,
     [("            for rid in sorted(cand, key=int):\n", "            for rid in sorted(cand, key=int, reverse=True):\n")],
     f"{UNIT}::test_hits_run_in_ascending_rule_id"),
    ("intent-after-first-publish", ENGINE_CORE,
     [("        actions = list(r.get(\"actions\") or [])\n        seq = self.fires.append({\"kind\": \"intent\",",
       "        actions = list(r.get(\"actions\") or [])\n        _intent = ({\"kind\": \"intent\","),
      ("        for act in actions:\n            c, outs = self._apply_as(",
       "        seq = 0\n        for i, act in enumerate(actions):\n            c, outs = self._apply_as("),
      ("            results.append({\"address\": act.get(\"address\"), \"publish\": outs})\n",
       "            results.append({\"address\": act.get(\"address\"), \"publish\": outs})\n"
       "            if i == 0:\n                seq = self.fires.append(_intent)\n")],
     f"{SAFETY}::test_fire_records_across_a_crash"),
    ("apply-v1-write-kill-switch-removed", ENGINE_CORE,
     [("        p = _addr(path)\n        self.last_unsupported = []\n        if not self.enabled:\n            raise V1Error(901, p, \"engine disabled\")\n",
       "        p = _addr(path)\n        self.last_unsupported = []\n")],
     f"{SAFETY}::test_kill_switch_off"),
]


def _copy(dst: Path) -> None:
    shutil.copytree(ROOT, dst, ignore=shutil.ignore_patterns(".venv", ".git", "__pycache__", ".worktrees",
                                                              ".mypy_cache", ".pytest_cache", ".hypothesis"))


def _run(py: str, d: Path, test: str) -> tuple[int, str, str]:
    env = dict(os.environ, PYTHONPATH=str(d))
    r = subprocess.run([py, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-p", "no:randomly", "-x", test], cwd=d,
                       env=env, capture_output=True, text=True, timeout=600)
    tail = [ln for ln in r.stdout.splitlines() if any(w in ln for w in ("passed", "failed", "error"))]
    return r.returncode, tail[-1] if tail else r.stdout[-300:], r.stdout + r.stderr


def killed_by(rc: int, tail: str, out: str) -> bool:
    """A kill is a test failure: pytest rc 1 with no collection error or SyntaxError (as tests/stream/mutants.sh)."""
    return rc == 1 and bool(tail) and not re.search(r"ERROR collecting|SyntaxError|IndentationError", out)


def compile_only() -> int:
    """Apply every mutant to the source in memory and require that it compiles (tests/lint/test_mutants_compile.py)."""
    bad = skipped = 0
    for name, file, edits, _test in MUTANTS:
        try:
            mutate(ROOT, [(file, old, new, 1) for old, new in edits])
            print(f"MUTANT {name}: COMPILES")
        except NotShipped:
            print(f"MUTANT {name}: SKIPPED (not shipped)")
            skipped += 1
        except (AnchorMiss, NotCompiling) as e:
            print(f"MUTANT {name}: REFUSED {e}")
            bad += 1
    print(f"mutants: planned {len(MUTANTS)}, applied {len(MUTANTS) - bad - skipped}, killed 0, survived 0")
    return 1 if bad else 0


def main(py: str) -> int:
    if os.environ.get("HUE_MUTANTS_COMPILE_ONLY") == "1":
        return compile_only()
    killed = applied = 0
    with tempfile.TemporaryDirectory(prefix="b1a-mutants-") as w:
        base = Path(w) / "base"
        _copy(base)
        tests = sorted({m[3] for m in MUTANTS})
        for t in tests:
            rc, tail, _ = _run(py, base, t)
            if rc != 0:
                print(f"BASELINE {t}: NOT GREEN (rc {rc}) {tail}")
                print("mutants: aborting, a mutant over a non-green baseline proves nothing", file=sys.stderr)
                return 3
            print(f"BASELINE {t}: GREEN ({tail})")
        for name, file, edits, test in MUTANTS:
            d = Path(w) / name
            _copy(d)
            try:
                (d / file).write_text(mutate(d, [(file, old, new, 1) for old, new in edits])[file])
            except (AnchorMiss, NotCompiling) as e:  # neither is a mutant
                print(f"MUTANT {name}: REFUSED {e}")
                return 2
            applied += 1
            rc, tail, out = _run(py, d, test)
            if killed_by(rc, tail, out):
                killed += 1
                print(f"MUTANT {name}: RED as required ({tail})")
            else:
                print(f"MUTANT {name}: SURVIVED rc {rc} ({tail})")
            shutil.rmtree(d)
    print(f"mutants: planned {len(MUTANTS)}, applied {applied}, killed {killed}, survived {applied - killed}")
    print(f"{killed}/{len(MUTANTS)} mutants killed")
    return 0 if killed == len(MUTANTS) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else sys.executable))
