#!/usr/bin/env python3
"""Gamut-clamp Undo gate: the REAL https://ui.example, Middle light 8 (LCB002, gamut C).

    python tests/harness/gamut_undo_gate.py --runs 5 --negative 1

Positive run: write the hue-215 colour (xy [0.1391, 0.109], outside gamut C) through Hue Bridge UI, then
wait at least `--wait` s AND until the bridge itself reports the bulb's clamped colour (the state
that refused Undo, measured 20-50 s after the write; capped at `--clamp-timeout`), then Undo through
Hue Bridge UI -> must be 200, and light 8 read DIRECTLY from the bridge must equal the start state exactly
(on, bri, colormode, xy, ct). A run whose clamp never showed is reported and does not count.

Negative control: write, then another client (the `hue_bridge_ui#canary` whitelist key, PUT straight to
the bridge, not through Hue Bridge UI) changes the colour; Undo -> must be 409 DIVERGED.

Every run, pass or fail, ends with light 8 put back to the start state through Hue Bridge UI and checked
by a direct bridge read (`restore`, also in the outer `finally`). Bridge reads use the Middle web key
(GET only); the one direct write is the canary key's PUT in the negative control.
Prints one line, exit 0 only when every counted run passed:

    undo after clamp 5/5 (clamp seen 5/5, waited p50 41s); foreign write refused 1/1; light 8 restored exactly
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import statistics
import sys
import time
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

from tests.harness import frontdoor_relight_gate as g  # noqa: E402
from tests.harness import rig_target  # noqa: E402

WRITTEN = [0.1391, 0.109]   # the UI's hue slider at 215
# Light 8's state at the exit gate: every run starts and ends here.
START = {"on": False, "bri": 254, "colormode": "xy", "xy": [0.448, 0.4047], "ct": 350}
CANARY_KEY = Path(rig_target.setting("canary_keyfile", "HUE_BRIDGE_UI_CANARY_KEYFILE")
                  or "canary.key").expanduser()  # unconfigured: a relative name, absent


def bridge_key() -> str:
    """The Middle web key, GET-only here: `HUE_BRIDGE_UI_BRIDGE_KEYFILE` when set (a container run with no
    secret reader), else the configured secret reader as in the relight gate."""
    kf = os.environ.get("HUE_BRIDGE_UI_BRIDGE_KEYFILE")
    return Path(kf).read_text().strip() if kf else g.key()


def light(k: str, tries: int = 6) -> dict[str, Any]:
    """Direct bridge read of light 8, retrying transient network failures (the LAN dropped the
    bridge for seconds twice during this card's runs: no route to host, TLS handshake timeout)."""
    for i in range(tries):
        try:
            return g.bridge_light(k)
        except (OSError, http.client.HTTPException) as e:
            if i == tries - 1:
                raise
            print(f"bridge read retry {i + 1}: {type(e).__name__}: {e}", flush=True)
            time.sleep(2 + 2 * i)
    raise AssertionError("unreachable")


def exact(a: dict[str, Any], b: dict[str, Any]) -> bool:
    return all(a[f] == b[f] for f in ("on", "bri", "colormode", "xy", "ct"))


def front(method: str, path: str, body: dict[str, Any] | None = None) -> tuple[int, Any]:
    c = g._Front()
    try:
        c.request("GET", "/api/csrf")
        tok = json.loads(c.getresponse().read())["csrf"]
        c.request(method, path, body=None if body is None else json.dumps(body),
                  headers={"Content-Type": "application/json", "Origin": f"https://{g.FRONT_HOST}", "X-Hue-Bridge-UI-CSRF": tok})
        r = c.getresponse()
        raw = r.read()
    finally:
        c.close()
    try:
        return r.status, json.loads(raw)
    except ValueError:
        return r.status, raw[:300]


def write_colour() -> str:
    st, data = front("POST", f"/api/write/light/{g.MIDDLE}/{g.LIGHT}", {"on": True, "xy": WRITTEN})
    if st != 200:
        raise RuntimeError(f"colour write {st}: {data}")
    return str(data["receipt"]["receipt_id"])


def undo(rid: str) -> tuple[int, Any]:
    return front("POST", f"/api/write/revert/{g.MIDDLE}/{rid}")


def foreign_put(body: dict[str, Any]) -> int:
    k = CANARY_KEY.read_text().strip()
    c = http.client.HTTPSConnection(g.BRIDGE_IP, 443, context=g.bridge_ctx(), timeout=10)
    try:
        c.request("PUT", f"/api/{k}/lights/{g.LIGHT}/state", body=json.dumps(body))
        r = c.getresponse()
        data = json.loads(r.read())
    finally:
        c.close()
    if not (isinstance(data, list) and data and all("success" in x for x in data)):
        raise RuntimeError(f"foreign PUT not accepted: {data}")
    return r.status


def restore(k: str, start: dict[str, Any]) -> bool:
    for _ in range(3):
        now = light(k)
        if exact(now, start):
            return True
        front("POST", f"/api/write/light/{g.MIDDLE}/{g.LIGHT}",
              {"bri": start["bri"], "ct": start["ct"], "xy": start["xy"], "on": start["on"], "transitiontime": 0})
        time.sleep(2)
    return exact(light(k), start)


def main() -> int:
    if not g._TARGET.configured:
        raise SystemExit("no live rig target configured (HUE_BRIDGE_UI_RIG_BRIDGE_ID/HOST or ~/.config/hue_bridge_ui/rig-target.json)")
    ap = argparse.ArgumentParser()
    ap.add_argument("--runs", type=int, default=5)
    ap.add_argument("--negative", type=int, default=1)
    ap.add_argument("--wait", type=float, default=30.0)
    ap.add_argument("--clamp-timeout", type=float, default=180.0)
    ap.add_argument("--restore-only", action="store_true", help="put light 8 at the start state and exit")
    a = ap.parse_args()
    k = bridge_key()
    start = dict(START)
    found = light(k)
    print(f"start {json.dumps(start)} (bridge now {json.dumps(found)})", flush=True)
    if not restore(k, start):
        print("could not put light 8 at the start state first; refusing to run", flush=True)
        return 1
    if a.restore_only:
        print(f"restored {json.dumps(light(k))}", flush=True)
        return 0
    ok_runs, clamp_seen, waited, neg_ok, restored_all = 0, 0, [], 0, True
    try:
        for i in range(1, a.runs + 1):
            t0 = time.monotonic()
            rid = write_colour()
            first = light(k)
            clamped = None
            while time.monotonic() - t0 < a.clamp_timeout:
                cur = light(k)
                if cur["xy"] != WRITTEN and cur["xy"] is not None:
                    clamped = cur
                if clamped is not None and time.monotonic() - t0 >= a.wait:
                    break
                time.sleep(1)
            dt = time.monotonic() - t0
            st, data = undo(rid)
            time.sleep(1.5)
            after = light(k)
            good = st == 200 and exact(after, start)
            print(f"run {i}: {rid} echoed xy {first['xy']} clamp {None if clamped is None else clamped['xy']} "
                  f"(ct {None if clamped is None else clamped['ct']}) at undo t={dt:.0f}s -> undo {st} "
                  f"after {json.dumps(after)} {'PASS' if good else 'FAIL'}"
                  + ("" if st == 200 else f" {json.dumps(data)[:200]}"), flush=True)
            if clamped is not None:
                clamp_seen += 1
                waited.append(dt)
                ok_runs += int(good)
            restored_all &= restore(k, start)
        for i in range(1, a.negative + 1):
            rid = write_colour()
            time.sleep(2)
            foreign_put({"xy": [0.2, 0.2]})
            time.sleep(2)
            st, data = undo(rid)
            bad = light(k)
            good = st == 409 and isinstance(data, dict) and data.get("code") == "DIVERGED"
            neg_ok += int(good)
            print(f"negative {i}: {rid} foreign PUT xy [0.2,0.2] -> undo {st} {json.dumps(data)[:200]} "
                  f"light {json.dumps(bad)} {'PASS' if good else 'FAIL'}", flush=True)
            restored_all &= restore(k, start)
    finally:
        fin = restore(k, start)
        restored_all &= fin
        print(f"final {json.dumps(light(k))}", flush=True)
    p50 = statistics.median(waited) if waited else 0
    print(f"undo after clamp {ok_runs}/{a.runs} (clamp seen {clamp_seen}/{a.runs}, waited p50 {p50:.0f}s); "
          f"foreign write refused {neg_ok}/{a.negative}; light 8 restored {'exactly' if restored_all else 'NOT EXACTLY'}")
    return 0 if ok_runs == a.runs and neg_ok == a.negative and restored_all else 1


if __name__ == "__main__":
    sys.exit(main())
