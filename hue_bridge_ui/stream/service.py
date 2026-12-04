"""Wiring the host-streamed engine into the product.

    open_engine(writer, journal_dir, db, env, alert)  one `StreamEngine` per bridge in writable AND effects
                                                       bridges; reconciles at open. Streaming needs the clientkey
                                                       (`HUE_BRIDGE_UI_CLIENTKEYFILE_<BRIDGEID>`); without it the engine
                                                       is recovery-only (restores are REST) and refuses `start`.
                                                       `HUE_BRIDGE_UI_STREAM_ENDPOINT_<BRIDGEID>=HOST:PORT` dials the DTLS
                                                       stream there (a UDP relay) instead of <bridge address>:2100;
                                                       a malformed value refuses startup (`stream_endpoints`)
    effects_main(argv)                                 `hue_bridge_ui effects stop --all`,
                                                       `hue_bridge_ui effects ack-failed <op> <light> --by --why` (cell 6)

`stop --all` takes each bridge's journals itself (single-instance flock), so it runs while the server is
down (deploy/rollback scripts stop the container first; SIGTERM already stopped and restored every host
op). It reconciles whatever is still open, then checks for the host family: no open op, no `ours`
configuration active, no light whose journaled restore failed (named on stderr, until a later `ok` or an operator
ack), and no op left open on an unreadable bridge (cell 2, named). Exit 0 only when that holds, 1 otherwise, 3 when a
journal is held by a running server.

`ack-failed` (cell 6, operator-only, same journal lock) journals an `operator_ack` naming who and why to
`operator_acks.jsonl`; it writes nothing to the bridge and clears that one light from the verdict. While the server
runs (the journal is held), it asks the server instead (`POST /api/write/effects/obligations/<id>/ack`).

Restore obligations: an op whose cleanup left only `failed` lights closes; each such light becomes a
durable obligation (`restore_obligations.jsonl`), outstanding until a verified-ok restore or an operator ack. It does
not block new effects on the bridge except one that includes that light (`restore_pending`). `Obligations` is the
server's in-process seam for the restore / ack routes.
"""

from __future__ import annotations

import argparse
import logging
import re
import sys
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from hue_bridge_ui.core.bridges import bridge_ids
from hue_bridge_ui.stream.engine import StreamEngine
from hue_bridge_ui.stream.journal import HostJournal, HostKind, restore_result
from hue_bridge_ui.stream.transport import DtlsStream
from hue_bridge_ui.writer.v2 import CFG, V2Writer

__all__ = ["ACKS_FILE", "OBLIGATIONS_FILE", "Obligations", "ack_failed", "append_obligation", "clientkey_path",
           "durable_restore_failures", "e9_host", "effects_main", "obligation_id", "open_engine", "operator_acks",
           "parse_obligation_id", "restore_obligations", "stop_all_verdict", "stream_endpoints"]

ACKS_FILE = "operator_acks.jsonl"
OBLIGATIONS_FILE = "restore_obligations.jsonl"

log = logging.getLogger("hue_bridge_ui.stream")


def clientkey_path(bridge_id: str, env: Mapping[str, str]) -> Path | None:
    v = env.get(f"HUE_BRIDGE_UI_CLIENTKEYFILE_{bridge_id.upper()}")
    return Path(v) if v else None


STREAM_ENDPOINT = "HUE_BRIDGE_UI_STREAM_ENDPOINT_"
_ENDPOINT = re.compile(r"^([A-Za-z0-9.-]+):([0-9]{1,5})$")


def stream_endpoints(env: Mapping[str, str]) -> dict[str, tuple[str, int]]:
    """Every `HUE_BRIDGE_UI_STREAM_ENDPOINT_<BRIDGEID>=HOST:PORT` (IPv4 host or name, UDP port), keyed by bridge id.
    Unset: the bridge address, port 2100. Any malformed key or value raises `ValueError` (startup refuses)."""
    out: dict[str, tuple[str, int]] = {}
    for k, v in env.items():
        if not k.startswith(STREAM_ENDPOINT):
            continue
        bid = k[len(STREAM_ENDPOINT):]
        m = _ENDPOINT.match(v.strip())
        if not bridge_ids(bid, k) or not m or not 0 < int(m[2]) < 65536:
            raise ValueError(f"{k}: {v!r} is not HOST:PORT")
        out[bid.upper()] = (m[1], int(m[2]))
    return out


def open_engine(writer: Any, journal_dir: Path, db: Path, env: Mapping[str, str],
                alert: Callable[[str, str, str], None] | None = None, *, reconcile_at_open: bool = True,
                **engine_kw: Any) -> tuple[V2Writer, StreamEngine] | None:
    """None when the bridge is not a writable effects bridge. No clientkey: the journal still opens and every op a
    dead process left is reconciled (an outstanding restore is never skipped), but `start` refuses. `engine_kw`
    reaches `StreamEngine` (a test build passes its fault transport wrapper and kill boundary here)."""
    bid = writer.bridge_id
    if bid not in writer.allowlist.effects or bid not in writer.allowlist.writable:
        return None
    ck = clientkey_path(bid, env)
    host, port = stream_endpoints(env).get(bid, (writer.reader.ip, 2100))  # malformed: raises before the journal opens
    wrap = engine_kw.pop("transport_wrap", None)
    factory: Callable[[], Any] | None = None
    v2 = V2Writer.open(writer, journal_dir, db)  # recovery needs the journal, never the clientkey
    try:
        if ck is not None:
            from hue_bridge_ui.bridge.client import keyfile_from_env
            try:
                identity = keyfile_from_env(bid, env).read_text(encoding="utf-8").strip()  # PSK identity
                psk = bytes.fromhex(ck.read_text(encoding="utf-8").strip())
            except (OSError, ValueError) as e:  # missing / unreadable / malformed: recovery only, starts refused
                log.warning("effects on %s: clientkey unusable (%s); recovery only, starts refused", bid,
                            type(e).__name__)
            else:
                def dtls() -> DtlsStream:
                    return DtlsStream(host, identity, psk, port)
                factory = wrap(dtls) if wrap else dtls
        else:
            log.warning("effects on %s: no clientkey mounted; recovery only, starts refused", bid)
        eng = StreamEngine(v2, app_id=writer.reader.application_id(), transport_factory=factory, alert=alert,
                           **engine_kw)
        done = eng.reconcile() if reconcile_at_open else []
        if done:
            log.warning("effects reconciler closed %d op(s) on %s: %s", len(done), bid, ",".join(done))
    except BaseException:
        v2.close()
        raise
    return v2, eng


def e9_host(eng: StreamEngine) -> list[str]:
    """host family: what is still running (empty = holds)."""
    bad = [f"open op {o['op_id']}" for o in eng.v2.store.open_ops(eng.bridge_id)]
    try:
        cfgs = eng._configs()
    except Exception as e:  # noqa: BLE001  unreadable is never "nothing is running"
        return bad + [f"configurations unreadable ({type(e).__name__})"]
    for c in cfgs:
        if c.get("status") == "active" and eng.v2.store.lookup(eng.bridge_id, CFG, str(c["id"])) is not None:
            bad.append(f"ours configuration {c['id']} active")
    return bad


def durable_restore_failures(eng: StreamEngine) -> list[tuple[str, str]]:
    """(op, light) on this bridge whose LAST journaled restore is `failed`, finished op or not (the
    reconciler skips a light that already has a record, so a failure journaled before a kill is never retried;
    only a later `ok` for that light clears it)."""
    last: dict[tuple[str, str], tuple[str, int]] = {}
    mine: set[str] = set()
    for rec in eng.v2.journal.records():
        q = rec.payload
        if rec.kind is HostKind.effect_intent and q.get("bridge_id") == eng.bridge_id:
            mine.add(str(q.get("op_id")))
        elif rec.kind is HostKind.effect_restore:
            key = (str(q.get("op_id")), str(q.get("light")))
            previous, seq = last.get(key, ("", -1))
            observed = str(q.get("result"))
            result = restore_result(previous, observed, cancelled_unsent=q.get("cancelled_unsent") is True)
            last[key] = (result, rec.seq if observed in ("failed", "ok") else seq)
    acked = operator_acks(eng)
    restored = {(str(e.get("op_id")), str(e.get("light"))) for e in obligation_events(eng) if e.get("event") == "restored"}
    return [k for k, (v, seq) in last.items()
            if v == "failed" and k[0] in mine and seq > acked.get(k, -1) and k not in restored]


def obligation_id(op_id: str, light: str) -> str:
    return f"{op_id}-{light}"


def parse_obligation_id(oid: str) -> tuple[str, str]:
    op_id, sep, light = oid.rpartition("-")
    if not sep or not op_id.startswith("op_") or not light.isdigit():
        raise ValueError(f"not an obligation id: {oid!r}")
    return op_id, light


def _obligations_path(eng: StreamEngine) -> Path:
    return eng.v2.journal.path.parent / OBLIGATIONS_FILE


def obligation_events(eng: StreamEngine) -> list[Mapping[str, Any]]:
    """This bridge's `restore_obligation` records, in order."""
    if not _obligations_path(eng).exists():
        return []
    j = HostJournal(_obligations_path(eng), forbid=eng.v2.journal._forbid)
    try:
        return [r.payload for r in j.records()
                if r.kind is HostKind.restore_obligation and r.payload.get("bridge_id") == eng.bridge_id]
    finally:
        j.close()


def append_obligation(eng: StreamEngine, payload: Mapping[str, Any]) -> None:
    j = HostJournal(_obligations_path(eng), forbid=eng.v2.journal._forbid)
    try:
        j.append(HostKind.restore_obligation, {**payload, "bridge_id": eng.bridge_id, "at": round(eng._now(), 3)})
    finally:
        j.close()


def restore_obligations(eng: StreamEngine) -> list[dict[str, Any]]:
    """Outstanding obligations: a failed, unacked, unrestored light of a CLOSED op on this bridge. A failed light of
    an op still in cleanup is that op's own worklist, not an obligation yet."""
    readback: dict[tuple[str, str], Any] = {}
    outcome: dict[tuple[str, str], str] = {}
    for e in obligation_events(eng):
        if e.get("event") in ("opened", "retry_failed"):
            readback[(str(e.get("op_id")), str(e.get("light")))] = e.get("readback")
        if e.get("event") == "opened":  # `unknown_owner` (a disconnected light matching no sent frame) or failed
            outcome[(str(e.get("op_id")), str(e.get("light")))] = str(e.get("outcome") or "failed")
    out = []
    for op_id, light in durable_restore_failures(eng):
        op = eng.v2.store.op(op_id)
        if op is None or op.get("state") != "closed":
            continue
        out.append({"id": obligation_id(op_id, light), "op_id": op_id, "light": light, "bridge_id": eng.bridge_id,
                    "pre_image": (op.get("pre_images") or {}).get(light), "readback": readback.get((op_id, light)),
                    "outcome": outcome.get((op_id, light), "failed")})
    return out


def _acks_path(eng: StreamEngine) -> Path:
    return eng.v2.journal.path.parent / ACKS_FILE


def operator_acks(eng: StreamEngine) -> dict[tuple[str, str], int]:
    """(op, light) an operator acked on this bridge (cell 6), read from the durable acks journal."""
    if not _acks_path(eng).exists():
        return {}
    j = HostJournal(_acks_path(eng), forbid=eng.v2.journal._forbid)
    try:
        return {(str(r.payload.get("op_id")), str(r.payload.get("light"))): int(r.payload["through_seq"])
                for r in j.records() if r.kind is HostKind.operator_ack and r.payload.get("bridge_id") == eng.bridge_id}
    finally:
        j.close()


def ack_failed(eng: StreamEngine, op_id: str, light: str, by: str, why: str) -> None:
    """cell 6: journal an operator ack for ONE failed restore. No bridge write. Refused unless (op, light) is a failed
    restore the verdict currently names, and unless who and why are given."""
    if not by.strip() or not why.strip():
        raise ValueError("ack-failed needs --by and --why")
    with eng.w.lock:  # live cleanup writes under the writer lock; an ack never races its restore PUT
        if (op_id, light) not in durable_restore_failures(eng):
            raise ValueError(f"op {op_id} light {light} has no unacked failed restore on {eng.bridge_id}")
        op = eng.v2.store.op(op_id)
        if op is None or op.get("state") != "closed" or op_id in eng._runs:  # an open op's failure is its worklist
            raise ValueError(f"op {op_id} is still in cleanup on {eng.bridge_id}; ack once it has closed")
        _append_ack(eng, op_id, light, by, why)


def _append_ack(eng: StreamEngine, op_id: str, light: str, by: str, why: str) -> None:
    j = HostJournal(_acks_path(eng), forbid=eng.v2.journal._forbid)
    try:
        j.append(HostKind.operator_ack, {"op_id": op_id, "light": light, "bridge_id": eng.bridge_id,
                                         "by": by.strip(), "why": why.strip(), "through_seq": eng.v2.journal.head[0],
                                         "at": round(eng._now(), 3)})
    finally:
        j.close()


class Obligations:
    """The server's restore / ack seam over every effects bridge (`hue_bridge_ui.web` never imports the engine: the runtime
    hands this object in). Ack and retry run IN-SERVER, under each engine's lock."""

    def __init__(self, engines: Mapping[str, StreamEngine]) -> None:
        self._engines = dict(engines)

    def obligations(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for eng in self._engines.values():
            with eng._lock:
                out += restore_obligations(eng)
        return out

    def _find(self, oid: str) -> tuple[StreamEngine, str, str] | None:
        try:
            op_id, light = parse_obligation_id(oid)
        except ValueError:
            return None
        for eng in self._engines.values():
            if eng.v2.store.op(op_id) is not None and (op_id, light) in durable_restore_failures(eng):
                return eng, op_id, light
        return None

    def bridge_of(self, oid: str) -> str | None:
        hit = self._find(oid)
        return hit[0].bridge_id if hit else None

    def restore(self, oid: str, principal: str) -> dict[str, Any]:
        hit = self._find(oid)
        if hit is None:
            raise KeyError(oid)
        eng, op_id, light = hit
        return eng.restore_obligation(op_id, light, principal)

    def ack(self, oid: str, principal: str, why: str) -> None:
        hit = self._find(oid)
        if hit is None:
            raise KeyError(oid)
        eng, op_id, light = hit
        with eng._lock:
            ack_failed(eng, op_id, light, principal, why)


def stop_all_verdict(eng: StreamEngine) -> list[str]:
    """`stop --all`'s exit verdict: (`e9_host`), every light whose journaled restore failed and is not acked, by
    name (closure alone is not cleanup), and every op left open on an unreadable bridge
    (cell 2)."""
    return (e9_host(eng)
            + [f"restore failed: op {op} light {lid}" for op, lid in durable_restore_failures(eng)]
            + [f"op {op}: bridge unreadable; will retry" for op in sorted(eng.retrying)])


def disabled_bridge_debt(settings: Any, served: set[str]) -> list[str]:
    """a configured bridge whose host journal is NOT served by an engine (removed from the writable or
    effects allowlist) can still hold an open op or a failed restore. Read its journal (no lock, no bridge IO) and
    name the debt: it cannot be cleaned under the current configuration, so the verdict fails."""
    from hue_bridge_ui.stream.journal import HOST_OPS_FILE
    out: list[str] = []
    for spec in settings.bridges:
        bid = spec.bridge_id
        path = settings.journal_dir / bid / HOST_OPS_FILE
        if bid in served or not path.exists():
            continue
        try:
            recs = _read_records(path)
            acked = _read_acks(path.parent / ACKS_FILE, bid)
            restored = _read_restored(path.parent / OBLIGATIONS_FILE, bid)
        except (OSError, ValueError) as e:
            out.append(f"{bid}: host journal unreadable ({type(e).__name__}); effects disabled, cannot clean up")
            continue
        state: dict[str, str] = {}
        last: dict[tuple[str, str], tuple[str, int]] = {}
        for rec in recs:
            q = rec.payload
            op_id = str(q.get("op_id"))
            if rec.kind is HostKind.effect_intent and str(q.get("bridge_id", bid)).upper() == bid:
                state[op_id] = "intent"
            elif op_id in state and rec.kind is HostKind.effect_state:
                state[op_id] = str(q.get("state"))
            elif op_id in state and rec.kind is HostKind.effect_closed:
                state[op_id] = "closed"
            elif op_id in state and rec.kind is HostKind.effect_restore:
                key = (op_id, str(q.get("light")))
                prev, seq = last.get(key, ("", -1))
                observed = str(q.get("result"))
                last[key] = (restore_result(prev, observed, cancelled_unsent=q.get("cancelled_unsent") is True),
                             rec.seq if observed in ("failed", "ok") else seq)
        out += [f"{bid}: open op {op} (effects disabled on this bridge; cannot clean up)"
                for op, st in state.items() if st != "closed"]
        out += [f"{bid}: restore failed: op {op} light {lid} (effects disabled on this bridge)"
                for (op, lid), (v, seq) in last.items()
                if v == "failed" and seq > acked.get((op, lid), -1) and (op, lid) not in restored]
    return out


def _read_records(path: Path) -> list[Any]:
    from hue_bridge_ui.stream.journal import _rec_from_json, verify_host_chain
    if not path.exists():
        return []
    recs = [_rec_from_json(x) for x in path.read_text(encoding="utf-8").split("\n") if x.strip()]
    verify_host_chain(recs)
    return recs


def _read_acks(path: Path, bid: str) -> dict[tuple[str, str], int]:
    return {(str(r.payload.get("op_id")), str(r.payload.get("light"))): int(r.payload["through_seq"])
            for r in _read_records(path) if r.kind is HostKind.operator_ack and r.payload.get("bridge_id") == bid}


def _read_restored(path: Path, bid: str) -> set[tuple[str, str]]:
    return {(str(r.payload.get("op_id")), str(r.payload.get("light"))) for r in _read_records(path)
            if r.kind is HostKind.restore_obligation and r.payload.get("bridge_id") == bid
            and r.payload.get("event") == "restored"}


def ack_via_server(settings: Any, op_id: str, light: str, by: str, why: str, *,
                   connect: Callable[[], Any] | None = None) -> int:
    """`ack-failed` while the server holds the journals: `POST /api/write/effects/obligations/<id>/ack` on the
    configured listener, through the same front door as a browser (shared secret, principal = `--by`, same-origin
    Origin, the process CSRF token from `GET /api/csrf`). 0 acked, 2 refused (the server's words on stderr)."""
    import http.client
    import json
    import socket

    from hue_bridge_ui.web.app import CSRF_HEADER, PRINCIPAL_HEADER, SECRET_HEADER

    def default_connect() -> http.client.HTTPConnection:
        ln = settings.listen
        if ln.unix is not None:
            class Unix(http.client.HTTPConnection):
                def connect(self) -> None:
                    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                    s.settimeout(60.0)
                    s.connect(str(ln.unix))
                    self.sock = s
            return Unix("localhost", timeout=60.0)
        host = "127.0.0.1" if ln.host in ("0.0.0.0", "") else ln.host
        return http.client.HTTPConnection(host, ln.port, timeout=60.0)

    if not by.strip() or not why.strip():
        print("effects ack-failed: needs --by and --why", file=sys.stderr)
        return 2
    vhost = sorted(settings.allowed_hosts)[0]
    base = {"Host": vhost, SECRET_HEADER: settings.secret().decode(), PRINCIPAL_HEADER: by.strip()}

    def call(method: str, path: str, body: Any = None, extra: Mapping[str, str] | None = None) -> tuple[int, Any]:
        conn = (connect or default_connect)()
        try:
            data = None if body is None else json.dumps(body).encode()
            conn.request(method, path, body=data, headers={**base, **(extra or {}),
                                                         **({"Content-Type": "application/json"} if data else {})})
            resp = conn.getresponse()
            raw = resp.read()
        finally:
            conn.close()
        try:
            return resp.status, json.loads(raw or b"{}")
        except ValueError:
            return resp.status, {}

    st, doc = call("GET", "/api/csrf")
    if st != 200 or not isinstance(doc, dict) or "csrf" not in doc:
        print(f"effects ack-failed: server refused ({st} {doc.get('error') if isinstance(doc, dict) else ''}); "
              f"--by must be a configured principal", file=sys.stderr)
        return 2
    oid = obligation_id(op_id, light)
    st, doc = call("POST", f"/api/write/effects/obligations/{oid}/ack", {"why": why.strip()},
                   {"Origin": f"https://{vhost}", CSRF_HEADER: str(doc["csrf"])})
    if st == 200:
        print(f"effects ack-failed: op {op_id} light {light} acked by {by.strip()} (in-server)")
        return 0
    words = doc.get("words") or doc.get("reason") or doc.get("error") if isinstance(doc, dict) else ""
    print(f"effects ack-failed: server refused ({st}): {words}", file=sys.stderr)
    return 2


def effects_main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="hue_bridge_ui effects")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sp = sub.add_parser("stop", help="stop every running effect and restore its lights")
    sp.add_argument("--all", action="store_true", required=True)
    ak = sub.add_parser("ack-failed", help="operator: clear one failed restore from the stop-all verdict (no write)")
    ak.add_argument("op")
    ak.add_argument("light")
    ak.add_argument("--by", required=True, help="who acknowledges it")
    ak.add_argument("--why", required=True, help="why it is safe to leave that light as it is")
    args = ap.parse_args(argv)
    from hue_bridge_ui.config import load
    from hue_bridge_ui.runtime import Runtime
    settings = load()
    rt = Runtime(settings)
    try:
        try:
            rt.open_writers(reconcile_effects=args.cmd != "ack-failed")
        except (OSError, RuntimeError) as e:  # JournalLocked / the host journal's flock: a server owns it
            if args.cmd == "ack-failed":  # the server is up, so the ack runs in it
                return ack_via_server(settings, args.op, args.light, args.by, args.why)
            print(f"effects stop --all: journal held ({type(e).__name__}); stop the server first", file=sys.stderr)
            return 3
        if args.cmd == "ack-failed":
            for bid, (_, eng) in rt.effects.items():
                if (args.op, args.light) in durable_restore_failures(eng):
                    ack_failed(eng, args.op, args.light, args.by, args.why)
                    print(f"effects ack-failed: {bid} op {args.op} light {args.light} acked by {args.by}")
                    return 0
            print(f"effects ack-failed: no unacked failed restore for op {args.op} light {args.light}", file=sys.stderr)
            return 2
        bad: list[str] = []
        from hue_bridge_ui.backend.hue_v1_rules import HueV1RulesBackend
        from hue_bridge_ui.control.sequence import SequenceService
        sequences = SequenceService(HueV1RulesBackend(rt.writers), {b: e for b, (_, e) in rt.effects.items()})
        try:
            sequences.stop_all()
        except Exception as e:
            bad.append(f"sequence cleanup failed: {type(e).__name__}: {e}")
        for bid, (_, eng) in rt.effects.items():
            eng.stop_all("system:stop-all")
            bad += [f"{bid}: {x}" for x in stop_all_verdict(eng)]
        bad += disabled_bridge_debt(settings, set(rt.effects))  # read only, never a write
        # a bridge whose effects could not open (its /auth/v1 failed) may still run a sequence
        bad += [f"{bid}: effects unavailable ({why}); its sequences were not stopped"
                for bid, why in sorted(rt.effects_unavailable.items())]
        for line in bad:
            print(line, file=sys.stderr)
        print(f"effects stop --all: {len(rt.effects)} bridge(s), stop check {'holds' if not bad else 'FAILS'}")
        return 0 if not bad else 1
    finally:
        rt.close(stop_effects=args.cmd != "ack-failed")  # an ack never stops or restores an op
