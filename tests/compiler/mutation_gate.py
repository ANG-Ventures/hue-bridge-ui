"""Bound the entire mutation battery and keep its copy outside the source tree."""
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile


def run(python: str, script: Path, root: Path, scratch: Path, timeout: float) -> int:
    root, scratch = root.resolve(), scratch.resolve()
    if scratch == root or root in scratch.parents:
        print("mutants.sh: scratch directory must be outside the source tree", file=sys.stderr)
        return 3
    if timeout <= 0:
        print("mutants.sh: timeout must be positive", file=sys.stderr)
        return 3
    with tempfile.TemporaryDirectory(prefix="hue-mutants-", dir=scratch) as work:
        proc = subprocess.Popen(
            ["bash", str(script), python, "--supervised", work],
            stdin=subprocess.DEVNULL, start_new_session=True,
        )
        def interrupted(signum, frame):
            raise KeyboardInterrupt
        old = {sig: signal.signal(sig, interrupted) for sig in (signal.SIGTERM, signal.SIGINT)}
        try:
            return proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            print(f"mutants.sh: whole gate timed out after {timeout:g}s", file=sys.stderr)
            return 124
        except KeyboardInterrupt:
            return 130
        finally:
            # Also reap background descendants when the shell exits successfully or fails.
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait()
            for sig, handler in old.items():
                signal.signal(sig, handler)


if __name__ == "__main__":
    try:
        limit = float(os.environ.get("HUE_MUTANTS_TIMEOUT_SECONDS", "3600"))
        if not 0 < limit <= 86400:
            raise ValueError("timeout must be in (0, 86400]")
        status = run(sys.argv[1], Path(__file__).with_name("mutants.sh"),
                     Path(__file__).resolve().parents[2],
                     Path(os.environ.get("TMPDIR", tempfile.gettempdir())), limit)
    except (ValueError, OSError) as exc:
        print(f"mutants.sh: {exc}", file=sys.stderr)
        status = 3
    raise SystemExit(status)
