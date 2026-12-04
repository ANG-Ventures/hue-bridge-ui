"""Every mutant in every mutation runner yields a file that compiles. A mutant that does not parse fails its test on
the import, not on the behaviour, so a runner would count it as killed (or, on a module the test never imports, as
survived) while the edit it names was never tested. Each runner's HUE_MUTANTS_COMPILE_ONLY=1 mode applies its own
edits (anchor counts and second edits included) in memory and compiles the result; no copy, no pytest."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
RUNNERS = [
    ["bash", "tests/compiler/mutants.sh", sys.executable],
    ["bash", "tests/stream/mutants.sh", sys.executable],
    [sys.executable, "tests/engine/mutants.py", sys.executable],
    [sys.executable, "tests/cleanup/mutants.py"],
]


def _check(argv: list[str], cwd: Path, **env: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(argv, cwd=cwd, env={**os.environ, "HUE_MUTANTS_COMPILE_ONLY": "1", **env},
                          capture_output=True, text=True, timeout=300, stdin=subprocess.DEVNULL)


@pytest.mark.parametrize("argv", RUNNERS, ids=[r[1].split("/")[1] for r in RUNNERS])
def test_every_mutant_compiles(argv: list[str]) -> None:
    r = _check(argv, ROOT)
    out = r.stdout + r.stderr
    m = re.search(r"mutants: planned (\d+), applied (\d+)", r.stdout)
    skipped = r.stdout.count(": SKIPPED (not shipped)")
    assert r.returncode == 0 and m and int(m[2]) > 0, out[-3000:]
    assert r.stdout.count(": COMPILES") == int(m[2]) == int(m[1]) - skipped, out[-3000:]
    # only a public cut (no tools/) may skip a target it does not ship; the private checkout skips nothing
    assert skipped == 0 or not (ROOT / "tools").is_dir(), out[-3000:]


def test_a_missing_target_is_a_miss_in_the_private_tree_and_a_skip_in_a_public_one(tmp_path: Path) -> None:
    sys.path.insert(0, str(ROOT / "tests" / "lint"))
    from mutant_edit import AnchorMiss, NotShipped, mutate
    edit = [("scripts/gone.py", "x", "y", 1)]
    with pytest.raises(NotShipped):
        mutate(tmp_path, edit)
    (tmp_path / "tools").mkdir()
    with pytest.raises(AnchorMiss):
        mutate(tmp_path, edit)


# a planted entry whose replacement swallows the rest of its line (the receipt-run / trigger-delta shape)
_PLANT = ("hue_bridge_ui/stream/engine.py", "            if pending:  # a closed op", "            if False:")


def _planted_tree(tmp_path: Path, runner: str) -> Path:
    """The repo by symlink, except the runner itself: a real copy carrying one planted mutant."""
    src, dst = ROOT, tmp_path
    for part in Path(runner).parts:
        dst.mkdir(exist_ok=True)
        for entry in src.iterdir():
            if entry.name != part and entry.name not in (".git", ".venv"):
                (dst / entry.name).symlink_to(entry)
        src, dst = src / part, dst / part
    s = (ROOT / runner).read_text()
    f, old, new = _PLANT
    if runner.endswith(".sh"):
        anchor = 'echo "mutants: planned'
        line = f"run planted {f} '{old}' '{new}' tests/none.py\n"
    elif runner.startswith("tests/engine"):
        anchor = "\n\ndef _copy("
        line = f"\nMUTANTS.append(('planted', {f!r}, [({old!r}, {new!r})], 'tests/none.py'))\n"
    else:
        anchor = "\n\ndef run("
        line = f"\nARMS.append(('planted', {f!r}, {old!r}, {new!r}))\n"
    assert s.count(anchor) == 1
    dst.write_text(s.replace(anchor, line + anchor))
    return tmp_path


@pytest.mark.parametrize("argv", RUNNERS, ids=[r[1].split("/")[1] for r in RUNNERS])
def test_a_planted_non_parsing_mutant_is_refused(argv: list[str], tmp_path: Path) -> None:
    root = _planted_tree(tmp_path, argv[1])
    # select only the planted entry where the runner can (the rest point at files this tree does not have)
    r = _check(argv, root, MUTANT_ONLY="planted", HUE_MUTANTS_SELECT="planted")
    out = r.stdout + r.stderr
    assert r.returncode != 0, out[-3000:]
    assert "MUTANT planted: REFUSED" in r.stdout and "engine.py" in out and "SyntaxError" in out, out[-3000:]
    assert r.stdout.count(": REFUSED") == 1, out[-3000:]  # the planted entry and nothing else
