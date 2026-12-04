"""Shipped deploy files: compose.example.yaml publishes only the Caddy front door, deploy/public/Caddyfile
authenticates and strips identity headers, and the Dockerfile exposes nothing. Text checks (no YAML dependency): the
files are small and hand-written, and the grammar used here is the subset they use. (The private deployment's
compose.yaml is checked in tests/private/test_deploy_private.py.)"""

from __future__ import annotations

import re

from tests._fixtures import REPO

DOCKERFILE = (REPO / "Dockerfile").read_text()


def _code(text: str) -> str:
    return "\n".join(line.split("#", 1)[0] for line in text.splitlines())


def test_dockerfile_does_not_expose() -> None:
    assert not re.search(r"^\s*EXPOSE\b", _code(DOCKERFILE), re.M | re.I)


# ---------------------------------------------------------------- compose.example.yaml + deploy/public
EXAMPLE = (REPO / "compose.example.yaml").read_text()
PUBLIC_CADDY = (REPO / "deploy" / "public" / "Caddyfile").read_text()


def _service_blocks(compose: str) -> dict[str, str]:
    """`services:` children (2-space indent) -> their text."""
    out: dict[str, str] = {}
    name = ""
    in_services = False
    for line in _code(compose).splitlines():
        if re.match(r"^\S", line):
            in_services = line.startswith("services:")
            name = ""
            continue
        m = re.match(r"^  ([a-z][\w-]*):\s*$", line)
        if in_services and m:
            name = m.group(1)
            out[name] = ""
        elif in_services and name:
            out[name] += line + "\n"
    return out


def test_example_publishes_only_the_front_door() -> None:
    blocks = _service_blocks(EXAMPLE)
    assert set(blocks) == {"hue-bridge-ui", "caddy"}
    assert not re.search(r"^\s+(ports|expose|network_mode)\s*:", blocks["hue-bridge-ui"], re.M), "the app publishes nothing"
    assert re.findall(r"^\s+-\s*\"?([^\"\s]+)\"?\s*$", blocks["caddy"].split("ports:", 1)[1].split("environment:")[0],
                      re.M) == ["${HUE_BRIDGE_UI_PORT:-443}:443"]
    assert not re.search(r"\b(host_ip|published|target)\s*:", _code(EXAMPLE))


def test_example_has_no_host_paths_or_house_values() -> None:
    code = _code(EXAMPLE)
    assert "/Users/" not in EXAMPLE and "/home/" not in EXAMPLE
    binds = re.findall(r"^\s+-\s*([^\s:]+):[^\s]+$", code, re.M)
    host_side = [b for b in binds if b.startswith(("/", "~", "."))]
    assert host_side == ["./deploy/public/Caddyfile"], host_side  # everything else is a named volume
    assert not re.search(r"HUE_BRIDGE_UI_(BRIDGES|KEYFILE_)", code), "bridges come from the env file setup writes"


def test_example_app_allows_only_the_host_caddy_sends() -> None:
    assert re.search(r'HUE_BRIDGE_UI_ALLOWED_HOSTS:\s*"localhost"', _code(EXAMPLE))
    assert re.search(r"^\s*header_up Host localhost\s*$", _code(PUBLIC_CADDY), re.M)


def test_public_caddy_strips_identity_headers_authenticates_and_sets_secret() -> None:
    code = _code(PUBLIC_CADDY)
    for h in ("X-Principal", "X-Forwarded-User", "Remote-User", "X-Hue-Bridge-UI-Principal", "X-Hue-Bridge-UI-Secret"):
        assert f"request_header -{h}" in code, h
    assert re.search(r"^\s*basic_auth\s*\{\s*\n\s*owner \{\$HUE_BRIDGE_UI_PASSWORD_HASH\}", code, re.M)
    assert re.findall(r"^\s*reverse_proxy\s+(\S+)", code, re.M) == ["hue-bridge-ui:8791"]
    assert "header_up X-Hue-Bridge-UI-Principal {http.auth.user.id}" in code
    assert "header_up X-Hue-Bridge-UI-Secret {file./hue-bridge-ui/frontdoor.secret}" in code
    # an Origin is rewritten only when it is the page's own origin; anything else reaches the app unchanged
    assert re.search(r'@same_origin expression `\{http\.request\.header\.Origin\} == "https://" \+ '
                     r'\{http\.request\.hostport\}`', code)
    assert re.search(r"^\s*request_header @same_origin Origin https://localhost\s*$", code, re.M)
    # any other Origin, a literal https://localhost included, is replaced, never forwarded as-is
    assert re.search(r'@foreign_origin expression `\{http\.request\.header\.Origin\} != "" && '
                     r'\{http\.request\.header\.Origin\} != "https://" \+ \{http\.request\.hostport\}`', code)
    assert re.search(r"^\s*request_header @foreign_origin Origin null\s*$", code, re.M)  # never a site origin
    # file order is run order: the foreign check must read the browser's Origin before the same-origin rewrite
    assert code.index("request_header @foreign_origin") < code.index("request_header @same_origin")
