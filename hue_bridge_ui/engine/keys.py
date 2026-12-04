"""The engine's identity contract: the Hue bridge's, so Hue Bridge UI's tokeniser,
`mint_identity.py` and `rekey_schedules.py` run against the engine unchanged.

`engine-keys.json` (0600, its own file in the engine state dir; never in `engine.db`, its journal,
`fires/` or a backup) holds `{key_id: {username, devicetype, created}}`. Everything else in the
engine stores the 8-hex `key_id`, never the username. Requests authenticate by exact username
match (constant-time compare).

Rendering: a `key_id` is shown as its raw username only to a requester whose devicetype is one
of Hue Bridge UI's own (`hue_bridge_ui#web`, `hue_bridge_ui#sched`, or the same labels under a name in
`HUE_BRIDGE_UI_EXTRA_APP_NAMES`: `hue_bridge_ui.appname`); every other requester sees `opaque:<key_id>`.
"""

from __future__ import annotations

import hmac
import json
import os
import secrets
import string
import time
from dataclasses import dataclass
from pathlib import Path

from hue_bridge_ui.appname import app_names, devicetype, is_ours

__all__ = ["HUE_BRIDGE_UI_DEVICETYPES", "KeyStore", "Principal", "WHITELIST_DELETE_PREFIX", "may_delete_whitelist"]

HUE_BRIDGE_UI_DEVICETYPES = frozenset({devicetype("web"), devicetype("sched")})
WHITELIST_DELETE_PREFIX = devicetype("web")  # the v0.2 rekey caller; the only key that may DELETE a whitelist entry


def may_delete_whitelist(dt: str) -> bool:
    """`dt` starts with `<app>#web` for this app's name or one in HUE_BRIDGE_UI_EXTRA_APP_NAMES."""
    return any(dt.startswith(f"{app}#web") for app in app_names())
_ALNUM = string.ascii_letters + string.digits


@dataclass(frozen=True, slots=True)
class Principal:
    key_id: str
    devicetype: str

    @property
    def sees_raw(self) -> bool:
        return is_ours(self.devicetype, "web") or is_ours(self.devicetype, "sched")


class KeyStore:
    """The keys file. Reads it once; every change rewrites it atomically (0600)."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._keys: dict[str, dict[str, str]] = {}
        if self.path.exists():
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            self._keys = {str(k): {f: str(v[f]) for f in ("username", "devicetype", "created")}
                          for k, v in raw.items()}

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, json.dumps(self._keys, sort_keys=True).encode("utf-8"))
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, self.path)
        os.chmod(self.path, 0o600)

    def mint(self, devicetype: str) -> tuple[str, str]:
        """A new whitelist entry; returns `(key_id, username)`. The username is returned once."""
        key_id = secrets.token_hex(4)
        while key_id in self._keys:
            key_id = secrets.token_hex(4)
        username = "".join(secrets.choice(_ALNUM) for _ in range(40))
        self._keys[key_id] = {"username": username, "devicetype": devicetype,
                              "created": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime())}
        self._save()
        return key_id, username

    def authenticate(self, username: str) -> Principal | None:
        found: Principal | None = None
        for kid, e in self._keys.items():  # every entry compared: no early exit on a match
            if hmac.compare_digest(e["username"].encode(), username.encode()):
                found = Principal(kid, e["devicetype"])
        return found

    def by_username(self, username: str) -> str | None:
        p = self.authenticate(username)
        return None if p is None else p.key_id

    def revoke(self, key_id: str) -> bool:
        if key_id not in self._keys:
            return False
        del self._keys[key_id]
        self._save()
        return True

    def ids(self) -> list[str]:
        return sorted(self._keys)

    def devicetype(self, key_id: str) -> str | None:
        e = self._keys.get(key_id)
        return None if e is None else e["devicetype"]

    def render(self, key_id: str, viewer: Principal) -> str:
        """What `viewer` sees for `key_id` (an `owner`, a whitelist key)."""
        e = self._keys.get(key_id)
        if viewer.sees_raw and e is not None:
            return e["username"]
        return f"opaque:{key_id}"

    def whitelist(self, viewer: Principal) -> dict[str, dict[str, str]]:
        return {self.render(k, viewer): {"name": e["devicetype"], "create date": e["created"],
                                         "last use date": e["created"]} for k, e in sorted(self._keys.items())}

    def redact(self, text: str) -> str:
        """Every username in `text` replaced by its key_id (the access log, any engine log line)."""
        for kid, e in self._keys.items():
            text = text.replace(e["username"], kid)
        return text
