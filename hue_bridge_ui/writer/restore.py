"""The op-bound restore capability.

A `RestoreHandle(op_id, lights)` is minted by `mint(writer, ...)` (over the BridgeWriter's own
mutating session, under its lock) when an effect op restores. It writes ONLY `lights/<N>/state` bodies built from `light_signature` keys (the keys
`restore_state` emits), only for the op's own lights, only while its `allowed()` callback says the
op is `stopping` or `reconciling`, and never after `release()`. Its writes do not go through
`DirectControl` and mint no receipt: the caller journals each one as an `effect_restore` record
under the op, so the op is the only inverse. `hue_bridge_ui.web` may not import this module
(import-linter contract in pyproject.toml).
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any

from hue_bridge_ui.writer.errors import Code, WriteRefused
from hue_bridge_ui.writer.session import BridgeRejected

if TYPE_CHECKING:
    from hue_bridge_ui.writer.writer import BridgeWriter

__all__ = ["RESTORE_KEYS", "RestoreHandle", "mint"]

log = logging.getLogger("hue_bridge_ui.writer")

# exactly what `writer.restore_state` emits
RESTORE_KEYS = frozenset({"on", "bri", "xy", "ct", "hue", "sat", "transitiontime"})


class RestoreHandle:
    def __init__(self, op_id: str, lights: frozenset[str], send: Callable[..., Any],
                 allowed: Callable[[], bool], lock: Any = None) -> None:
        self.op_id = op_id
        self.lights = frozenset(lights)
        self.__send = send
        self._lock = lock
        self._allowed = allowed
        self._released = False
        self.on_ack: Callable[[str], None] | None = None  # evidence: called per light once its PUT answered

    def write(self, light: str, body: Mapping[str, Any]) -> None:
        with self._lock if self._lock is not None else _nolock():
            self._write(light, body)

    def _recheck(self, light: str) -> None:
        """the handle's re-read-before-act, run immediately before EVERY PUT it sends (a batch
        worker included): not released, and the op still allowed to restore. Refusal raises; nothing is sent."""
        if self._released:
            raise WriteRefused(Code.HOST_OP_ACTIVE, "restore_handle_released", self.op_id)
        if not self._allowed():
            raise WriteRefused(Code.HOST_OP_ACTIVE, "restore_outside_stopping", f"{self.op_id}:{light}")

    def _notify(self, light: str) -> None:
        """The one invocation of `on_ack`; a raising callback is logged, never mistaken for the PUT failing."""
        if self.on_ack is None:
            return
        try:
            self.on_ack(light)
        except Exception as e:  # noqa: BLE001  evidence callbacks never alter a write's outcome
            log.warning("restore %s on_ack(%s) failed: %s", self.op_id, light, type(e).__name__)

    def _write(self, light: str, body: Mapping[str, Any]) -> None:
        if self._released:
            raise WriteRefused(Code.HOST_OP_ACTIVE, "restore_handle_released", self.op_id)
        if light not in self.lights:
            raise WriteRefused(Code.OWNERSHIP, "restore_light_not_in_op", light)
        if not body or set(body) - RESTORE_KEYS:
            raise WriteRefused(Code.SHAPE, "restore_body", ",".join(sorted(set(body) - RESTORE_KEYS)))
        self._recheck(light)
        self.__send("PUT", f"/lights/{light}/state", dict(body))

    def write_many(self, bodies: Mapping[str, Mapping[str, Any]]) -> dict[str, BaseException | None]:
        with self._lock if self._lock is not None else _nolock():
            return self._write_many(bodies)

    def _write_many(self, bodies: Mapping[str, Mapping[str, Any]]) -> dict[str, BaseException | None]:
        """Every light's restore at once (one round trip of latency, not N): each write passes the same checks
        as `write`; the writer's lock is held across the whole batch. Per light: None, the transport error, or a
        `WriteRefused` when that light's own `_recheck` (run inside its worker, immediately before its PUT) refused
        it: that light was not sent. A refusal before the batch raises before anything is sent."""
        from concurrent.futures import ThreadPoolExecutor
        for light, body in bodies.items():  # every check before the first send
            if self._released:
                raise WriteRefused(Code.HOST_OP_ACTIVE, "restore_handle_released", self.op_id)
            if light not in self.lights:
                raise WriteRefused(Code.OWNERSHIP, "restore_light_not_in_op", light)
            if not body or set(body) - RESTORE_KEYS:
                raise WriteRefused(Code.SHAPE, "restore_body", ",".join(sorted(set(body) - RESTORE_KEYS)))
        if not self._allowed():
            raise WriteRefused(Code.HOST_OP_ACTIVE, "restore_outside_stopping", self.op_id)

        def one(item: tuple[str, Mapping[str, Any]]) -> BaseException | None:
            try:
                self._recheck(item[0])  # per light, immediately before its own send
            except WriteRefused as e:
                return e  # not sent
            try:
                self.__send("PUT", f"/lights/{item[0]}/state", dict(item[1]), locked=True)
                self._notify(item[0])
                return None
            except BridgeRejected as e:  # the bridge answered (an error envelope): still the PUT's ack time
                self._notify(item[0])
                return e
            except Exception as e:  # noqa: BLE001  judged by the readback
                return e
        with self._lock if self._lock is not None else _nolock():
            with ThreadPoolExecutor(max_workers=max(1, len(bodies))) as ex:
                return dict(zip(bodies, ex.map(one, bodies.items()), strict=True))

    def release(self) -> None:
        with self._lock if self._lock is not None else _nolock():
            self._released = True

    def __repr__(self) -> str:
        return f"RestoreHandle(op_id={self.op_id!r}, lights={sorted(self.lights)!r})"


def mint(writer: BridgeWriter, op_id: str, lights: frozenset[str] | tuple[str, ...],
         allowed: Callable[[], bool]) -> RestoreHandle:
    """The op-bound restore capability on `writer`'s bridge (writable AND effects bridges)."""
    writer.allowlist.check_effects(writer.bridge_id)

    def send(method: str, path: str, body: Any, *, locked: bool = False) -> Any:
        if locked:  # the caller (write_many) holds writer.lock for the batch
            return writer._session.send(method, path, body)  # noqa: SLF001  the writer package's own session
        with writer.lock:
            return writer._session.send(method, path, body)  # noqa: SLF001
    return RestoreHandle(op_id, frozenset(lights), send, allowed, writer.lock)


class _nolock:
    def __enter__(self) -> None:
        return None

    def __exit__(self, *a: object) -> None:
        return None
