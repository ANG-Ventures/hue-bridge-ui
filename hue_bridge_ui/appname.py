"""The application name this build registers its bridge keys under, and the ones it recognises as its own.

A Hue key is minted with a `devicetype` of `<application>#<device>`; the bridge lists it under that name in
`config.whitelist`. This build registers `hue_bridge_ui#web` (setup), `hue_bridge_ui#sched` (the schedule key) and
`hue_bridge_ui#canary` (the test identity), and only ever WRITES that application name.

    HUE_BRIDGE_UI_EXTRA_APP_NAMES   whitelist application names an earlier install registered its keys under,
                                    comma-separated; recognised on READ as this app's own (re-read on every call).

Recognition decides: which whitelist tokens an offline dump counts as ours, the owner label a rule gets, the
importer's refusal to adopt what our own canary/web/sched keys made, and, in the engine, which keys see raw
owners and may delete a whitelist entry. Ownership of a resource itself is the configured key plus the `ha:` tag
and the receipts, never this name, so a house installed under an earlier name stays this install's own either way.
"""

from __future__ import annotations

import os
from collections.abc import Mapping

__all__ = ["APP_NAME", "EXTRA_APP_NAMES_ENV", "app_names", "devicetype", "is_ours"]

APP_NAME = "hue_bridge_ui"
EXTRA_APP_NAMES_ENV = "HUE_BRIDGE_UI_EXTRA_APP_NAMES"


def devicetype(label: str) -> str:
    """The devicetype this build registers a key under: `hue_bridge_ui#<label>`."""
    return f"{APP_NAME}#{label}"


def app_names(env: Mapping[str, str] | None = None) -> frozenset[str]:
    """`APP_NAME` plus `HUE_BRIDGE_UI_EXTRA_APP_NAMES` (blank entries dropped)."""
    e = os.environ if env is None else env
    extra = (e.get(EXTRA_APP_NAMES_ENV) or "").split(",")
    return frozenset({APP_NAME} | {x.strip() for x in extra if x.strip()})


def is_ours(name: str, label: str | None = None, env: Mapping[str, str] | None = None) -> bool:
    """`name` is `<one of app_names()>#<device>` (and `<device>` == `label` when given)."""
    app, sep, dev = name.partition("#")
    return bool(sep) and app in app_names(env) and (label is None or dev == label)
