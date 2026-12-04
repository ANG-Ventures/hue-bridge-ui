"""The DTLS transport: the only code in Hue Bridge UI that opens a stream.

`DtlsStream` is DTLS 1.2 PSK (`TLS_PSK_WITH_AES_128_GCM_SHA256`) to UDP 2100 via python-mbedtls,
imported lazily so the rest of the package never needs it. The PSK (clientkey) lives only inside
this object: it is never stored on an attribute that `repr`/`vars` would show by name, never
logged, and `repr` is fixed.

Handshake (measured on Middle): the bridge ignores the first ClientHello, and
python-mbedtls' blocking `do_handshake` never resends a lost flight. The handshake therefore runs
with a 1 s receive bound, re-enters on every timeout and flushes the queued retransmission itself.
Production has no fault hooks; tests substitute a `Transport` (`tests/harness/faulty_transport.py`).
"""

from __future__ import annotations

import socket
import time
from typing import Any, Protocol

__all__ = ["HANDSHAKE_TIMEOUT_S", "DtlsStream", "Transport", "TransportError"]

RETRANSMIT_S = 1.0
HANDSHAKE_TIMEOUT_S = 3.0  # each reconnect attempt's handshake bound (the first start gets 10 s)
START_HANDSHAKE_S = 10.0


def failure_cause(error: BaseException) -> str:
    """Structural exception chain only: library messages may contain credentials."""
    parts: list[str] = []
    seen: set[int] = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        part = type(error).__name__
        for name in ("errno", "err"):
            value = getattr(error, name, None)
            if type(value) is int:
                part += f" {name}={value}"
        if isinstance(error, TransportError) and error.diagnostic:
            part += f" ({error.diagnostic})"
        parts.append(part)
        next_error = error.__cause__ or (None if error.__suppress_context__ else error.__context__)
        if next_error is None:
            break
        error = next_error
    return " <- ".join(parts)


class TransportError(OSError):
    """The stream is gone or could not be established."""

    diagnostic = ""


class Transport(Protocol):
    def connect(self, timeout: float) -> float: ...  # handshake; returns seconds taken

    def send(self, data: bytes) -> None: ...

    def close(self) -> None: ...


class DtlsStream:
    def __init__(self, ip: str, identity: str, psk: bytes, port: int = 2100) -> None:
        from mbedtls import tls
        self._tls: Any = tls
        conf = tls.DTLSConfiguration(validate_certificates=False, ciphers=("TLS-PSK-WITH-AES-128-GCM-SHA256",),
                                     lowest_supported_version=tls.DTLSVersion.DTLSv1_2,
                                     highest_supported_version=tls.DTLSVersion.DTLSv1_2,
                                     pre_shared_key=(identity, bytes(psk)),
                                     handshake_timeout_min=RETRANSMIT_S, handshake_timeout_max=START_HANDSHAKE_S)
        self._addr = (ip, port)
        self._sock: Any = tls.ClientContext(conf).wrap_socket(socket.socket(socket.AF_INET, socket.SOCK_DGRAM),
                                                             server_hostname=None)

    def connect(self, timeout: float = START_HANDSHAKE_S) -> float:
        t0 = time.monotonic()
        tls = self._tls
        try:
            self._sock.connect(self._addr)
            self._sock.settimeout(RETRANSMIT_S)
            while True:
                try:
                    self._sock.do_handshake()
                    return time.monotonic() - t0
                except (tls.WantReadError, tls.WantWriteError, tls.HelloVerifyRequest, TimeoutError):
                    if time.monotonic() - t0 > timeout:
                        error = TransportError("DTLS handshake timed out")
                        error.diagnostic = "timeout"
                        raise error from None
                    self._flush()
                    time.sleep(0.01)
        except TransportError:
            raise
        except Exception as e:  # the library's own errors: never let a repr carry state out
            error = TransportError(f"DTLS handshake failed: {failure_cause(e)}")
            error.diagnostic = failure_cause(e)
            raise error from None
        finally:
            try:
                self._sock.settimeout(3.0)
            except Exception:  # noqa: BLE001  a socket that failed to connect
                pass

    def _flush(self) -> None:
        buf = self._sock._buffer  # noqa: SLF001  python-mbedtls exposes no public flush
        pending = buf.peek_outgoing(4096)
        if pending:
            buf.consume_outgoing(self._sock._socket.send(pending))  # noqa: SLF001

    def send(self, data: bytes) -> None:
        try:
            self._sock.send(data)
        except Exception as e:
            error = TransportError(f"DTLS send failed: {failure_cause(e)}")
            error.diagnostic = failure_cause(e)
            raise error from None

    def close(self) -> None:
        try:
            self._sock.close()
        except Exception:  # noqa: BLE001  closing a dead stream is not a finding
            pass

    def __repr__(self) -> str:
        return "DtlsStream(<psk>)"

    __str__ = __repr__
