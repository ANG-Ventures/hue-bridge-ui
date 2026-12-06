"""Add-on mode (`HUE_BRIDGE_UI_INGRESS=1`, Home Assistant ingress): the path prefix and the supervisor door's constants.

Under ingress, HA serves the add-on at `/api/hassio_ingress/<token>/` and the Supervisor proxies each request to the
add-on with the prefix STRIPPED from the path; Core sets `X-Ingress-Path: /api/hassio_ingress/<token>` (it overwrites
any client value) and the Supervisor sets `X-Remote-User-Id/-Name` from the HA session (it drops client copies).
The app's routes therefore stay at `/`; only the URLs it WRITES (links, assets, redirects, the JS fetch/EventSource
base) need the prefix. `PREFIX` holds it for the request being served; `u(path)` prepends it.
"""

from __future__ import annotations

import re
from contextvars import ContextVar

__all__ = ["INGRESS_PATH_RE", "PREFIX", "SUPERVISOR", "u"]

# The Supervisor's address on the hassio docker network: every ingress request arrives from it.
SUPERVISOR = "172.30.32.2"
# What Core sends; anything else is refused (the prefix lands in HTML attributes and Location headers).
INGRESS_PATH_RE = re.compile(r"/api/hassio_ingress/[A-Za-z0-9_-]{8,128}")
PREFIX: ContextVar[str] = ContextVar("hue_bridge_ui_prefix", default="")


def u(path: str) -> str:
    """`path` (an absolute app path, `/devices`) as the browser must request it: under ingress, prefixed."""
    return PREFIX.get() + path if path.startswith("/") else path
