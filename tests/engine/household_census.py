"""The household census: every rule operator, rule action and schedule shape the four bridges use.

`census()` reads the frozen 2026-10-19 baseline exports in `tests/fixtures/house-a/<ip>/v1_full.json` and
returns `{key: {bridge_ip: count}}`. `household_coverage.json` holds the same keys with their counts AND a
hand-written label for each: how the engine treats it and what the label rests on. `test_household_coverage.py`
fails when the census and the labels drift apart, so a new shape cannot arrive unlabelled.

Refresh the counts (labels are kept; a new key gets `"evidence": "UNLABELLED"`, which the test refuses):

    python -m tests.engine.household_census --write
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "tests" / "fixtures" / "house-a"
MANIFEST = Path(__file__).with_name("household_coverage.json")
BRIDGES = ("192.0.2.122", "192.0.2.193", "192.0.2.201", "192.0.2.93")

_FORMS = (  # schedule `localtime`/`time` -> form name (v0.2 F1..F5, plus the bridge's one-shot timer `PT`)
    (re.compile(r"^W\d+/T\d\d:\d\d:\d\d"), "F1 W/T"),
    (re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d"), "F2 absolute"),
    (re.compile(r"^R/PT\d\d:\d\d:\d\d"), "F3 R/PT"),
    (re.compile(r"^R\d+/PT\d\d:\d\d:\d\d"), "F4 Rnn/PT"),
    (re.compile(r"^PT\d\d:\d\d:\d\d"), "timer PT (one-shot, armed by status)"),
)


def _sensor_kind(dump: dict[str, Any], sid: str) -> str:
    s = dump.get("sensors", {}).get(sid)
    return str(s.get("type")) if s else "<missing>"


def cond_key(dump: dict[str, Any], c: dict[str, Any]) -> str:
    addr = str(c.get("address", ""))
    p = addr.strip("/").split("/")
    if addr == "/config/localtime":
        kind = addr
    elif p[0] == "sensors" and len(p) == 4:
        kind = f"/sensors/<{_sensor_kind(dump, p[1])}>/{p[2]}/{p[3]}"
    elif p[0] in ("groups", "lights") and len(p) == 4:
        kind = f"/{p[0]}/*/{p[2]}/{p[3]}"
    else:
        kind = re.sub(r"/\d+", "/*", addr)
    return f"cond {c.get('operator')} {kind}"


def act_key(dump: dict[str, Any], a: dict[str, Any]) -> str:
    p = str(a.get("address", "")).strip("/").split("/")
    if p[0] == "sensors" and len(p) == 3:
        kind = f"/sensors/<{_sensor_kind(dump, p[1])}>/{p[2]}"
    elif len(p) >= 2:
        kind = "/" + "/".join([p[0], "*", *p[2:]])
    else:
        kind = "/" + "/".join(p)
    keys = "+".join(sorted(a.get("body") or {})) or "-"
    return f"act {a.get('method') or 'PUT'} {kind} {keys}"


def sched_key(dump: dict[str, Any], s: dict[str, Any]) -> str:
    t = str(s.get("localtime") or s.get("time") or "")
    form = next((name for rx, name in _FORMS if rx.match(t)), f"unknown {re.sub(r'[0-9]', '9', t)!r}")
    if re.search(r"A\d\d:\d\d:\d\d$", t):
        form += " +A (F5)"
    cmd = s.get("command") or {}
    p = re.sub(r"^/api/[^/]+", "", str(cmd.get("address", ""))).strip("/").split("/")
    kind = f"/sensors/<{_sensor_kind(dump, p[1])}>/{p[2]}" if p[0] == "sensors" and len(p) == 3 else "/" + "/".join(p)
    return f"sched {form} -> {cmd.get('method')} {kind} {'+'.join(sorted(cmd.get('body') or {}))}"


def census() -> dict[str, dict[str, int]]:
    out: dict[str, dict[str, int]] = {}

    def bump(k: str, ip: str) -> None:
        out.setdefault(k, {}).setdefault(ip, 0)
        out[k][ip] += 1

    for ip in BRIDGES:
        dump = json.loads((FIXTURES / ip / "v1_full.json").read_text(encoding="utf-8"))
        for r in dump.get("rules", {}).values():
            bump(f"rule status {r.get('status')}", ip)
            for c in r.get("conditions") or []:
                bump(cond_key(dump, c), ip)
            for a in r.get("actions") or []:
                bump(act_key(dump, a), ip)
        for s in dump.get("schedules", {}).values():
            bump(sched_key(dump, s), ip)
    return {k: dict(sorted(v.items())) for k, v in sorted(out.items())}


def write() -> int:
    old = json.loads(MANIFEST.read_text(encoding="utf-8")) if MANIFEST.exists() else {"entries": {}}
    entries = {}
    for k, counts in census().items():
        e = dict(old["entries"].get(k) or {"engine": "UNLABELLED", "evidence": "UNLABELLED", "tests": [], "note": ""})
        e["counts"] = counts
        entries[k] = e
    old["entries"] = entries
    MANIFEST.write_text(json.dumps(old, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    print(f"{len(entries)} keys, {sum(1 for e in entries.values() if e['evidence'] == 'UNLABELLED')} unlabelled")
    return 0


if __name__ == "__main__":
    sys.exit(write() if "--write" in sys.argv else (print(json.dumps(census(), indent=1)) or 0))
