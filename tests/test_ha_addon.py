"""The Home Assistant add-on (ha-addon/): its version follows pyproject, and its config keeps the network promise."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

from tests._fixtures import REPO

ADDON = REPO / "ha-addon"


def _config() -> dict[str, object]:
    """ha-addon/config.yaml's top-level keys (scalars, and `- item` lists); a flat file, no YAML library needed."""
    out: dict[str, object] = {}
    key = ""
    for line in (ADDON / "config.yaml").read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if line.startswith("  - "):
            items = out[key]
            assert isinstance(items, list), key
            items.append(line[4:].strip())
            continue
        m = re.fullmatch(r"([a-z_]+):\s*(.*)", line)
        assert m, f"unexpected line in config.yaml: {line!r}"
        key, val = m.group(1), m.group(2).strip()
        out[key] = [] if val == "" else val.strip('"')
    return out


def test_addon_version_is_the_pyproject_version() -> None:
    version = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    assert _config()["version"] == version


def test_addon_config_is_an_ingress_panel_with_no_network_of_its_own() -> None:
    c = _config()
    assert c["ingress"] == "true" and c["panel_admin"] == "true" and c["init"] == "false"
    assert c["arch"] == ["amd64", "aarch64"]
    assert c["image"] == "ghcr.io/ang-ventures/hue-bridge-ui-{arch}"
    # the port the image listens on (./Dockerfile HUE_BRIDGE_UI_LISTEN)
    listen = re.search(r"HUE_BRIDGE_UI_LISTEN=[\d.]+:(\d+)", (REPO / "Dockerfile").read_text(encoding="utf-8"))
    assert listen and c["ingress_port"] == listen.group(1)
    for key in ("ports", "ports_description", "host_network", "privileged", "full_access", "host_pid", "devices"):
        assert key not in c, key


def test_one_addon_in_the_repository() -> None:
    # The Supervisor reads every `config.{json,yaml,yml}` under the repository (paths with a dot part skipped) as an
    # add-on: a second one would show up in the store, or fail to load, for everyone who adds the repository.
    found = sorted(
        p.relative_to(REPO).as_posix() for p in REPO.rglob("config.*")
        if p.suffix in (".json", ".yaml", ".yml") and p.is_file()
        and not any(part.startswith(".") for part in p.relative_to(REPO).parts)
    )
    assert found == ["ha-addon/config.yaml"]
    assert (REPO / "repository.yaml").is_file()


def test_image_workflow_pushes_the_image_the_addon_pulls() -> None:
    # The workflow ships in the public tree at .github/workflows/; here it waits in the cut's overlay.
    wf = next(p for p in (REPO / ".github/workflows/addon-image.yml",
                          REPO / "tools/public_cut/overlay/.github/workflows/addon-image.yml") if p.is_file())
    text = wf.read_text(encoding="utf-8")
    assert 'image="ghcr.io/${GITHUB_REPOSITORY_OWNER,,}/hue-bridge-ui-$ARCH:$VERSION"' in text
    assert {"amd64", "aarch64"} <= set(re.findall(r"- arch: (\S+)", text))
    # it builds the commit the release names, never the tag name looked up again (a tag moved after publishing)
    assert "ref: ${{ github.sha }}" in text and "ref: ${{ github.event.release.tag_name }}" not in text
    assert '[[ $head == "$GITHUB_SHA" && $tagged == "$GITHUB_SHA" ]]' in text
    uses = re.findall(r"uses: (\S+)", text)
    assert uses and all(re.fullmatch(r"[\w.-]+/[\w.-]+@[0-9a-f]{40}", u) for u in uses), uses
    assert "\npermissions: {}\n" in text and text.count("packages: write") == 1


def test_run_sh_serves_no_demo_house_and_still_drops_privileges() -> None:
    # Bridges live in /data/settings.json and the environment wins over it: a demo fallback exported here would keep
    # a paired add-on on the demo house for ever. With no bridge the app serves the Pair page itself.
    text = (ADDON / "run.sh").read_text(encoding="utf-8")
    code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    assert "HUE_BRIDGE_UI_OFFLINE" not in code and "HUE_BRIDGE_UI_DB" not in code
    last = code.strip().splitlines()[-1]
    assert last.startswith("exec setpriv ") and "--inh-caps=-all" in last and "--clear-groups" in last
    assert last.endswith("python -m hue_bridge_ui serve") and code.count("chown") == 1
