"""requirements.lock pins what the image installs (Dockerfile: `pip install --require-hashes -r requirements.lock`).
Every entry is one exact version with hashes, and it agrees with pyproject.toml: each runtime dependency is in the lock
at a version its range allows. A dependency added to pyproject.toml without regenerating the lock fails here (the
command is in README.md, "Dependency versions"), not first in a docker build."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

ROOT = Path(__file__).resolve().parents[2]
_ENTRY = re.compile(r"^(?P<name>[A-Za-z0-9][A-Za-z0-9._-]*)==(?P<version>[^\s;\\]+)")


def _lock() -> dict[str, tuple[str, list[str]]]:
    """name -> (version, hashes); each entry is a `name==version \\` line followed by `--hash=` lines."""
    out: dict[str, tuple[str, list[str]]] = {}
    cur: str | None = None
    for raw in (ROOT / "requirements.lock").read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        m = _ENTRY.match(line)
        if m:
            cur = canonicalize_name(m["name"])
            assert cur not in out, f"{cur} is in requirements.lock twice"
            out[cur] = (m["version"], [])
        elif line.startswith("--hash=sha256:"):
            assert cur is not None, line
            out[cur][1].append(line.split(":", 1)[1].rstrip(" \\"))
        else:
            raise AssertionError(f"requirements.lock: not an exact pin or a hash: {raw!r}")
    return out


def test_every_lock_entry_is_one_version_with_hashes() -> None:
    lock = _lock()
    assert lock, "requirements.lock has no entries"
    for name, (version, hashes) in lock.items():
        assert hashes, f"{name}=={version} has no --hash"
        assert all(re.fullmatch(r"[0-9a-f]{64}", h) for h in hashes), (name, hashes)


def test_every_runtime_dependency_is_locked_inside_its_range() -> None:
    lock = _lock()
    deps = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["dependencies"]
    for spec in deps:
        req = Requirement(spec)
        name = canonicalize_name(req.name)
        assert name in lock, f"{req.name} is in pyproject.toml but not in requirements.lock: regenerate the lock"
        assert req.specifier.contains(lock[name][0], prereleases=True), \
            f"requirements.lock has {name}=={lock[name][0]}, outside pyproject.toml's {spec!r}: regenerate the lock"
