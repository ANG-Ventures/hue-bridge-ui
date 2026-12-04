"""The ONE mutating HTTP session. Constructible only from inside `hue_bridge_ui.writer`.

`MutatingSession(...)` called from any module outside the `hue_bridge_ui.writer` package raises
`TypeError` (the caller's module name is checked at construction). Everything else in the
app holds a `ReadOnlyBridgeClient`, which has no mutating method at all.

The raw key lives in a name-mangled attribute of this object and in the read-only client
it is paired with; every response body is tokenised by that client before it is returned, so nothing this session hands back carries key text.
"""

from __future__ import annotations

import json
import re
import ssl
import sys
from pathlib import Path
from typing import Any

import httpx

from hue_bridge_ui.bridge.client import DEFAULT_CA, BridgeError, ReadOnlyBridgeClient, bridge_ssl_context, check_peer, hmac8
from hue_bridge_ui.core.refs import embed_violations, schedule_command_locator

__all__ = ["BridgeRejected", "EmbedRefused", "MutatingSession"]

_SCHEDULE_PATH = re.compile(r"^/schedules(/[0-9]{1,32})?$")

_ALLOWED_PACKAGE = "hue_bridge_ui.writer"


class BridgeRejected(BridgeError):
    """The bridge answered a mutation with an error envelope (body tokenised)."""

    def __init__(self, method: str, path: str, body: Any) -> None:
        super().__init__(f"{method} {path}: {json.dumps(body)[:300]}")
        self.body = body


class EmbedRefused(BridgeError):
    """EMBED_REFUSED: a schedule body carried key-bearing text outside the located
    `command.address`, or a generation this session holds no key for. Refused before a byte left."""

    def __init__(self, reasons: list[str]) -> None:
        super().__init__("EMBED_REFUSED: " + "; ".join(reasons))
        self.reasons = reasons


class MutatingSession:
    """PUT/POST/DELETE for one bridge with one key. Paths are key-less (`/lights/8/state`)."""

    def __init__(self, reader: ReadOnlyBridgeClient, key_path: Path | str, *, ca_path: Path = DEFAULT_CA,
                 port: int = 443, host: str | None = None, timeout: float = 10.0,
                 sched_keys: tuple[Path | str, ...] = (), salt: bytes = b"") -> None:
        caller = sys._getframe(1).f_globals.get("__name__", "")
        if not (caller == _ALLOWED_PACKAGE or caller.startswith(_ALLOWED_PACKAGE + ".")):
            raise TypeError(f"MutatingSession may only be constructed inside {_ALLOWED_PACKAGE} (caller {caller!r})")
        self.bridge_id = reader.bridge_id
        self._reader = reader
        self.__key = Path(key_path).read_text(encoding="utf-8").strip()
        if not self.__key:
            raise BridgeError(f"{self.bridge_id}: empty key file")
        # `hue_bridge_ui#sched` generations: hmac8 -> raw key, substituted ONLY into the located
        # `command.address` of a schedule create/modify body
        self.__sched: dict[str, str] = {}
        for p in sched_keys:
            raw = Path(p).read_text(encoding="utf-8").strip()
            if raw:
                self.__sched[hmac8(raw, salt)] = raw
        self._base = f"https://{host or reader.ip}:{port}"
        self._sni = {"sni_hostname": self.bridge_id.lower()}
        ctx: ssl.SSLContext = bridge_ssl_context(ca_path)
        self._http = httpx.Client(verify=ctx, timeout=timeout)

    def __repr__(self) -> str:
        return f"MutatingSession(bridge_id={self.bridge_id!r})"

    __str__ = __repr__

    def close(self) -> None:
        self._http.close()

    @property
    def sched_generations(self) -> frozenset[str]:
        """The hmac8 of every `sched` generation this session holds a raw key for (never the keys)."""
        return frozenset(self.__sched)

    def _substitute(self, body: dict[str, Any]) -> dict[str, Any]:
        """The ONE raw-key substitution: refuse EMBED_REFUSED unless the body is clean, then put
        the generation's raw key into the field `core.refs.schedule_command_locator` finds."""
        bad = embed_violations(body, frozenset(self.__sched))
        if bad:
            raise EmbedRefused(bad)
        loc = schedule_command_locator(body)
        if loc is None:
            return body  # a schedule modify without a command (status/name): nothing to substitute
        out: dict[str, Any] = json.loads(json.dumps(body))
        out["command"]["address"] = f"/api/{self.__sched[loc.hmac8]}/sensors/{loc.sensor}/state"
        return out

    def send(self, method: str, path: str, body: Any = None) -> list[dict[str, Any]]:
        """Send one mutation; return the tokenised success list or raise `BridgeRejected`."""
        if method not in ("PUT", "POST", "DELETE"):
            raise ValueError(f"not a mutating method: {method}")
        if not path.startswith("/") or "/api/" in path:
            raise ValueError("path must be key-less, e.g. /lights/8/state")
        url = f"{self._base}/api/{self.__key}{path}"
        if method in ("POST", "PUT") and _SCHEDULE_PATH.match(path) and isinstance(body, dict) and \
                (method == "PUT") == (path != "/schedules"):
            body = self._substitute(body)
        try:
            resp = self._http.request(method, url, json=body, extensions=self._sni)
        except httpx.HTTPError as e:
            raise BridgeError(f"{self.bridge_id}: {type(e).__name__} on {method} {path}") from None
        check_peer(resp, self.bridge_id)
        out = self._reader.tokenise(self._reader.schedule_generations(resp.json() if resp.content else [], path))
        if resp.status_code != 200 or not isinstance(out, list) or \
                any(isinstance(x, dict) and "error" in x for x in out):
            raise BridgeRejected(method, path, out)
        return out

    def send_v2(self, method: str, path: str, body: Any = None) -> dict[str, Any]:
        """One CLIP v2 mutation: `path` is `/clip/v2/resource/...`, the key travels in the
        `hue-application-key` header. Returns the tokenised `{data, errors}` envelope. `BridgeRejected` only
        for a definite refusal (4xx carrying `errors` and no `data`: nothing landed); any other non-success
        (5xx, an unreadable body, a 2xx with `errors` beside `data`, e.g. 207) may have landed and raises
        `BridgeError`, which the caller settles from the live bridge."""
        if method not in ("PUT", "POST", "DELETE"):
            raise ValueError(f"not a mutating method: {method}")
        if not path.startswith("/clip/v2/resource/"):
            raise ValueError("v2 path must be /clip/v2/resource/...")
        try:
            resp = self._http.request(method, self._base + path, json=body, extensions=self._sni,
                                      headers={"hue-application-key": self.__key})
        except httpx.HTTPError as e:
            raise BridgeError(f"{self.bridge_id}: {type(e).__name__} on {method} {path}") from None
        check_peer(resp, self.bridge_id)
        try:
            out = self._reader.tokenise(resp.json() if resp.content else {})
        except ValueError:
            raise BridgeError(f"{self.bridge_id}: HTTP {resp.status_code}, not JSON, on {method} {path}") from None
        ok = 200 <= resp.status_code < 300
        if ok and isinstance(out, dict) and not out.get("errors") and isinstance(out.get("data"), list):
            return out
        if 400 <= resp.status_code < 500 and isinstance(out, dict) and out.get("errors") and not out.get("data"):
            raise BridgeRejected(method, path, out)
        raise BridgeError(f"{self.bridge_id}: HTTP {resp.status_code}, outcome unknown, on {method} {path}")
