"""Packaging: the editable install the README documents must actually work."""

from __future__ import annotations

import re
import subprocess
import sys
import tomllib
import venv
from pathlib import Path

import pytest

from tests._fixtures import REPO


def test_runtime_dependencies_are_the_card_allowlist() -> None:
    # Only fastapi, uvicorn, jinja2, httpx may be added. A declared dependency
    # nothing imports is drift; anything else needs a justification in the PR body.
    project = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    names = {re.split(r"[<>=!~\[;\s]", d, maxsplit=1)[0].lower() for d in project["dependencies"]}
    # + python-mbedtls: host-streamed effects (hue_bridge_ui/stream/transport.py DTLS)
    # + opentelemetry-api: not imported, an upper bound only (fastapi 0.165.1 breaks under 1.46.0; requirements.lock)
    assert names == {"fastapi", "uvicorn", "jinja2", "httpx", "python-mbedtls", "opentelemetry-api"}


def test_container_base_can_build_the_native_dependency() -> None:
    # python-mbedtls was added (no wheel; builds against the system Mbed TLS). 2.10.x compiles only against
    # Mbed TLS 2.28 (bookworm); the floating python:3.12-slim tag moved to trixie (Mbed TLS 3.6) and the app
    # image stopped building after it was added, with every test green. Pin the pairing so a base or dependency
    # bump that breaks the image fails here, not at deploy time.
    deps = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))["project"]["dependencies"]
    (mbed,) = [d for d in deps if d.lower().startswith("python-mbedtls")]
    lines = (REPO / "Dockerfile").read_text(encoding="utf-8").splitlines()
    (base,) = [ln.split()[1] for ln in lines if ln.startswith("FROM ")]
    if "==2." in mbed:
        assert base.endswith("-bookworm"), (mbed, base)
        install = "\n".join(lines)
        for need in ("libmbedtls-dev", "libmbedtls14", "import mbedtls.tls"):
            assert need in install, need


def test_core_stays_stdlib_only() -> None:
    # Core spec: hue_bridge_ui.core imports nothing outside the stdlib and hue_bridge_ui.core itself.
    import ast
    import sys as _sys
    for p in (REPO / "hue_bridge_ui" / "core").glob("*.py"):
        for node in ast.walk(ast.parse(p.read_text(encoding="utf-8"))):
            mods = [a.name for a in node.names] if isinstance(node, ast.Import) else \
                [node.module or ""] if isinstance(node, ast.ImportFrom) and node.level == 0 else []
            for m in mods:
                top = m.split(".")[0]
                assert top in _sys.stdlib_module_names or m.startswith("hue_bridge_ui.core") or top == "__future__", (p, m)


def test_editable_install_in_fresh_venv(tmp_path: Path) -> None:
    env_dir = tmp_path / "venv"
    venv.create(env_dir, with_pip=True)
    py = env_dir / ("Scripts" if sys.platform == "win32" else "bin") / "python"
    install = subprocess.run(
        [str(py), "-m", "pip", "install", "--quiet", "--disable-pip-version-check",
         "--no-deps", "-e", str(REPO)],
        capture_output=True, text=True, timeout=600,
    )
    out = install.stdout + install.stderr
    if install.returncode != 0 and "satisfies the requirement setuptools" in out:
        pytest.skip("no network/cache to fetch the setuptools build backend")
    assert install.returncode == 0, out
    # Import from outside the repo so only the installed mapping can resolve it.
    probe = subprocess.run(
        [str(py), "-c", "import hue_bridge_ui.core.address, hue_bridge_ui.core.refs, hue_bridge_ui.config, hue_bridge_ui.capacity; "
                        "import importlib.util as u; assert u.find_spec('hue_bridge_ui.writer') and u.find_spec('hue_bridge_ui.control'); "
                        "import importlib.resources as r; "
                        "assert (r.files('hue_bridge_ui.bridge') / 'ca' / 'hue_bridge_ca.pem').is_file(); "
                        "assert (r.files('hue_bridge_ui.web') / 'templates' / 'base.html').is_file(); print('ok')"],
        capture_output=True, text=True, cwd=tmp_path, timeout=60,
    )
    assert probe.stdout.strip() == "ok", probe.stdout + probe.stderr


def test_wheel_ships_ca_templates_and_static(tmp_path: Path) -> None:
    # A non-editable build: package-data must actually be in the wheel (the container installs it).
    import shutil
    import zipfile
    # build from a copy: setuptools writes build/ into the source tree, which must stay clean
    src = tmp_path / "src"
    shutil.copytree(REPO, src, ignore=shutil.ignore_patterns(".git", ".venv", "build", "*.egg-info",
                                                             "__pycache__", ".mypy_cache", "fixtures"))
    # A uv-made venv has no pip module: build with uv there, so a uv workflow (and the release cut) stays green.
    import importlib.util
    if importlib.util.find_spec("pip") is not None:
        cmd = [sys.executable, "-m", "pip", "wheel", "--quiet", "--no-deps", "-w", str(tmp_path), str(src)]
    elif uv := shutil.which("uv"):
        cmd = [uv, "build", "--quiet", "--wheel", "--python", sys.executable, "-o", str(tmp_path), str(src)]
    else:
        pytest.skip("neither pip in this interpreter nor uv on PATH: no way to build a wheel")
    out = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
    text = out.stdout + out.stderr
    if out.returncode != 0 and "satisfies the requirement setuptools" in text:
        pytest.skip("no network/cache to fetch the setuptools build backend")
    assert out.returncode == 0, text
    (wheel,) = tmp_path.glob("hue_bridge_ui-*.whl")
    names = set(zipfile.ZipFile(wheel).namelist())
    for need in ("hue_bridge_ui/bridge/ca/hue_bridge_ca.pem", "hue_bridge_ui/web/templates/base.html",
                 "hue_bridge_ui/web/templates/advanced.html", "hue_bridge_ui/web/static/style.css", "hue_bridge_ui/py.typed",
                 "hue_bridge_ui/web/templates/home.html", "hue_bridge_ui/web/templates/_ui.html", "hue_bridge_ui/web/static/favicon.svg",
                 "hue_bridge_ui/web/templates/_plan.html", "hue_bridge_ui/web/templates/plan.html", "hue_bridge_ui/web/programs.py",
                 "hue_bridge_ui/control/automation.py",
                 "hue_bridge_ui/web/static/fonts/outfit-600.woff2", "hue_bridge_ui/web/static/fonts/nunitosans-400.woff2",
                 "hue_bridge_ui/writer/writer.py", "hue_bridge_ui/writer/session.py", "hue_bridge_ui/control/__init__.py",
                 "hue_bridge_ui/web/static/app.js", "hue_bridge_ui/web/events.py"):
        assert need in names, need
    assert not any(n.startswith("tests/") for n in names)
