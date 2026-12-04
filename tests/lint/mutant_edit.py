"""Apply one mutant's text edits and prove the mutated source still compiles. Shared by the four mutation runners
(tests/compiler/mutants.sh, tests/stream/mutants.sh, tests/engine/mutants.py, tests/cleanup/mutants.py) and by
tests/lint/test_mutants_compile.py. A mutant that does not parse is not a mutant: the test it names fails on the
import, not on the behaviour, so it must never count as killed.

    python tests/lint/mutant_edit.py <src_root> <dst_root|-> <path> <old> <new> <count> [<path> <old> <new> <count> ...]

Edits apply in order and a later edit on the same file sees the earlier one. dst_root `-` checks only (nothing is
written). Exit 0 = applied and every mutated .py compiles; 2 = an anchor did not match `count` times; 4 = a mutated
.py does not compile; 5 = the target file is not in this tree and the tree is a public cut (no `tools/`: tools/** never
ships, and neither do some private-only targets). In the private checkout a missing target is an anchor miss.
"""

from __future__ import annotations

import sys
from pathlib import Path


class AnchorMiss(Exception):
    pass


class NotCompiling(Exception):
    pass


class NotShipped(Exception):
    pass


def mutate(src_root: Path, edits: list[tuple[str, str, str, int]]) -> dict[str, str]:
    """Return {relpath: mutated text}. Raises AnchorMiss, NotCompiling or NotShipped."""
    texts: dict[str, str] = {}
    for path, old, new, count in edits:
        if path not in texts and not (src_root / path).is_file():
            if not (src_root / "tools").is_dir():
                raise NotShipped(f"{path}: not in this public tree")
            raise AnchorMiss(f"{path}: no such file")
        s = texts[path] if path in texts else (src_root / path).read_text()
        if s.count(old) != count:
            raise AnchorMiss(f"{path}: anchor matched {s.count(old)}x, want {count}: {old[:60]!r}")
        texts[path] = s.replace(old, new)
    for path, s in texts.items():
        if path.endswith(".py"):
            try:
                compile(s, path, "exec", dont_inherit=True)
            except SyntaxError as e:  # IndentationError and TabError are SyntaxErrors
                raise NotCompiling(f"{path}:{e.lineno}: {type(e).__name__}: {e.msg}") from None
    return texts


def main(argv: list[str]) -> int:
    src, dst, rest = Path(argv[0]), argv[1], argv[2:]
    if not rest or len(rest) % 4:
        print("mutant_edit: want <src_root> <dst_root|-> (<path> <old> <new> <count>)+", file=sys.stderr)
        return 3
    edits = [(rest[i], rest[i + 1], rest[i + 2], int(rest[i + 3])) for i in range(0, len(rest), 4)]
    try:
        texts = mutate(src, edits)
    except AnchorMiss as e:
        print(f"ANCHOR-MISS {e}", file=sys.stderr)
        return 2
    except NotCompiling as e:
        print(f"NOT-COMPILING {e}", file=sys.stderr)
        return 4
    except NotShipped as e:
        print(f"NOT-SHIPPED {e}", file=sys.stderr)
        return 5
    if dst != "-":
        for path, s in texts.items():
            (Path(dst) / path).write_text(s)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
