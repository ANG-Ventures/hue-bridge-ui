"""The engine's MQTT side: the ONE publish door and the transport seam.

`Publisher.send` is the only way the engine puts a message on the broker. It permits exactly
`<base>/<ieee>/set` and `<base>/<ieee>/get` for a LIGHT in the engine's device table (IEEE address
topics, so a `/` in a friendly name cannot change the shape), with `/set` body keys from
`Z2M_SET_KEYS`, and only while the engine is on and its transport gate is open. Everything else
(any topic under `<base>/bridge/`, a sensor, an unknown device, another key) is refused, counted
(`publish_refused`) and alerted LOUD (`PUBLISH_REFUSED`). `Publisher(...)` constructed outside
`hue_bridge_ui.engine.mqtt` raises `TypeError` (the `MutatingSession` guard).

The broker ACL for the engine's user is generated from the same constant: `acl_lines(base)`.

`Transport` is the subset of a paho client the engine uses; `PahoTransport` is the production one
(MQTT 3.1.1, `clean_session=True` on every connect, QoS 1 subscribe, QoS 0 publish), and the offline
tests inject `tests/engine/fake_z2m.FakeBroker`.
"""

from __future__ import annotations

import collections
import json
import re
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Protocol

__all__ = ["DEFAULT_BASE", "Message", "PahoTransport", "Publisher", "Transport", "Z2M_SET_KEYS", "acl_lines",
           "ieee_topic"]

DEFAULT_BASE = "zigbee2mqtt"
SENT_KEEP = 1000
Z2M_SET_KEYS = frozenset({"state", "brightness", "color_temp", "color", "transition", "effect"})
_ALLOWED_MODULE = "hue_bridge_ui.engine.mqtt"
_IEEE = re.compile(r"^0x[0-9a-f]{16}$")


def ieee_topic(base: str, ieee: str, verb: str) -> str:
    return f"{base}/{ieee}/{verb}"


def acl_lines(base: str = DEFAULT_BASE, user: str = "engine") -> list[str]:
    """The mosquitto ACL block for the engine's broker user: read the Z2M tree, write only per-device
    `set`/`get`. Generated, never hand-edited; CI diffs the committed bench file against this."""
    return [f"user {user}", f"topic read {base}/#", f"topic write {base}/+/set", f"topic write {base}/+/get"]


@dataclass(frozen=True, slots=True)
class Message:
    topic: str
    payload: bytes
    retain: bool = False
    dup: bool = False
    qos: int = 0


class Transport(Protocol):
    """What the engine needs from an MQTT client."""

    def connect(self, on_message: Callable[[Message], None], on_state: Callable[[bool], None]) -> None: ...

    def publish(self, topic: str, payload: bytes) -> bool: ...

    def close(self) -> None: ...


class Publisher:
    """THE publish door. `allowed()` answers whether the engine may actuate right now (the kill
    switch and the transport gate); `is_light(ieee)` answers whether the device is a light in the
    engine's table."""

    def __init__(self, transport: Transport, *, base: str, allowed: Callable[[str], str | None],
                 is_light: Callable[[str], bool], alert: Callable[[str, str], None]) -> None:
        caller = sys._getframe(1).f_globals.get("__name__", "")
        if not (caller == _ALLOWED_MODULE or caller.startswith("hue_bridge_ui.engine.")):
            raise TypeError(f"Publisher may only be constructed inside hue_bridge_ui.engine (caller {caller!r})")
        self._t = transport
        self.base = base
        self._allowed = allowed
        self._is_light = is_light
        self._alert = alert
        self.refused = 0
        # (topic, body) of the last SENT_KEEP sends: a bounded diagnostic window, not an audit log (fires/ is that)
        self.sent: collections.deque[tuple[str, dict[str, Any]]] = collections.deque(maxlen=SENT_KEEP)
        self.sent_total = 0

    def _shape(self, topic: str, body: Mapping[str, Any]) -> str | None:
        """Why `topic`/`body` is not a permitted shape, or None."""
        prefix = self.base + "/"  # the base may itself be hierarchical (`home/zigbee2mqtt`)
        if not topic.startswith(prefix):
            return "topic_shape"
        parts = topic[len(prefix):].split("/")
        if len(parts) != 2:
            return "topic_shape"
        ieee, verb = parts[0], parts[1]
        if ieee == "bridge" or not _IEEE.match(ieee):
            return "not_a_device_topic"
        if verb not in ("set", "get"):
            return "verb"
        if not self._is_light(ieee):
            return "not_a_light"
        if verb == "set":
            extra = sorted(set(body) - Z2M_SET_KEYS)
            if extra or not body:
                return f"set_keys:{extra}"
        return None

    def send(self, topic: str, body: Mapping[str, Any]) -> str:
        """`ok`, `refused` (shape or gate) or `dropped` (the transport would not take it)."""
        why = self._shape(topic, body)
        if why is None:
            why = self._allowed(topic.rsplit("/", 1)[-1])
        if why is not None:
            self.refused += 1
            self._alert("PUBLISH_REFUSED", f"{topic}: {why}")
            return "refused"
        ok = self._t.publish(topic, json.dumps(dict(body), sort_keys=True).encode())
        if ok:
            self.sent.append((topic, dict(body)))
            self.sent_total += 1
        return "ok" if ok else "dropped"


class PahoTransport:
    """paho-mqtt 2.x on its own network thread. Every callback only hands a `Message` on."""

    def __init__(self, host: str, port: int, *, username: str | None, password: str | None, base: str,
                 client_id: str = "hue-bridge-ui-engine", check_host: Callable[[str], None] | None = None) -> None:
        self.host, self.port, self.base = host, port, base
        self._user, self._pw, self._cid = username, password, client_id
        self._check_host = check_host
        self._client: Any = None

    def connect(self, on_message: Callable[[Message], None], on_state: Callable[[bool], None]) -> None:
        import paho.mqtt.client as mqtt
        from paho.mqtt.enums import CallbackAPIVersion

        if self._check_host is not None:
            self._check_host(self.host)  # after DNS resolution, on this connect
        c = mqtt.Client(CallbackAPIVersion.VERSION2, client_id=self._cid, clean_session=True,
                        protocol=mqtt.MQTTv311)
        if self._user:
            c.username_pw_set(self._user, self._pw)

        def _on_connect(cl: Any, ud: Any, flags: Any, rc: Any, props: Any = None) -> None:
            if rc == 0:
                cl.subscribe(f"{self.base}/#", qos=1)
                on_state(True)

        def _on_disconnect(cl: Any, ud: Any, flags: Any, rc: Any, props: Any = None) -> None:
            on_state(False)

        def _on_message(cl: Any, ud: Any, m: Any) -> None:
            on_message(Message(m.topic, bytes(m.payload), bool(m.retain), bool(m.dup), int(m.qos)))

        def _on_pre_connect(cl: Any, ud: Any) -> None:
            if self._check_host is not None:
                self._check_host(self.host)  # every REconnect too

        c.on_connect, c.on_disconnect, c.on_message = _on_connect, _on_disconnect, _on_message
        c.on_pre_connect = _on_pre_connect
        c.connect_async(self.host, self.port, keepalive=30)
        c.loop_start()
        self._client = c

    def publish(self, topic: str, payload: bytes) -> bool:
        if self._client is None:
            return False
        info = self._client.publish(topic, payload, qos=0, retain=False)
        return bool(info.rc == 0)

    def close(self) -> None:
        if self._client is not None:
            self._client.loop_stop()
            self._client.disconnect()
            self._client = None
