"""Exercise the real mutation entry point without running the expensive battery."""
import os
from pathlib import Path
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[2]


def test_mutants_refuses_in_tree_tmpdir(tmp_path):
    # The repository itself is an existing in-tree TMPDIR; no tar may start.
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    tar = bin_dir / "tar"
    tar.write_text('#!/bin/sh\nexit 99\n')
    tar.chmod(0o755)
    result = subprocess.run(
        ["bash", str(ROOT / "tests/compiler/mutants.sh"), sys.executable],
        env={**os.environ, "TMPDIR": str(ROOT), "PATH": f"{bin_dir}:{os.environ['PATH']}"},
        capture_output=True, text=True, timeout=5, stdin=subprocess.DEVNULL,
    )
    assert result.returncode == 3
    assert "scratch directory must be outside" in result.stderr


def test_supervisor_times_out_whole_gate_and_reaps_children(tmp_path):
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "mutation_gate", ROOT / "tests/compiler/mutation_gate.py")
    gate = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gate)
    script = tmp_path / "gate.sh"
    pidfile = tmp_path / 'child.pid'
    script.write_text(f'sleep 60 &\necho $! > "{pidfile}"\nwait\n')
    started = time.monotonic()
    assert gate.run(sys.executable, script, tmp_path / "source", tmp_path, .1) == 124
    # Without the group kill, run() waits out the 60 s child; the bound is the whole gate's.
    assert time.monotonic() - started < 10
    child = Path('/proc') / pidfile.read_text().strip() / 'stat'
    # SIGKILL lands asynchronously: the orphan stays R for a few ms, then Z/X, then init reaps it.
    # Poll to a bounded deadline for the terminal state instead of reading once.
    deadline = time.monotonic() + 5
    while True:
        try:
            state = child.read_text().rsplit(')', 1)[1].split()[0]
        except (FileNotFoundError, ProcessLookupError):
            state = 'gone'
        if state in ('Z', 'X', 'gone') or time.monotonic() > deadline:
            break
        time.sleep(.001)
    assert state in ('Z', 'X', 'gone')
    assert not list(tmp_path.glob("hue-mutants-*"))
