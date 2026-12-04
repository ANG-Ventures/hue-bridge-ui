"""Test-rig executor authority. SCHEDULE: manual (launched by rig_coordinator.py).

Only the rig executor host (EXECUTOR_HOSTS) executes a live rig. SSH launches a systemd user service, never the
writer itself: disconnecting a client cannot release ownership or kill a transport.
The service holds flock across pytest and every inherited child. A durable active
record is written before exec. Only an acknowledged, clean run removes it. Death,
transport ambiguity, or failed cleanup leaves it for operator recovery; no clock,
PID check, empty bridge listing, or lease sensor permits automatic takeover.
"""
from __future__ import annotations

import fcntl
import hashlib
import ipaddress
import json
import os
import re
import socket
import signal
import subprocess
import sys
import threading
import uuid
from collections.abc import Callable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

from tests.harness import rig_target

# The live bridge (id, host) is private rig configuration (tests/harness/rig_target.py), never a literal here.
# Unconfigured, BRIDGE is the fixture id and every non-loopback run is refused (require_owner).
TARGET = rig_target.load()
BRIDGE, BRIDGE_HOST = TARGET.bridge, TARGET.host
# Executor location: the private rig configuration's `executor` (tests/harness/rig_target.py), read from its file only.
# ROOT and CODE are fixed on the executor, never env: everything that serialises live runs (owner.lock, active.json,
# run dirs, staged keys, lease.json) lives under ROOT, so a client-chosen root would be a second lock on the same
# bridge. The client picks only the ssh alias; the EXECUTOR_HOSTS hostname allowlist is what keeps a live rig off
# any other box. Unconfigured, the executor is a stand-in and every live run is refused (no configured target).
EXECUTOR = rig_target.executor()
TARGET_FILE = rig_target.target_file()  # resolved once, from this process's own env
RIG_HOST = os.environ.get("HUE_BRIDGE_UI_RIG_HOST") or EXECUTOR.ssh_alias
if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._@-]*", RIG_HOST):  # an ssh alias, never an option
    raise ValueError(f"HUE_BRIDGE_UI_RIG_HOST is not an ssh host alias: {RIG_HOST!r}")
ROOT = Path(EXECUTOR.home) / ".local/state/hue-bridge-ui-rig-coordinator" / BRIDGE
CODE = Path(EXECUTOR.home) / ".local/share/hue-bridge-ui-rig-coordinator"
EXECUTOR_HOSTS = frozenset({EXECUTOR.hostname})


def executor_host() -> bool:
    return socket.gethostname().upper() in EXECUTOR_HOSTS and Path.home() == Path(EXECUTOR.home)


# where rig_guard.state_dir() kept recovery state before the coordinator
LEGACY = Path(EXECUTOR.home) / ".local/state/hue-bridge-ui-rig" / BRIDGE
_LEGACY_SETTLED = {"rig.lock", "archive"}
_mu = threading.Lock()


def legacy_unresolved(legacy: Path) -> None:
    """Refuse to start while the pre-coordinator state dir holds anything but its lock file and
    archive: an armed light pre-state, receipts or a canary ledger there is a restore obligation
    the new recovery directory would never see. No migration; operator resolves it."""
    if not legacy.exists():
        return
    left = sorted(p.name for p in legacy.iterdir() if p.name not in _LEGACY_SETTLED)
    if left:
        raise CoordinatorRefused(f"legacy rig state {legacy} unresolved ({', '.join(left)}); operator recovery required")


class CoordinatorRefused(RuntimeError):
    pass


def _sync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def save(path: Path, value: Any) -> None:
    """Atomic, fsynced, private records; none contains keys or request bodies."""
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8", opener=lambda p, f: os.open(p, f, 0o600)) as stream:
        json.dump(value, stream)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(tmp, path)
    _sync_dir(path.parent)


def loopback(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False  # no DNS aliases accepted as offline endpoints


def holds_flock(fd: int, ino: int) -> bool:
    """True iff THIS descriptor's open file description holds an exclusive flock on inode
    `ino`. Linux /proc/self/fdinfo shows the lock line only on the holding description;
    no /proc (non-Linux) means unprovable, so False."""
    try:
        text = Path(f"/proc/self/fdinfo/{fd}").read_text()
    except OSError:
        return False
    return any(re.match(rf"lock:\s+\d+:\s+FLOCK\s+ADVISORY\s+WRITE\s+\d+\s+[0-9a-f]+:[0-9a-f]+:{ino}\s", line)
               for line in text.splitlines())


def run_dir(root: Path, run: str) -> Path:
    """A run's directory, live or archived by the adoption that restored it."""
    live = root / run
    return live if live.exists() else root / "archive" / run


def adopted_by(root: Path, run: str) -> str | None:
    marker = run_dir(root, run) / "adopted"
    if not marker.exists():
        return None
    return str(json.loads(marker.read_text())["by"])


def require_owner(host: str, bridge: str) -> Path | None:
    if loopback(host):
        return None
    if not TARGET.configured:
        raise CoordinatorRefused("no live rig target configured (HUE_BRIDGE_UI_RIG_BRIDGE_ID/HOST or "
                                 "~/.config/hue_bridge_ui/rig-target.json): live runs refused")
    if bridge.upper() != BRIDGE or host != BRIDGE_HOST:
        raise CoordinatorRefused(f"live rig executor is authorized only for Middle {BRIDGE} (the configured target)")
    stale = os.environ.get("HUE_BRIDGE_UI_COORDINATOR_RUN")
    if stale:
        # a generation another run adopted makes no writes, whatever descriptor it holds
        by = adopted_by(ROOT, stale)
        if by is not None:
            raise CoordinatorRefused(f"run {stale} adopted by {by}; no writes")
    try:
        fd = int(os.environ["HUE_BRIDGE_UI_COORDINATOR_FD"])
        run = os.environ["HUE_BRIDGE_UI_COORDINATOR_RUN"]
        if not executor_host():
            raise ValueError("wrong coordinator host/account")
        info = os.fstat(fd)
        lock = (ROOT / "owner.lock").stat()
        if (info.st_dev, info.st_ino) != (lock.st_dev, lock.st_ino):
            raise ValueError("wrong ownership descriptor")
        # "Somebody holds the lock" is not enough: an independent open of owner.lock
        # would pass a probe. The kernel lists a flock only
        # on the open file description that holds it.
        if not holds_flock(fd, lock.st_ino):
            raise ValueError("descriptor does not hold the ownership lock")
        record = json.loads((ROOT / "active.json").read_text())
        if not record.get("ready"):
            raise ValueError("executor ownership not ready")
        if record["run"] != run:
            raise ValueError("wrong ownership generation")
        return ROOT / run
    except (KeyError, OSError, ValueError) as exc:
        raise CoordinatorRefused("live rig must run in the coordinator executor") from exc


@contextmanager
def admitted(host: str, bridge: str, request: Mapping[str, Any] | None = None) -> Iterator[None]:
    """Persist before any bridge mutation. A timeout is NOT a completion record.

    `request` (`request_identity`, or a canary create's ledger key) is what adoption settles the intent by;
    an intent without one is never settled by adoption.

    Caller must validate the bridge's response inside this context. Exception or
    process death leaves the intent, blocks later writes and successor execution.
    Entries contain only nonces, never keys, URLs or bodies.
    """
    directory = require_owner(host, bridge)
    if directory is None:
        yield
        return
    with _mu:
        gate = os.open(directory / "admission.lock", os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(gate, fcntl.LOCK_EX)
            # Revalidate inside the gate: finish() fences here before it reads pending
            # so a writer that passed require_owner() earlier
            # cannot journal after finalization has started.
            if (directory / "adopted").exists():
                raise CoordinatorRefused(f"run {directory.name} adopted; admission closed")
            if (directory / "finalizing").exists():
                raise CoordinatorRefused("executor finalizing; admission closed")
            try:
                active = json.loads((directory.parent / "active.json").read_text())
            except (OSError, ValueError) as exc:
                raise CoordinatorRefused("executor ownership record missing; admission closed") from exc
            if not active.get("ready") or active.get("run") != directory.name:
                raise CoordinatorRefused("executor ownership changed; admission closed")
            if (directory / "attached").exists() and not observer_alive(directory):
                save(directory / "disconnected", {"state": "observer died"})
            if (directory / "disconnected").exists():
                raise CoordinatorRefused("coordinator client disconnected; admission fenced; reconnect to inspect result")
            if list(directory.glob("pending-*.json")):
                raise CoordinatorRefused("previous bridge mutation unresolved; operator recovery required; dependencies retained")
            intent = directory / ("pending-" + uuid.uuid4().hex + ".json")
            save(intent, {"run": directory.name, "state": "admitted",
                          **({"request": dict(request), "marks": journal_marks(directory.parent / "rig-state")}
                             if request else {})})
        finally:
            os.close(gate)
        try:
            yield
        except BaseException:
            raise
        else:
            intent.unlink()
            _sync_dir(directory)


def _create_parameter(path: str, address: str) -> bool:
    """`/sensors/config[/...]`: a parameter of the create. The new id is unknowable before the create, so a
    segment that is a resource id of the class (`/sensors/999`, a lowercase scene id) is never one."""
    from hue_bridge_ui.core.address import Address, AddressError, Class
    try:
        cls = Class(path.strip("/"))
    except ValueError:
        return False
    rest = address.removeprefix(path.rstrip("/") + "/")
    param = rest.split("/")[0]
    if rest == address or not re.fullmatch(r"[a-z_]{1,32}", param) or "" in rest.rstrip("/").split("/"):
        return False
    try:
        Address(cls, param)
    except AddressError:
        return True
    return False


def validate_ack(status: int, out: Any, method: str, path: str, body: Any = None) -> None:
    """Only operation-specific, definite Hue answers may clear a durable intent."""
    def bad() -> None:
        raise RuntimeError("bridge mutation response unresolved: invalid acknowledgement")

    if status != 200 or not isinstance(out, list) or not out:
        bad()
    prefix = path.rstrip("/") + "/"
    covered: set[str] = set()  # PUT: requested fields with an outcome
    whole = False  # PUT: an error on the resource itself answers every field
    for entry in out:
        if not isinstance(entry, dict) or len(entry) != 1:
            bad()
        if "error" in entry:
            error = entry["error"]
            if not (isinstance(error, dict) and type(error.get("type")) is int
                    and isinstance(error.get("address"), str) and error["address"].startswith("/")
                    and isinstance(error.get("description"), str) and error["description"]):
                bad()
            if method == "DELETE" and error["address"].rstrip("/") != path.rstrip("/"):
                bad()  # an error about another resource says nothing about this one
            if method == "POST" and not (error["address"].rstrip("/") == path.rstrip("/")
                                         or _create_parameter(path, error["address"])):
                # an error outside the requested collection, or about an existing
                # resource of it (/sensors/999), says nothing about the create
                bad()
            if method == "PUT":
                address = error["address"].rstrip("/")
                if address.startswith(prefix):
                    covered.add(address.removeprefix(prefix))
                elif (prefix.startswith(address + "/") or address == path.rstrip("/")):
                    whole = True
                else:
                    bad()
        elif "success" in entry:
            success = entry["success"]
            if method == "POST":
                if not (len(out) == 1 and isinstance(success, dict) and set(success) == {"id"}
                        and isinstance(success["id"], str) and success["id"]):
                    bad()
                from hue_bridge_ui.core.address import Address, AddressError, Class
                try:
                    created = Address(Class(path.strip("/")), success["id"])
                except (ValueError, AddressError):
                    bad()
                if created.is_ref:  # a plan placeholder, not a bridge-assigned id
                    bad()
            elif method == "DELETE":
                if success not in (path + " deleted", path + " deleted."):
                    bad()
            elif method == "PUT":
                if not isinstance(success, dict) or not success:
                    bad()
                for address, value in success.items():
                    if not isinstance(address, str) or not address.startswith(prefix):
                        bad()
                    field = address.removeprefix(prefix)
                    if path.rstrip("/").endswith("/config") and field.startswith("config/"):
                        # Middle doubles the segment: PUT /lights/8/config answers at
                        # /lights/8/config/config/startup/mode (measured)
                        field = field.removeprefix("config/")
                    if field == "name" and isinstance(body, dict) and isinstance(body.get("name"), str) \
                            and value in (body["name"], body["name"].replace("'", "\u2019")):
                        # Middle stores the name but echoes ASCII ' as U+2019. Any OTHER echo
                        # (a live run echoed an unrelated name) is not an answer: the proxy's readback decides
                        covered.add(field)
                        continue
                    # a scene's `lightstates` is answered one leaf at a time (/lightstates/8/on; measured on
                    # Middle, measured on a scenes-depth live run): walk the body down the answered path
                    requested: Any = body
                    for part in field.split("/"):
                        if not isinstance(requested, dict) or part not in requested:
                            bad()
                        requested = requested[part]
                    if value != requested:
                        bad()
                    covered.add(field)
            else:
                bad()
        else:
            bad()
    if method == "PUT" and not whole and (not isinstance(body, dict) or not body
                                          or any(not _answered(leaf, covered) for leaf in _leaves(body))):
        bad()


def validate_v2_ack(status: int, out: Any, method: str, path: str) -> None:
    """A CLIP v2 mutation's definite answer: 2xx, `errors == []`, `data` naming the resource. A POST
    answers with exactly one new `entertainment_configuration` rid; PUT/DELETE with the addressed one."""
    def bad() -> None:
        raise RuntimeError("bridge mutation response unresolved: invalid v2 acknowledgement")

    if 400 <= status < 500 and isinstance(out, dict) and isinstance(out.get("errors"), list) and out["errors"] \
            and all(isinstance(e, dict) and isinstance(e.get("description"), str) for e in out["errors"]) \
            and not out.get("data"):
        return  # a definite refusal: the bridge applied nothing (measured: a 400 POST created no resource)
    if not (200 <= status < 300) or not isinstance(out, dict) or out.get("errors") != [] or \
            not isinstance(out.get("data"), list) or len(out["data"]) != 1:
        bad()
    d = out["data"][0]
    if not (isinstance(d, dict) and d.get("rtype") == "entertainment_configuration" and isinstance(d.get("rid"), str)):
        bad()
    from hue_bridge_ui.core.address import Address, AddressError, Class, parse
    try:
        Address(Class.entertainment_configuration, d["rid"])
        if method != "POST" and parse(path).id != d["rid"]:
            bad()
    except AddressError:
        bad()


def production_effects_clear(health: Callable[[], Any] | None = None) -> str | None:
    """Rig side: refuse an effects run while production reports an open effect op on Middle. Reads the
    client host's production `/health` (the app runs there). None = clear. An image without the effect engine
    (no `effects_open` key) cannot stream, so it is clear; unreachable or malformed is NOT (fail closed)."""
    try:
        h = (health or _production_health)()
    except Exception as e:  # noqa: BLE001  any failure to read is a refusal, never a pass
        return f"production /health unreadable ({type(e).__name__}): effects run refused"
    if not isinstance(h, dict) or "bridges" not in h:
        return "production /health malformed: effects run refused"
    n = h.get("effects_open", {})
    n = n.get(BRIDGE, 0) if isinstance(n, dict) else n
    if not isinstance(n, int) or n != 0:
        return f"production reports {n!r} open effect op(s) on {BRIDGE}: effects run refused"
    return None


def _production_health() -> Any:
    import urllib.request
    path = rig_target.setting("secret_file", "HUE_BRIDGE_UI_SECRET_FILE")
    if path is None:
        raise OSError("no front-door secret file configured (HUE_BRIDGE_UI_SECRET_FILE or the rig file's secret_file)")
    secret = Path(path).expanduser().read_text().strip()
    req = urllib.request.Request(os.environ.get("HUE_BRIDGE_UI_PROD_HEALTH_URL", "http://127.0.0.1:8791/health"),
                                 headers={"Host": "ui.example", "X-Hue-Bridge-UI-Secret": secret, "X-Hue-Bridge-UI-Principal": "apollo"})
    with urllib.request.urlopen(req, timeout=5) as r:  # noqa: S310  loopback production only
        return json.loads(r.read())


def _leaves(body: Mapping[str, Any], at: str = "") -> list[str]:
    """Every requested value's path: an object field is requested through its leaves."""
    out: list[str] = []
    for key, value in body.items():
        path = at + key
        out += _leaves(value, path + "/") if isinstance(value, dict) and value else [path]
    return out


def _answered(leaf: str, covered: set[str]) -> bool:
    """The leaf, or an object field above it, has an outcome."""
    parts = leaf.split("/")
    return any("/".join(parts[:n]) in covered for n in range(1, len(parts) + 1))


def disconnect(directory: Path) -> None:
    # Serialize the fence with admission, NOT with the transport: an admitted
    # request continues under ownership while every later write is refused.
    fd = os.open(directory / "admission.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        save(directory / "disconnected", {"state": "client disconnected"})
    finally:
        os.close(fd)


def observer_alive(directory: Path) -> bool:
    fd = os.open(directory / "observer.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        return False
    finally:
        os.close(fd)


def attach(run: str) -> int:
    run = str(uuid.UUID(run))
    # The kernel drops this liveness lock even on SIGKILL; admission probes it.
    import time
    deadline = time.monotonic() + 30
    while not (ROOT / run).exists():
        by = adopted_by(ROOT, run)
        if by is not None:
            print(json.dumps({"run": run, "adopted_by": by}), flush=True)
            return 76
        if time.monotonic() >= deadline:
            raise CoordinatorRefused("executor not ready; inspect service state (ownership not reclaimed)")
        time.sleep(0.05)
    fd = os.open(ROOT / run / "observer.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        if not _register(run, fd):
            return 76
        return _attach(run)
    finally:
        os.close(fd)


def _register(run: str, fd: int) -> bool:
    """One observer per run, decided under the admission gate: a replacement for a
    SIGKILLed observer must never make observer_alive() true again. A second attach latches `disconnected`
    if the first observer is gone, and is refused either way. False: the run was adopted (told, nothing written)."""
    directory = ROOT / run
    gate = os.open(directory / "admission.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(gate, fcntl.LOCK_EX)
        by = adopted_by(ROOT, run)
        if by is not None:
            print(json.dumps({"run": run, "adopted_by": by}), flush=True)
            return False
        if (directory / "attached").exists():
            if not observer_alive(directory):
                save(directory / "disconnected", {"state": "observer died"})
            raise CoordinatorRefused("run already has an observer; reconnect with status (admission stays fenced)")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        save(directory / "attached", {"state": "client attached"})
        return True
    finally:
        os.close(gate)


def _attach(run: str) -> int:
    """SSH-owned observer. EOF fences admission; supervisor/transport remain alive."""
    run = str(uuid.UUID(run))
    by = adopted_by(ROOT, run)
    if by is not None:  # a stale client after adoption: told, and nothing written
        print(json.dumps({"run": run, "adopted_by": by}), flush=True)
        return 76
    directory = ROOT / run
    # systemd-run acknowledges submission before the service has acquired.
    import time
    deadline = time.monotonic() + 30
    while not directory.exists():
        # Submission is asynchronous, including adoption: the previous generation
        # can still be active until this service acquires. Do not abandon the new
        # observer before it has had a chance to publish its directory.
        if time.monotonic() >= deadline:
            raise CoordinatorRefused("executor not ready; inspect service state (ownership not reclaimed)")
        time.sleep(0.05)
    stop = threading.Event()

    def lost(*unused: Any) -> None:
        try:
            disconnect(directory)
        except OSError as exc:
            # Disk failure must not keep the liveness lock held. The observer's
            # output records the failure even when its journal cannot be written.
            print(json.dumps({"run": run, "state": "disconnected-with-error",
                              "error": type(exc).__name__, "errno": exc.errno}), flush=True)
        finally:
            stop.set()

    signal.signal(signal.SIGHUP, lost)
    signal.signal(signal.SIGTERM, lost)
    signal.signal(signal.SIGINT, lost)

    def read_control() -> None:
        try:
            while os.read(sys.stdin.fileno(), 1):
                pass
        finally:
            lost()

    threading.Thread(target=read_control, daemon=True).start()
    while not stop.wait(0.1):
        by = adopted_by(ROOT, run)
        if by is not None:
            print(json.dumps({"run": run, "adopted_by": by}), flush=True)
            return 76
        result = directory / "result.json"
        if result.exists():
            value = json.loads(result.read_text())
            print(json.dumps(value), flush=True)
            return 0 if value.get("clean") else 75
    return 74


def _live_journals(state: Path, pattern: str = "*.jsonl") -> list[Path]:
    return sorted(p for p in state.rglob(pattern) if "archive" not in p.relative_to(state).parts) \
        if state.is_dir() else []


def journal_marks(state: Path) -> dict[str, int]:
    """Where every live journal stood at admission: its byte length. Settlement
    binds the admission to the plan that was OPEN at this position, never to an identical earlier request."""
    return {str(p.relative_to(state)): p.stat().st_size for p in _live_journals(state)}


def _offsets(data: bytes) -> list[int]:
    """Start offset of every non-blank `\n`-delimited line, in order (the order both journal readers yield)."""
    out, at = [], 0
    for line in data.split(b"\n"):
        if line.strip():
            out.append(at)
        at += len(line) + 1
    return out


def request_identity(writer: str, method: str, path: str, body: Any) -> dict[str, Any]:
    """What an admission admits: the writer family, and the request as sent. The proxy
    never sees the writer's receipt id, so a v1/v2 request is named by method, key-less path and the sha256 of its
    canonical JSON body; settlement binds it to the ONE journaled intent carrying the same three."""
    blob = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return {"writer": writer, "method": method, "path": path, "body_sha256": hashlib.sha256(blob).hexdigest()}


# a known, terminal op outcome: it landed (`ok`; `lost_race` = acknowledged, then changed by someone else).
# `unknown` is not settled: the mutation may still land
_LANDED = frozenset({"ok", "lost_race"})


def journal_settlement(state: Path, admissions: Mapping[str, Any]) -> dict[str, Any]:
    """Settle each admission intent (`pending-*.json` -> its parsed body) by identity, never by freshness.

    Over every live (non-archived) journal under the rig state dir, every chain must verify and NO plan may be
    open (a v2 `config_intent` without its `config_receipt`, a v1 plan without its `write_log`, a canary create
    without its `created`; a v2 intent re-journaled after its plan's receipt reopens the plan). Then each admission
    must carry its request identity (`request_identity`) and the journal position at admission (`journal_marks`),
    and match exactly ONE journaled intent of a plan that was open at that position (the occurrence,
    not just the contents); that op's outcome, found by its op index, must be terminal and known: landed (`ok` /
    `lost_race` for that op in the plan's latest receipt, which carries every readback settlement), refused (a
    v1 `rejected` outcome), or a canary create with its `created`. Anything else raises and the fence stays."""
    from hue_bridge_ui.core.receipts import ChainError
    from hue_bridge_ui.stream.journal import HostKind, _rec_from_json, verify_host_chain
    from hue_bridge_ui.writer.journal import Journal, pending_plans

    if not state.is_dir():
        raise CoordinatorRefused("no rig state")

    def unreadable(path: Path, exc: BaseException) -> CoordinatorRefused:
        return CoordinatorRefused(f"{path.relative_to(state)}: unreadable chain ({type(exc).__name__})")

    # one row per journaled op: (journal, receipt, op) -> its latest intent payload, the offset of its FIRST intent
    # record, and the plans' receipts with the offset each was journaled at (occurrence, op index)
    journals: list[dict[str, Any]] = []
    intents: dict[str, dict[tuple[str, str, int], Mapping[str, Any]]] = {"v1": {}, "v2": {}}
    first_at: dict[tuple[str, str, int], int] = {}
    receipts: dict[str, dict[tuple[str, str], Mapping[str, Any]]] = {"v1": {}, "v2": {}}  # latest per plan
    closed_at: dict[tuple[str, str], int] = {}  # offset of each plan's FIRST receipt
    v1_outcomes: dict[tuple[str, str, int], Mapping[str, Any]] = {}
    created: set[Any] = set()

    def intent(writer: str, rel: str, at: int, payload: Mapping[str, Any]) -> None:
        k = (rel, str(payload["receipt_id"]), int(payload["op"]))
        intents[writer][k] = payload
        first_at.setdefault(k, at)

    def receipt(writer: str, rel: str, at: int, r: Mapping[str, Any]) -> None:
        k = (rel, str(r["receipt_id"]))
        receipts[writer][k] = r
        closed_at.setdefault(k, at)

    for path in _live_journals(state, "host_ops.jsonl"):
        rel, data = str(path.relative_to(state)), path.read_bytes()
        try:
            recs = [_rec_from_json(ln) for ln in data.decode("utf-8").split("\n") if ln.strip()]
            verify_host_chain(recs)
        except (ChainError, ValueError, KeyError, TypeError) as exc:
            raise unreadable(path, exc) from None
        last_intent: dict[str, int] = {}
        for at, r in zip(_offsets(data), recs):  # pending_config_plans() over the bytes read (no flock, no append)
            if r.kind is HostKind.config_intent:
                intent("v2", rel, at, r.payload)
                last_intent[str(r.payload["receipt_id"])] = at
            elif r.kind is HostKind.config_receipt:
                receipt("v2", rel, at, r.payload["receipt"])
        # a plan is open with no receipt, or with an intent re-journaled AFTER its latest receipt
        last_receipt = {rid: at for at, r in zip(_offsets(data), recs) if r.kind is HostKind.config_receipt
                        for rid in [str(r.payload["receipt"]["receipt_id"])]}
        open_v2 = sorted(rid for rid, at in last_intent.items() if last_receipt.get(rid, -1) < at)
        if open_v2:
            raise CoordinatorRefused(f"{rel}: v2 plan {open_v2[0]} open")
        journals.append({"path": rel, "sha256": hashlib.sha256(data).hexdigest(), "records": len(recs)})
    for path in _live_journals(state):
        rel = str(path.relative_to(state))
        if path.name in ("journal.jsonl", "j.jsonl"):
            data = path.read_bytes()
            try:
                open_plans = pending_plans(Journal(path))
                records = list(Journal(path).records())
            except (ChainError, ValueError, KeyError, TypeError) as exc:
                raise unreadable(path, exc) from None
            if open_plans:
                raise CoordinatorRefused(f"{rel}: writer plan {sorted(open_plans)[0]} open")
            offsets = _offsets(data)
            if len(offsets) != len(records):
                raise unreadable(path, ValueError("record count"))
            for at, rec in zip(offsets, records):
                if rec.kind.value == "intent":
                    intent("v1", rel, at, rec.payload)
                    v1_outcomes.pop((rel, str(rec.payload["receipt_id"]), int(rec.payload["op"])), None)  # a resend
                elif rec.kind.value == "outcome":
                    v1_outcomes[(rel, str(rec.payload["receipt_id"]), int(rec.payload["op"]))] = rec.payload
                elif rec.kind.value == "write_log":
                    receipt("v1", rel, at, rec.payload["receipt"])
            journals.append({"path": rel, "sha256": hashlib.sha256(data).hexdigest(), "records": len(records)})
        elif path.name.endswith("canary.jsonl"):
            rows = [json.loads(ln) for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]
            made = {r.get("n") for r in rows if r.get("op") == "created"}
            if any(r.get("op") == "intent" and r.get("n") not in made for r in rows):
                raise CoordinatorRefused(f"{rel}: a canary create has no outcome")
            created |= made

    def same(it: Mapping[str, Any], request: Mapping[str, Any]) -> bool:
        return it.get("method") == request.get("method") and it.get("path") == request.get("path") and \
            request_identity("", "", "", it.get("body"))["body_sha256"] == request.get("body_sha256")

    def names(it: Mapping[str, Any], o: Mapping[str, Any]) -> bool:
        """Does receipt op `o` describe intent `it` (a create by its tag, anything else by address + kind)?"""
        return o.get("tag") == it.get("tag") if it.get("kind") == "create" else \
            o.get("addr") == it.get("path") and o.get("kind") == it.get("kind")

    def open_at(k: tuple[str, str, int], marks: Mapping[str, Any]) -> bool:
        """The op's plan was OPEN where the journal stood at admission: its intent was journaled before the
        mark (the writer journals before it sends) and its plan had no receipt yet."""
        mark = int(marks.get(k[0], 0))
        return first_at[k] < mark and closed_at.get(k[:2], mark) >= mark

    settled: dict[str, Any] = {}
    for name, body in sorted(admissions.items()):
        request = body.get("request") if isinstance(body, Mapping) else None
        if not isinstance(request, Mapping):
            raise CoordinatorRefused(f"{name}: carries no request identity")
        writer = request.get("writer")
        if writer == "canary" and request.get("op") == "create":
            if request.get("n") not in created:
                raise CoordinatorRefused(f"{name}: canary create {request.get('n')} is in no ledger")
            settled[name] = {"writer": "canary", "n": request.get("n"), "outcome": "created"}
            continue
        if writer not in ("v1", "v2"):
            raise CoordinatorRefused(f"{name}: no journal records a {writer!r} request")
        marks = body.get("marks")
        if not isinstance(marks, Mapping):
            raise CoordinatorRefused(f"{name}: carries no journal position (its occurrence is unknowable)")
        pool = intents[writer]
        hits = [k for k, it in pool.items() if same(it, request) and open_at(k, marks)]
        if len(hits) != 1:
            raise CoordinatorRefused(f"{name}: its request matches {len(hits)} journaled intents (needs exactly 1)")
        rel, rid, op = hits[0]
        it = pool[hits[0]]
        # the ADMITTED op's outcome in the plan's LATEST receipt (present: no plan is open), by its op index
        #. A receipt lists its ops in plan order and may skip some (a refusal, a recovered plan's
        # not-landed op): with one entry per intent, entry i IS op i; otherwise only an op whose address/tag no
        # other op of the plan shares can be named, and anything else is refused, never guessed
        ops = list(receipts[writer][(rel, rid)].get("ops") or [])
        plan = sorted(k for k in pool if k[:2] == (rel, rid))
        if len(ops) == len(plan):
            entry = ops[plan.index(hits[0])]
            if not names(it, entry):
                raise CoordinatorRefused(f"{name}: {rid} op {op} cannot be aligned with its receipt")
        elif sum(1 for k in plan if names(pool[k], {"addr": it.get("path"), "kind": it.get("kind"),
                                                    "tag": it.get("tag")})) != 1:
            raise CoordinatorRefused(f"{name}: {rid} op {op} cannot be aligned with its receipt")
        else:
            entry = next((o for o in ops if names(it, o)), None)
        outcome = None if entry is None else entry.get("outcome")
        last = v1_outcomes.get((rel, rid, op)) if writer == "v1" else None
        if last is not None and last.get("rejected"):
            outcome = "refused"  # refused whole and journaled so: nothing of it landed (writer.py recovery rule)
        if outcome not in _LANDED | {"refused"}:
            raise CoordinatorRefused(f"{name}: {rid} op {op} outcome {outcome or 'absent'} is not settled")
        settled[name] = {"writer": writer, "journal": rel, "receipt_id": rid, "op": op, "outcome": outcome}
    return {"admissions": settled, "journals": journals}


class Ownership:
    """No stale reclamation. Persistent active intent survives even SIGKILL/reboot."""
    def __init__(self, root: Path, run: str, selection: str = "goldens") -> None:
        if not run or any(c not in "0123456789abcdef-" for c in run):
            raise ValueError("run must be a UUID")
        self.root, self.run = root, run
        self.selection = SELECTIONS[selection].name  # a `SELECTIONS` row; acquire() records it in active.json
        self.fd: int | None = None
        self.legacy_fd: int | None = None
        self.adopts: str | None = None
        self.kind = "compiler"

    def exclude_legacy(self, legacy: Path) -> None:
        legacy.mkdir(parents=True, mode=0o700, exist_ok=True)
        fd = os.open(legacy / "rig.lock", os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            legacy_unresolved(legacy)
        except BaseException:
            os.close(fd)
            raise CoordinatorRefused("legacy rig owner or unresolved state; refusing coordinator execution") from None
        self.legacy_fd = fd

    def acquire(self) -> int:
        row = SELECTIONS[self.selection]
        self.root.mkdir(parents=True, mode=0o700, exist_ok=True)
        os.chmod(self.root, 0o700)
        fd = os.open(self.root / "owner.lock", os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if (self.root / "active.json").exists():
                prev = json.loads((self.root / "active.json").read_text()).get("run")
                raise CoordinatorRefused(f"previous executor unresolved ({prev}); inspect its result, "
                                         f"then `adopt {prev} <new run>` (restores from its journal)")
            if (self.root / "archive" / self.run).exists():
                raise CoordinatorRefused("run UUID already exists in archive")
            (self.root / self.run).mkdir(mode=0o700)
            save(self.root / "active.json", {"run": self.run, "state": "running", "ready": True,
                                           "recovery_kind": row.recovery_kind, "selection": row.name})
        except BaseException:
            os.close(fd)
            raise
        self.fd = fd
        return fd

    def adopt(self, old: str) -> int:
        """Take over an unresolved run so its restore can run from its journal.

        Refused while ANY process of the old executor tree is alive: every one inherits the
        owner.lock description, so the non-blocking flock fails until the last one is gone. No
        PID, age or service-state check stands in for that. An admission intent (`pending-*.json`) is settled
        here only when the rig's own journals prove THAT admitted request settled (`journal_settlement`):
        it is renamed `settled-<id>.json` carrying that evidence. Otherwise the adoption is refused."""
        self.root.mkdir(parents=True, mode=0o700, exist_ok=True)
        fd = os.open(self.root / "owner.lock", os.O_RDWR | os.O_CREAT, 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise CoordinatorRefused(f"adopt {old} refused: its executor is still alive "
                                         "(a process holds the ownership lock)") from None
            try:
                active = json.loads((self.root / "active.json").read_text())
            except (OSError, ValueError):
                raise CoordinatorRefused(f"adopt {old} refused: no unresolved run to adopt") from None
            if active.get("run") != old:
                raise CoordinatorRefused(f"adopt {old} refused: the unresolved run is {active.get('run')}")
            directory = self.root / old
            gate = os.open(directory / "admission.lock", os.O_RDWR | os.O_CREAT, 0o600)
            try:
                fcntl.flock(gate, fcntl.LOCK_EX)
                kind = active.get("recovery_kind")
                if kind not in RECOVERY_KINDS:
                    raise CoordinatorRefused(f"adopt {old} refused: unsupported recovery kind; operator recovery required")
                if (self.root / "archive" / self.run).exists():
                    raise CoordinatorRefused("run UUID already exists in archive")
                pending = sorted(directory.glob("pending-*.json"))
                if pending:
                    try:
                        bodies: dict[str, Any] = {}
                        for p in pending:
                            try:
                                bodies[p.name] = json.loads(p.read_text())
                            except (OSError, ValueError):
                                bodies[p.name] = None
                        evidence = journal_settlement(self.root / "rig-state", bodies)
                    except CoordinatorRefused as why:
                        raise CoordinatorRefused(
                            f"adopt {old} refused: unacknowledged intent {', '.join(p.name for p in pending)}; its "
                            f"bridge outcome is unknown and the journal cannot settle it ({why}); operator recovery "
                            "required") from None
                    for p in pending:  # the evidence is durable before the intent goes
                        save(directory / ("settled-" + p.name.removeprefix("pending-")),
                             {"run": old, "intent": p.name, "settled_by": self.run, "request": bodies[p.name]["request"],
                              "settlement": evidence["admissions"][p.name], "journals": evidence["journals"]})
                        p.unlink()
                    _sync_dir(directory)
                (self.root / self.run).mkdir(mode=0o700)
                save(self.root / "active.json", {"run": self.run, "state": "adopting", "ready": True,
                                                "adopts": old, "recovery_kind": kind})
                save(directory / "adopted", {"by": self.run})
            finally:
                os.close(gate)
        except BaseException:
            os.close(fd)
            raise
        self.fd, self.adopts, self.kind = fd, old, str(kind)
        return fd

    def restored(self, directory: Path) -> bool:
        """An adoption is clean only on the restore test's own record: a zero
        pytest exit alone can come from a run that never built `crig` (collect-only, deselection)."""
        try:
            return bool(json.loads((directory / RESTORE_RECORD).read_text()).get("run") == self.run)
        except (OSError, ValueError, AttributeError):
            return False

    def completed(self, directory: Path) -> bool:
        """A normal start is clean only on the live suite's own completion record, the
        one its `SELECTIONS` row names, carrying this run and every field the row requires. A zero pytest
        exit alone can come from a selection that never built the live rig."""
        row = selection_of(self.root, self.run)
        try:
            record = json.loads((directory / row.record).read_text())
            return bool(isinstance(record, dict) and record.get("run") == self.run
                        and all(record.get(k) == v for k, v in row.require.items())
                        and (row.check is None or row.check(record))
                        and (not row.ids or (isinstance(record.get("ids"), list)
                                             and sorted(record["ids"]) == sorted(row.ids))))
        except (OSError, ValueError, AttributeError):
            return False

    def finish(self, code: int) -> None:
        directory = self.root / self.run
        # Close admission under the same gate admitted() journals under, THEN read
        # pending: no FD-inheriting helper can add an intent after this point.
        gate = os.open(directory / "admission.lock", os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(gate, fcntl.LOCK_EX)
            save(directory / "finalizing", {"state": "admission closed"})
            pending = bool(list(directory.glob("pending-*.json")))
            if (directory / "attached").exists() and not observer_alive(directory):
                save(directory / "disconnected", {"state": "observer died"})
            adopts = json.loads((self.root / "active.json").read_text()).get("adopts")
            unrestored = bool(adopts) and not self.restored(directory)
            incomplete = not adopts and not self.completed(directory)
            clean = code == 0 and not pending and not unrestored and not incomplete \
                and not (directory / "disconnected").exists()
            reason = ("unresolved mutation" if pending else
                      "no recovery-completed record" if unrestored and code == 0 else
                      "no live-suite completion record" if incomplete and code == 0 else "pytest exit")
            # Never clean before ownership is released. A clean run writes its result
            # LAST: a crash or failure before that leaves no result ("running or unresolved") and, if not
            # yet removed, active.json. An observer never sees an interim answer.
            if not clean:
                save(directory / "result.json", {"run": self.run, "exit_code": code, "clean": False, "reason": reason})
            else:
                try:
                    if adopts:  # the restore is verified: only now does the adopted run leave
                        (self.root / "archive").mkdir(mode=0o700, exist_ok=True)
                        (self.root / adopts).rename(self.root / "archive" / adopts)
                        _sync_dir(self.root / "archive")
                        _sync_dir(self.root)  # persist both sides of the archive rename before unlink
                    (self.root / "active.json").unlink()
                    _sync_dir(self.root)
                except OSError as exc:
                    retained = (self.root / "active.json").exists()
                    fence = "ownership retained" if retained else "fence gone; ownership not retained"
                    save(directory / "result.json", {"run": self.run, "exit_code": code, "clean": False,
                                                      "ownership_retained": retained,
                                                      "reason": f"finalization failed: {type(exc).__name__} "
                                                                f"errno={exc.errno}; {fence}"})
                    raise
                save(directory / "result.json", {"run": self.run, "exit_code": code, "clean": True,
                                                  "reason": "pytest exit"})
        finally:
            os.close(gate)

    def close(self) -> None:
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None
        if self.legacy_fd is not None:
            os.close(self.legacy_fd)
            self.legacy_fd = None


# The adoption's restore: the rig's own preflight (`recover()` over the persistent rig-state dir:
# light 8 from its recorded pre-state, installs reaped, stand-ins deleted rules-first by ledger
# nonce, light read back) and nothing else. HUE_BRIDGE_UI_RIG_RESTORE_ONLY grades it on that alone.
RESTORE_ARGS = ["-q", "-s", "tests/compiler/test_rig_restore.py", "--mode=acceptance", f"--bridge={BRIDGE}"]
# written by test_restore_from_adopted_journal after its readback passes; finish() requires it for an adoption
RESTORE_RECORD = "restored.json"
# written by the compiler session-finish hook after a complete, all-green live run; finish() requires it for a start
COMPLETION_RECORD = "completed.json"
# server-side for every live start: without them `crig` builds the loopback fake
LIVE_ARGS = ["--mode=acceptance", f"--bridge={BRIDGE}"]


@dataclass(frozen=True)
class Selection:
    """One row of what a normal start may run (data-driven so the next card adds a
    row and nothing else). The run is clean only when pytest exits 0, no intent is pending, AND the run's own
    completion record (`record`, written by the suite's session hook to `HUE_BRIDGE_UI_RIG_COMPLETION_RECORD`)
    carries this run id plus every `require` field: a zero exit alone can come from a selection that never
    built the live rig."""
    name: str
    file: str
    record: str
    require: Mapping[str, Any]
    recovery_kind: str  # active.json; only "compiler" is adoptable (an unknown kind refuses adoption)
    exclusive: bool = True  # the file alone; False = the file or any subset of `nodes`
    nodes: re.Pattern[str] | None = None
    bound_s: int | None = None  # pytest wall bound; then SIGINT (teardown restores) + 60 s, then kill
    check: Callable[[Mapping[str, Any]], bool] | None = None  # beyond `require` (the goldens' id set)
    ids: tuple[str, ...] = ()  # every probe/gate id an effects record must carry, exactly


def _all_p4_probes(record: Mapping[str, Any]) -> bool:
    """Every bridge probe wrote its evidence and passed, byte-equal included."""
    from tests.e2e.rig import P4_PROBES
    return bool(record.get("probes") == sorted(P4_PROBES) and record.get("passed") == sorted(P4_PROBES))


def _all_p4a(record: Mapping[str, Any]) -> bool:
    """Every schedule live check passed, byte-equal and 0 non-permitted included."""
    from tests.e2e.rig import P4A_CHECKS
    return bool(record.get("checks") == sorted(P4A_CHECKS) and record.get("passed") == sorted(P4A_CHECKS))


def _all_goldens(record: Mapping[str, Any]) -> bool:
    from tests.compiler.harness import GOLDEN_COUNT, load_goldens
    expected = {g["_file"].removesuffix(".json") for g in load_goldens()}
    ids = record.get("golden_ids")
    return bool(record.get("goldens") == GOLDEN_COUNT and record.get("passed") == GOLDEN_COUNT
                and isinstance(ids, list) and all(isinstance(i, str) for i in ids)
                and len(ids) == GOLDEN_COUNT and set(ids) == expected)


SELECTIONS: dict[str, Selection] = {s.name: s for s in (
    Selection("goldens", "tests/compiler/test_goldens.py", COMPLETION_RECORD, {"tier": "live"}, "compiler",
              exclusive=False, nodes=re.compile(r"tests/compiler/test_goldens\.py::test_golden\[[0-9]{2}_[a-z0-9_]+\]"),
              check=_all_goldens),
    # light 8 ct set -> readback -> blink (ack) -> blink-undo refused -> Undo -> pre-state
    Selection("c1_light", "tests/e2e/test_c1_light.py", COMPLETION_RECORD,
              {"tier": "live", "selection": "c1_light", "passed": True, "restored": True}, "e2e", bound_s=180),
    # the bridge probes: the compiler rig (`crig`) and its durable recovery, the probe file alone
    Selection("p4_probes", "tests/e2e/test_p4_probes.py", COMPLETION_RECORD, {"tier": "live", "suite": "p4_probes"},
              "compiler", check=_all_p4_probes),
    # F1..F5 x3, jitter spread + flat control, rotation drill, alerts; byte-equal
    Selection("p4a_schedules", "tests/e2e/test_p4a_schedules.py", COMPLETION_RECORD, {"tier": "live", "suite": "p4a"},
              "compiler", check=_all_p4a),
    # light 8 name + startup, dimmer 60 name, a ZLLPresence LED; write -> readback -> revert
    Selection("device_config", "tests/e2e/test_c6_device_config.py", "device-config-completed.json",
              {"tier": "live", "passed": 4, "restored": True}, "device_config", bound_s=300),
    # try -> discard -> save -> delete on light 8; duplicate a foreign scene as ours, edit, delete;
    # every scene and light 8 read back equal to the pre-run read
    Selection("c4_scenes", "tests/e2e/test_c4_scenes.py", "c4-scenes-completed.json",
              {"tier": "live", "passed": 2, "restored": True}, "c4_scenes", bound_s=300),
    # sensor 60 button 1 plan -> conflict rows + tick -> 409 without it -> install -> uninstall
    Selection("c2_switch_conflict", "tests/compiler/test_c2_switch_conflict.py", COMPLETION_RECORD,
              {"tier": "live", "selection": "c2_switch_conflict", "passed": True, "restored": True}, "compiler",
              bound_s=300),
    # every golden installs with its bundle (links == receipt set, read back), a
    # canary link naming our rule refuses the uninstall REVERSE_REF_LINK, then succeeds; a hard bound of 20 min
    Selection("p4b_bundles", "tests/e2e/test_p4b_bundles.py", COMPLETION_RECORD,
              {"tier": "live", "selection": "p4b_bundles", "passed": True, "restored": True}, "compiler",
              bound_s=1200, check=lambda rec: rec.get("goldens") == rec.get("bundles") and bool(rec.get("bundles"))),
    # a planted CLIPPresence decoy, 2 periods, motion in period 1 -> on, off past its end -> off,
    # motion outside both -> stays off, uninstall byte-equal
    Selection("c3_motion_periods", "tests/compiler/test_c3_motion_periods_live.py", COMPLETION_RECORD,
              {"tier": "live", "selection": "c3_motion_periods", "passed": True, "restored": True}, "compiler",
              bound_s=420),
    # the effects selections. Adoptable (recovery kind `effects`, restored by
    # EFFECTS_RESTORE_ARGS); clean only on a record naming the selection, every id, and the leftovers check held.
    *(Selection(name, file, COMPLETION_RECORD, {"selection": name, "e9": True}, "effects", ids=ids)
      for name, file, ids in (
          ("probes", "tests/e2e/probes_effects.py", ("dtls", "ids", "rest-follows-frames", "sensor-edges", "bridge-latency", "second-streamer", "exclusivity")),
          ("effects-stream", "tests/e2e/test_effects_stream.py",
           ("start", "members", "observer", "stop-restore", "dtls-drop", "slot-respect", "interlocks", "sigterm", "kill9", "rollback-drill")),
          ("effects-bridge", "tests/e2e/test_effects_bridge.py", ("seq-install", "seq-jitter", "seq-switch-stop", "seq-stop", "seq-uninstall")),
          ("effects-ui", "tests/harness/effects_ui_gate.py", ("ui",)),
          ("effects-ui-preflight", "tests/harness/effects_ui_preflight.py", ("ui-preflight",)),
          ("effects-ui-recover", "tests/harness/effects_ui_recover.py", ("ui-recover",)))),
    Selection("effects-bridge-b3", "tests/harness/sequence_b3_gate.py", COMPLETION_RECORD,
              {"selection": "effects-bridge-b3", "e9": True}, "effects", ids=("seq-switch-stop",), bound_s=240),
    # P4C: canary decoys + traps -> dry run (0 traps, Middle's real zombies listed, never ticked) ->
    # 5 decoys deleted -> abort / partial(2/4) / cascade arms; every canary resource gone afterwards
    Selection("p4d_import", "tests/e2e/test_p4d_import.py", "p4d-completed.json",
              {"tier": "live", "selection": "p4d_import", "restored": True, "green": True, "unexplained": 0},
              "p4d", bound_s=900),
    Selection("p4c_foreign_delete", "tests/e2e/test_p4c_foreign_delete.py", "p4c-completed.json",
              {"tier": "live", "selection": "p4c_foreign_delete", "passed": 4, "restored": True, "green": True},
              "p4c", bound_s=900),
    Selection("p4c_recovery", "tests/e2e/test_p4c_rig_restore.py", "p4c-recovery-completed.json",
              {"tier": "live", "selection": "p4c_recovery", "restored": True, "normaliser_version": 3},
              "p4c", exclusive=False,
              nodes=re.compile(r"tests/e2e/test_p4c_rig_restore\.py::test_recovery_roundtrip"), bound_s=300),
)}
# the recovery kinds an adoption can restore: the goldens' compiler rig, and the effects rig's own preflight
RECOVERY_KINDS = frozenset({"compiler", "effects", "p4c", "p4d"})
EFFECTS_RESTORE_ARGS = ["-q", "-s", "tests/e2e/test_effects_rig_restore.py", "--mode=acceptance", f"--bridge={BRIDGE}"]
P4C_RESTORE_ARGS = ["-q", "-s", "tests/e2e/test_p4c_rig_restore.py::test_p4c_restore", "--mode=acceptance", f"--bridge={BRIDGE}", "--proxy"]


def selection_of(root: Path, run: str) -> Selection:
    """The row a normal start recorded in active.json (absent = a pre-table record: the goldens)."""
    try:
        name = json.loads((root / "active.json").read_text()).get("selection") or "goldens"
    except (OSError, ValueError, AttributeError):
        name = "goldens"
    return SELECTIONS[name] if name in SELECTIONS else SELECTIONS["goldens"]


def supervised_env(env: dict[str, str], keep: frozenset[str] = frozenset()) -> dict[str, str]:
    """No ambient pytest or rig control reaches a supervised run:
    PYTEST_ADDOPTS=--collect-only exits 0 without building `crig`, PYTEST_PLUGINS change what runs, and an
    ambient HUE_BRIDGE_UI_RIG_RESTORE_ONLY=1 skips the golden-count check. Every HUE_BRIDGE_UI_RIG_* the run needs is set
    explicitly by the executor; `keep` names the ones its caller already set that way."""
    return {k: v for k, v in env.items()
            if not k.startswith("PYTEST_") and (not k.startswith("HUE_BRIDGE_UI_RIG_") or k in keep)}


def run_owned(owner: Ownership, args: list[str], env: dict[str, str], log: Path) -> int:
    """Run pytest under the held ownership (descriptor inherited by the whole tree), then finish."""
    assert owner.fd is not None
    # the state dir is the executor's own (set explicitly in execute()); every other rig flag is set here
    env = dict(supervised_env(env, keep=frozenset({"HUE_BRIDGE_UI_RIG_STATE_DIR", "HUE_BRIDGE_UI_RIG_BRIDGE_ID",
                                                   "HUE_BRIDGE_UI_RIG_BRIDGE_HOST", "HUE_BRIDGE_UI_RIG_TARGET_FILE"})),
               HUE_BRIDGE_UI_COORDINATOR_FD=str(owner.fd), HUE_BRIDGE_UI_COORDINATOR_RUN=owner.run)
    if owner.adopts is not None:
        env["HUE_BRIDGE_UI_RIG_RESTORE_ONLY"] = "1"
        env["HUE_BRIDGE_UI_RIG_RESTORE_RECORD"] = str(owner.root / owner.run / RESTORE_RECORD)
    else:
        row = selection_of(owner.root, owner.run)
        env["HUE_BRIDGE_UI_RIG_COMPLETION_RECORD"] = str(owner.root / owner.run / row.record)
    inherited = (owner.fd,) + ((owner.legacy_fd,) if owner.legacy_fd is not None else ())
    bound = None if owner.adopts is not None else selection_of(owner.root, owner.run).bound_s
    with log.open("wb") as output:
        child = subprocess.Popen([sys.executable, "-m", "pytest", *args], env=env, pass_fds=inherited,
                                 stdout=output, stderr=subprocess.STDOUT)
        if bound is None:
            code = child.wait()  # service survives SSH EOF; no wall-clock drain/reclaim deadline
        else:
            try:
                code = child.wait(timeout=bound)
            except subprocess.TimeoutExpired:
                child.send_signal(signal.SIGINT)  # pytest teardown reverts this run's receipts
                try:
                    child.wait(timeout=60)
                except subprocess.TimeoutExpired:
                    child.kill()  # unresolved ownership and the durable journal are retained
                    child.wait()
                code = 124
    owner.finish(code)
    return code


def validate_selection(args: list[str]) -> Selection:
    """The ONE row of `SELECTIONS` this argv runs, or refused. Every selection arg (a row's file, or one of
    its node ids) must belong to the same row; an `exclusive` row is exactly its file; no other flag.
    The restore file is never a selection: it is the adoption's own RESTORE_ARGS (its test skips without
    RESTORE_ONLY, so selecting it would exit 0 and report clean)."""
    flags = {"-q", "-s", "--proxy", "--mode=acceptance", f"--bridge={BRIDGE}"}
    # No -k at all: `-k test_all_goldens_present` selects a metadata test that never
    # builds `crig`. A golden subset is chosen by node id, which always builds the live rig (and is never clean: the
    # completion record needs every golden).
    rows: set[str] = set()
    selections: list[str] = []
    valid = True
    for arg in args:
        hit = [s for s in SELECTIONS.values() if arg == s.file or (s.nodes is not None and s.nodes.fullmatch(arg))]
        if hit:
            selections.append(arg)
            rows.add(hit[0].name)
        elif arg not in flags:
            valid = False
    row = SELECTIONS[next(iter(rows))] if len(rows) == 1 else None
    if not valid or row is None or len(selections) != len(set(selections)) \
            or (row.exclusive and selections != [row.file]):
        raise CoordinatorRefused("unsupported rig selection: a start runs exactly one row of the coordinator's "
                                 f"selections table ({', '.join(sorted(SELECTIONS))}); durable recovery")
    # a row whose suite is not in THIS tree (a deploy of another card's head) would take ownership and then
    # collect nothing: refused before ownership
    if not (Path(__file__).resolve().parents[2] / row.file).is_file():
        raise CoordinatorRefused(f"rig selection {row.name}: {row.file} is not in the deployed tree")
    return row


def execute(run: str, args: list[str], adopts: str | None = None) -> int:
    # This entrypoint is deliberately not a general remote command executor.
    if not executor_host():
        raise CoordinatorRefused(f"coordinator must execute as ace on one of {sorted(EXECUTOR_HOSTS)}")
    if not TARGET.configured:
        raise CoordinatorRefused("no live rig target configured on the executor: live runs refused")
    if Path.cwd().resolve() != CODE.resolve():
        raise CoordinatorRefused("coordinator code must be deployed under its durable code directory")
    selection = "goldens"
    if adopts is None:
        selection = validate_selection(args).name
        args = [*args, *(a for a in LIVE_ARGS if a not in args)]  # never the offline tier
    owner = Ownership(ROOT, run, selection)
    env: dict[str, str]
    # Keys are staged privately by the client, never in argv, environment values or output.
    stage = ROOT / "staged" / run
    keys = {f"HUE_BRIDGE_UI_KEYFILE_{BRIDGE}": stage / "web.key",
            f"HUE_BRIDGE_UI_CANARY_KEYFILE_{BRIDGE}": stage / "canary.key"}
    # streaming clientkeys (PSKs): optional, staged like the keys, never in argv/env values/output
    clientkeys = {f"HUE_BRIDGE_UI_CLIENTKEYFILE_{BRIDGE}": stage / "web.clientkey",
                  f"HUE_BRIDGE_UI_CANARY_CLIENTKEYFILE_{BRIDGE}": stage / "canary.clientkey"}
    # v0.2 4A: the hue_bridge_ui#sched generations the client staged (optional), current first
    sched = [stage / f"sched-g{i}.key" for i in (1, 2) if (stage / f"sched-g{i}.key").exists()]
    stage_fd = os.open(stage / "execution.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(stage_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BaseException:
        os.close(stage_fd)
        raise
    try:
        # An independently invoked duplicate has no authority over an existing generation.
        if (ROOT / run).exists() or (ROOT / "archive" / run).exists():
            raise CoordinatorRefused("run UUID already exists; staged keys retained")
        owner.exclude_legacy(LEGACY)
        if adopts is not None:
            owner.adopt(str(uuid.UUID(adopts)))
            for left in ("web.key", "canary.key", "web.clientkey", "canary.clientkey",
                         "sched-g1.key", "sched-g2.key"):  # what a hard-killed executor left
                (ROOT / "staged" / adopts / left).unlink(missing_ok=True)
            args = {"compiler": RESTORE_ARGS, "effects": EFFECTS_RESTORE_ARGS, "p4c": P4C_RESTORE_ARGS,
                    "p4d": ["-q", "-s", "tests/e2e/test_p4d_rig_restore.py", "--mode=acceptance",
                            f"--bridge={BRIDGE}", "--proxy"]}[owner.kind]
        else:
            owner.acquire()
        # the validated live target, explicit: the child's rig_target.load() reads it (no ambient HUE_BRIDGE_UI_RIG_*)
        env = dict(supervised_env(dict(os.environ)), HUE_BRIDGE_UI_RIG_STATE_DIR=str(ROOT / "rig-state"),
                   HUE_BRIDGE_UI_RIG_BRIDGE_ID=BRIDGE, HUE_BRIDGE_UI_RIG_BRIDGE_HOST=BRIDGE_HOST,
                   # the file THIS executor resolved at start (its own env, never the client's): the child reads
                   # the same executor settings
                   HUE_BRIDGE_UI_RIG_TARGET_FILE=str(TARGET_FILE))
        for name, path in keys.items():
            if path.stat().st_mode & 0o077:
                raise CoordinatorRefused("staged key permissions must be 0600")
            env[name] = str(path)
        for name, path in clientkeys.items():
            if path.exists():
                if path.stat().st_mode & 0o077:
                    raise CoordinatorRefused("staged clientkey permissions must be 0600")
                env[name] = str(path)
        for path in sched:
            if path.stat().st_mode & 0o077:
                raise CoordinatorRefused("staged key permissions must be 0600")
        if sched:
            env[f"HUE_BRIDGE_UI_SCHED_KEYFILES_{BRIDGE}"] = ",".join(str(p) for p in sched)
        env.update(HUE_BRIDGE_UI_BRIDGES=f"{BRIDGE}@{BRIDGE_HOST}", HUE_BRIDGE_UI_WRITABLE_BRIDGES=BRIDGE,
                   HUE_BRIDGE_UI_TEST_DESTRUCTIVE_BRIDGES=BRIDGE)
        import time
        deadline = time.monotonic() + 30
        while not (ROOT / run / "attached").exists():
            if time.monotonic() >= deadline:
                owner.finish(74)
                raise CoordinatorRefused("client never attached; ownership retained for recovery")
            time.sleep(0.1)  # no admission before the client control channel exists
        return run_owned(owner, args, env, ROOT / run / "output.log")
    finally:
        try:
            if owner.fd is not None or not run_dir(ROOT, run).exists():
                for path in (*keys.values(), *clientkeys.values(), *sched):
                    path.unlink(missing_ok=True)
        finally:
            owner.close()
            os.close(stage_fd)


def status(run: str) -> int:
    """Reconnect: the run's result, or who adopted it. Reads only; never writes."""
    run = str(uuid.UUID(run))
    by = adopted_by(ROOT, run)
    if by is not None:
        print(json.dumps({"run": run, "adopted_by": by}))
        return 76
    result = run_dir(ROOT, run) / "result.json"
    if not result.exists():
        print(json.dumps({"run": run, "state": "running or unresolved: inspect active.json and the service journal"}))
        return 75
    print(result.read_text())
    return 0


if __name__ == "__main__":
    try:
        if sys.argv[1] == "attach":
            raise SystemExit(attach(sys.argv[2]))
        if sys.argv[1] == "status":
            raise SystemExit(status(sys.argv[2]))
        if sys.argv[1] == "adopt":  # adopt <old run> <new run>
            raise SystemExit(execute(sys.argv[3], [], adopts=sys.argv[2]))
        raise SystemExit(execute(sys.argv[1], sys.argv[2:]))
    except (CoordinatorRefused, BlockingIOError) as exc:
        print(f"coordinator refused: {exc}", file=sys.stderr)
        raise SystemExit(73)
