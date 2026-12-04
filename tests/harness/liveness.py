#!/usr/bin/env python3
"""Liveness harness (the first E2E). EXEMPT MUTATOR: this file and
`scripts/mint_identity.py` are the only paths outside `writer/` that may send a mutating
request, and this one only ever PUTs `lights/<id>/state` of the ONE configured test light.

Per trial: write a unique `bri` to the test light out of band with the harness's own key,
take t0 = the bridge's own event `creationtime` for that change (read from the bridge's
eventstream on a side connection). `creationtime` has 1 s resolution, so t0 =
max(creationtime, local send time): the earliest instant the change can have happened,
which over-states latency rather than hiding it,
then read Hue Bridge UI `/api/state` at >= 10 Hz until it shows the value. latency = seen - t0.
The light's full state (on, bri, colormode + ct|xy|hue/sat) is snapshotted first and
restored in `finally`.

A trial is DISCARDED (not failed) when something else writes the light mid-trial (Sam,
2026-10-25: the test light sits in group 82 and may carry a motion rule): the side
stream shows a light event whose brightness is not ours, or the bridge's readback
after the trial is not our value. Discards are reported; in --mode acceptance more
than `--max-discard` discards fail the run, never pass it.

    python tests/harness/liveness.py --bridges <middle-id> --mode acceptance \
        --state-url http://127.0.0.1:8791 --secret-file /path/secret

    --no-sse   run the same trials against a Hue Bridge UI started with HUE_BRIDGE_UI_SSE=0: the
               test MUST fail (poll-only freshness is 30 s), proving the gate measures SSE.
Exit 0 pass, 1 fail, 2 usage/config. One summary line on stdout:
    p95<=2.0s 4/4; sse_off=FAIL(expected); tier=live
"""

from __future__ import annotations

import argparse
import json
import os
import queue
import random
import ssl
import statistics
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

REPO = Path(__file__).resolve().parents[2]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from hue_bridge_ui.bridge.client import DEFAULT_CA, RedactingFilter, bridge_ssl_context  # noqa: E402
# 2026-10-25: the dev bridge, v1 light 8 "Sam's Closet Light" (group 82). The harness default
# (moved out of hue_bridge_ui.config: no house id is a default under hue_bridge_ui/). The bridge is the private rig target
# (tests/harness/rig_target.py); the fixture's Middle in the offline suite.
from tests.harness import rig_target  # noqa: E402

DEFAULT_LIVENESS_LIGHT = f"{rig_target.load().bridge}/lights/8"

THRESHOLD_P95_S = 2.0
TRIAL_TIMEOUT_S = 10.0
READ_HZ = 20.0
RESTORE_KEYS = ("on", "bri", "ct", "xy", "hue", "sat")
SECRET_HEADER = "X-Hue-Bridge-UI-Secret"
PRINCIPAL_HEADER = "X-Hue-Bridge-UI-Principal"


class HarnessError(RuntimeError):
    pass


# ----------------------------------------------------------------------------- bridge side

class _TestLightSession:
    """The harness's own mutating session: PUT `lights/<id>/state` of ONE light, nothing else."""

    def __init__(self, ip: str, bridge_id: str, key: str, light_id: str, *, ca: Path = DEFAULT_CA,
                 port: int = 443, verify: ssl.SSLContext | None = None) -> None:
        self.bridge_id = bridge_id.upper()
        self.light_id = light_id
        self.__key = key
        self._base = f"https://{ip}:{port}"
        self._sni = {"sni_hostname": self.bridge_id.lower()}
        self._http = httpx.Client(verify=verify or bridge_ssl_context(ca), timeout=10)

    def __repr__(self) -> str:
        return f"_TestLightSession({self.bridge_id}, light {self.light_id})"

    def _url(self, sub: str = "") -> str:
        return f"{self._base}/api/{self.__key}/lights/{self.light_id}{sub}"

    def read(self) -> dict[str, Any]:
        r = self._http.get(self._url(), extensions=self._sni)
        body = r.json()
        if not isinstance(body, dict) or "state" not in body:
            raise HarnessError(f"{self.bridge_id}: cannot read test light {self.light_id}")
        return body

    def set_state(self, body: Mapping[str, Any]) -> None:
        r = self._http.put(self._url("/state"), json=dict(body), extensions=self._sni)
        out = r.json()
        if r.status_code != 200 or any("error" in x for x in out if isinstance(x, dict)):
            raise HarnessError(f"{self.bridge_id}: PUT state refused: {json.dumps(out)[:200]}")

    def events(self, stop: threading.Event, sink: "queue.Queue[tuple[float, dict[str, Any]]]") -> None:
        """Side eventstream: every light event for our light -> (local receive time, event data)."""
        while not stop.is_set():
            try:
                with self._http.stream("GET", f"{self._base}/eventstream/clip/v2",
                                       headers={"hue-application-key": self.__key, "Accept": "text/event-stream"},
                                       timeout=httpx.Timeout(10, read=5), extensions=self._sni) as resp:
                    for line in resp.iter_lines():
                        if stop.is_set():
                            return
                        if not line.startswith("data:"):
                            continue
                        for ev in json.loads(line[5:]):
                            for d in ev.get("data") or []:
                                if d.get("type") == "light" and d.get("id_v1") == f"/lights/{self.light_id}":
                                    sink.put((time.time(), {"creationtime": ev.get("creationtime"), **d}))
            except (httpx.HTTPError, ValueError):
                time.sleep(0.2)

    def close(self) -> None:
        self._http.close()


def restore_body(snapshot: Mapping[str, Any]) -> dict[str, Any]:
    """Full state to put back: on, bri and the colour in the light's own colormode."""
    st = snapshot.get("state") or {}
    body: dict[str, Any] = {}
    if "bri" in st:
        body["bri"] = st["bri"]
    mode = st.get("colormode")
    if mode == "ct" and "ct" in st:
        body["ct"] = st["ct"]
    elif mode == "xy" and "xy" in st:
        body["xy"] = st["xy"]
    elif mode == "hs" and "hue" in st:
        body["hue"], body["sat"] = st["hue"], st.get("sat")
    body["on"] = bool(st.get("on"))
    return body


# ----------------------------------------------------------------------------- Hue Bridge UI side

StateReader = Callable[[], Mapping[str, Any]]


def state_reader(url: str, secret: str, principal: str = "apollo") -> StateReader:
    """Where to read Hue Bridge UI `/api/state`:
    - `http://127.0.0.1:8791` (the app's loopback port) or `unix:/path.sock` (tests): straight to
      the app, sending the headers Caddy would set (Host, shared secret, principal);
    - `https://<front host>`: through the frontdoor (Caddy authenticates; no app headers sent).
    The Host sent straight to the app is the front door's host name (rig setting `front_host` /
    HUE_BRIDGE_UI_FRONT_HOST, default `ui.example`): the one the app's allowlist carries."""
    front = rig_target.setting("front_host", "HUE_BRIDGE_UI_FRONT_HOST") or "ui.example"
    headers = {"host": front, SECRET_HEADER: secret, PRINCIPAL_HEADER: principal}
    if url.startswith("unix:"):
        client = httpx.Client(transport=httpx.HTTPTransport(uds=url[5:]), timeout=5, headers=headers)
        target = f"http://{front}/api/state"
    elif url.startswith("http://"):
        host = (httpx.URL(url).host or "").strip("[]")
        if host not in ("127.0.0.1", "::1", "localhost"):
            raise HarnessError(f"--state-url {url!r}: plain http only to loopback (the app's loopback port)")
        # trust_env=False: an ambient HTTP(S)_PROXY must never see the shared secret.
        client = httpx.Client(timeout=5, headers=headers, trust_env=False)
        target = url.rstrip("/") + "/api/state"
    else:
        client = httpx.Client(timeout=5)
        target = url.rstrip("/") + "/api/state"

    def read() -> Mapping[str, Any]:
        r = client.get(target)
        r.raise_for_status()
        out: Mapping[str, Any] = r.json()
        return out
    return read


# ----------------------------------------------------------------------------- trials

@dataclass
class Trial:
    n: int
    bri: int
    sent_at: float
    t0: float | None = None
    seen_at: float | None = None
    latency_s: float | None = None
    discarded: str = ""
    timed_out: bool = False


@dataclass
class BridgeResult:
    bridge_id: str
    light: str
    trials: list[Trial] = field(default_factory=list)
    restored: bool = False
    error: str = ""

    @property
    def latencies(self) -> list[float]:
        return [t.latency_s for t in self.trials if t.latency_s is not None]

    def p(self, q: float) -> float | None:
        lat = sorted(self.latencies)
        if not lat:
            return None
        if len(lat) == 1:
            return lat[0]
        return statistics.quantiles(lat, n=100, method="inclusive")[int(q) - 1]


def parse_creationtime(s: str | None) -> float | None:
    if not s:
        return None
    return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC).timestamp()


def _pick_bri(prev: set[int], current: int) -> int:
    while True:
        b = random.randint(20, 240)
        if b not in prev and abs(b - current) > 3:
            return b


def run_bridge(session: _TestLightSession, read_state: StateReader, *, trials: int = 20,
               timeout_s: float = TRIAL_TIMEOUT_S, hz: float = READ_HZ, settle_s: float = 1.5,
               max_discard: int = 3, log: Callable[[str], None] = print) -> BridgeResult:
    res = BridgeResult(session.bridge_id, session.light_id)
    snapshot = session.read()
    log(f"{session.bridge_id}: snapshot light {session.light_id} {json.dumps(restore_body(snapshot))}")
    stop = threading.Event()
    evq: queue.Queue[tuple[float, dict[str, Any]]] = queue.Queue()
    side = threading.Thread(target=session.events, args=(stop, evq), daemon=True)
    side.start()
    time.sleep(1.0)  # let the side stream connect before the first write
    used: set[int] = set()
    try:
        session.set_state({"on": True})
        time.sleep(settle_s)
        current = int((session.read().get("state") or {}).get("bri") or 128)
        n = 0
        # a discarded trial is replaced, so the sample stays `trials` measured trials;
        # at most `max_discard` replacements, after which the verdict fails the bridge.
        while sum(not t.discarded for t in res.trials) < trials and \
                sum(bool(t.discarded) for t in res.trials) <= max_discard:
            n += 1
            bri = _pick_bri(used, current)
            used.add(bri)
            while not evq.empty():
                evq.get_nowait()
            tr = Trial(n, bri, time.time())
            session.set_state({"bri": bri})
            foreign = ""
            deadline = tr.sent_at + timeout_s
            while time.time() < deadline:
                # bridge side: our event gives t0; any other brightness is a concurrent writer
                while not evq.empty():
                    _recv, d = evq.get_nowait()
                    dim = (d.get("dimming") or {}).get("brightness")
                    if dim is not None:
                        b = max(1, min(254, round(float(dim) * 253 / 100) + 1))
                        if abs(b - bri) <= 1 and tr.t0 is None:
                            ct = parse_creationtime(d.get("creationtime"))
                            # creationtime has 1 s resolution and is the bridge's clock: the change
                            # happened in [ct, ct+1). Never before our send. Taking the earliest
                            # admissible instant over-states latency (conservative for a <= gate).
                            tr.t0 = max(ct, tr.sent_at) if ct is not None else tr.sent_at
                        elif abs(b - bri) > 1 and tr.seen_at is None:
                            foreign = f"foreign write mid-trial (bri {b})"
                st = read_state()
                light = (((st.get("bridges") or {}).get(session.bridge_id) or {}).get("lights") or {}).get(
                    session.light_id) or {}
                if light.get("bri") == bri and tr.seen_at is None:
                    tr.seen_at = time.time()
                    break
                time.sleep(1.0 / hz)
            back = int((session.read().get("state") or {}).get("bri") or -1)
            if foreign or (back != bri and tr.seen_at is None):
                tr.discarded = foreign or f"bridge readback {back} != {bri} (concurrent writer)"
            elif tr.seen_at is None:
                tr.timed_out = True
            else:
                t0 = tr.t0 if tr.t0 is not None else tr.sent_at
                tr.latency_s = round(max(0.0, tr.seen_at - t0), 3)
            res.trials.append(tr)
            log(f"{session.bridge_id}: trial {n} bri={bri} "
                + (f"latency={tr.latency_s}s" if tr.latency_s is not None else
                   ("DISCARD " + tr.discarded if tr.discarded else "TIMEOUT")))
            current = bri
            time.sleep(0.3)
    except (HarnessError, httpx.HTTPError) as e:
        res.error = str(e)
    finally:
        stop.set()
        try:
            session.set_state(restore_body(snapshot))
            res.restored = restore_body(session.read()) == restore_body(snapshot)
            if not res.restored:  # a transition can still be settling; one retry
                time.sleep(1.0)
                session.set_state(restore_body(snapshot))
                res.restored = restore_body(session.read()) == restore_body(snapshot)
        except (HarnessError, httpx.HTTPError) as e:
            res.error = (res.error + "; " if res.error else "") + f"restore failed: {e}"
        log(f"{session.bridge_id}: restored={res.restored}")
    return res


# ----------------------------------------------------------------------------- verdict

@dataclass(frozen=True)
class Verdict:
    passed: bool
    line: str
    reasons: tuple[str, ...]


def verdict(results: Sequence[BridgeResult], *, expect_bridges: int, trials: int, mode: str,
            no_sse: bool, max_discard: int, threshold: float = THRESHOLD_P95_S) -> Verdict:
    reasons: list[str] = []
    ok_bridges = 0
    for r in results:
        why: list[str] = []
        if r.error:
            why.append(f"error: {r.error}")
        if not r.restored:
            why.append("test light NOT restored")
        timeouts = sum(t.timed_out for t in r.trials)
        discards = sum(bool(t.discarded) for t in r.trials)
        measured = len(r.latencies)
        p95 = r.p(95)
        if timeouts:
            why.append(f"{timeouts} trial(s) timed out at {TRIAL_TIMEOUT_S:.0f}s")
        if discards > max_discard:
            why.append(f"{discards} discards > {max_discard}")
        if measured + timeouts < trials:
            why.append(f"only {measured + timeouts}/{trials} trials ran")
        if p95 is None or p95 > threshold:
            why.append(f"p95={p95}")
        if not why:
            ok_bridges += 1
        else:
            reasons.append(f"{r.bridge_id}: " + "; ".join(why))
    if mode == "acceptance" and len(results) < expect_bridges:
        reasons.append(f"ran {len(results)}/{expect_bridges} bridges")
    p95s = [r.p(95) for r in results]
    worst = max((p for p in p95s if p is not None), default=None)
    gate = ok_bridges == expect_bridges and len(results) == expect_bridges
    if no_sse:
        # mutation check: with SSE off the latency gate must FAIL
        line = (f"p95={worst}s; sse_off={'FAIL(expected)' if not gate else 'PASS(UNEXPECTED)'}; tier=live")
        return Verdict(not gate, line, tuple(reasons) if gate else ())
    line = f"p95<={threshold}s {ok_bridges}/{expect_bridges}; worst_p95={worst}s; tier=live"
    return Verdict(gate and not reasons, line, tuple(reasons))


# ----------------------------------------------------------------------------- CLI

def _light_spec(v: str) -> tuple[str, str]:
    bid, _, rest = v.partition("/lights/")
    if not bid or not rest.isdigit():
        raise HarnessError(f"liveness light {v!r} is not BRIDGEID/lights/N")
    return bid.upper(), rest


def main(argv: Sequence[str] | None = None, env: Mapping[str, str] | None = None) -> int:
    env = os.environ if env is None else env
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--bridges", default="", help="comma list of bridge ids, or 'all' (= every configured light)")
    ap.add_argument("--light", action="append", default=[],
                    help="BRIDGEID/lights/N (repeatable). Default: HUE_BRIDGE_UI_LIVENESS_LIGHT[S] or "
                         f"{DEFAULT_LIVENESS_LIGHT}")
    ap.add_argument("--ip", action="append", default=[], help="BRIDGEID@IP (repeatable; default HUE_BRIDGE_UI_BRIDGES)")
    ap.add_argument("--state-url", default=env.get("HUE_BRIDGE_UI_STATE_URL", "http://127.0.0.1:8791"))
    ap.add_argument("--secret-file", default=env.get("HUE_BRIDGE_UI_SECRET_FILE", ""))
    ap.add_argument("--trials", type=int, default=20)
    ap.add_argument("--mode", choices=("dev", "acceptance"), default="dev")
    ap.add_argument("--no-sse", action="store_true", help="Hue Bridge UI runs with HUE_BRIDGE_UI_SSE=0: the gate must FAIL")
    ap.add_argument("--max-discard", type=int, default=3)
    a = ap.parse_args(argv)
    for h in __import__("logging").getLogger().handlers:
        h.addFilter(RedactingFilter())

    try:
        lights_raw = a.light or [x for x in (env.get("HUE_BRIDGE_UI_LIVENESS_LIGHTS", "") or
                                             env.get("HUE_BRIDGE_UI_LIVENESS_LIGHT", DEFAULT_LIVENESS_LIGHT)).split(",") if x]
        lights = [_light_spec(x) for x in lights_raw]
        if a.bridges and a.bridges != "all":
            want = {b.strip().upper() for b in a.bridges.split(",") if b.strip()}
            lights = [x for x in lights if x[0] in want]
            missing = want - {x[0] for x in lights}
            if missing:
                raise HarnessError(f"no test light configured for {sorted(missing)}")
        ips: dict[str, str] = {}
        for item in a.ip or [x for x in env.get("HUE_BRIDGE_UI_BRIDGES", "").split(",") if x]:
            bid, _, ip = item.partition("@")
            ips[bid.upper()] = ip
        if not a.secret_file:
            raise HarnessError("--secret-file / HUE_BRIDGE_UI_SECRET_FILE required")
        secret = Path(a.secret_file).read_text().strip()
        missing_flags = [n for n, v in (("state-url", a.state_url), ("bridges", a.bridges)) if not v]
        if a.mode == "acceptance" and missing_flags:
            raise HarnessError(f"--mode acceptance: missing {missing_flags}")
        read_state = state_reader(a.state_url, secret)
        results = []
        for bid, lid in lights:
            if bid not in ips:
                raise HarnessError(f"no IP for {bid} (HUE_BRIDGE_UI_BRIDGES / --ip)")
            kf = env.get(f"HUE_BRIDGE_UI_HARNESS_KEYFILE_{bid}") or env.get(f"HUE_BRIDGE_UI_KEYFILE_{bid}")
            if not kf:
                raise HarnessError(f"env HUE_BRIDGE_UI_HARNESS_KEYFILE_{bid} not set")
            host, _, port = ips[bid].partition(":")
            ca = Path(env["HUE_BRIDGE_UI_CA"]) if env.get("HUE_BRIDGE_UI_CA") else DEFAULT_CA
            s = _TestLightSession(host, bid, Path(kf).read_text().strip(), lid, ca=ca, port=int(port or 443))
            try:
                results.append(run_bridge(s, read_state, trials=a.trials, max_discard=a.max_discard))
            finally:
                s.close()
    except (HarnessError, OSError) as e:
        print(f"liveness: {e}", file=sys.stderr)
        return 2
    v = verdict(results, expect_bridges=len(lights), trials=a.trials, mode=a.mode, no_sse=a.no_sse,
                max_discard=a.max_discard)
    for r in results:
        print(f"{r.bridge_id}: n={len(r.latencies)} discards={sum(bool(t.discarded) for t in r.trials)} "
              f"p50={r.p(50)} p95={r.p(95)} restored={r.restored}")
    for why in v.reasons:
        print("  " + why)
    print(v.line)
    return 0 if v.passed else 1


if __name__ == "__main__":
    sys.exit(main())
