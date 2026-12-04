#!/usr/bin/env python3
"""Read-only bridge inventory → docs/ground-truth.json (+ rendered .md).

  inventory.py [--fixtures DIR]                 offline, from tokenised dumps (default)
  inventory.py --live --bridges IP[,IP...]      GET-only; key per bridge from env
                [--ca PEM | --insecure-tls]     HUE_BRIDGE_UI_KEY_<BRIDGEID> (never read from
                [--dry-run]                     a password manager, never written anywhere)
  inventory.py render [--check]                 re-render the .md from the .json;
                                                --check exits 1 if the .md is stale

The only network calls are GETs. In --live mode every whitelist username is
tokenised to `key:<hmac8>` before anything is counted or written; the raw key
never leaves `_LiveBridge`.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import re
import ssl
import sys
import urllib.request
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from hue_bridge_ui.core.address import Class, Resource  # noqa: E402
from hue_bridge_ui.core.refs import refs  # noqa: E402

DEFAULT_FIXTURES = REPO / "tests" / "fixtures" / "house-a"
DEFAULT_JSON = REPO / "docs" / "ground-truth.json"
DEFAULT_MD = REPO / "docs" / "ground-truth.md"
SCHEMA = 1
CLASSES = ("lights", "groups", "scenes", "rules", "schedules", "sensors", "resourcelinks")
OWNER_CLASSES = ("rules", "scenes", "resourcelinks")
RULE_STATUSES = ("enabled", "disabled", "resourcedeleted")
# "Virtual" = CLIP memory sensors (iConnectHue's state machines). CLIPPresence is a
# geofence/presence input, not a memory sensor, and is excluded.
VIRTUAL_SENSOR_TYPES = ("CLIPGenericStatus", "CLIPGenericFlag")

Getter = Callable[[str], bytes]


# --------------------------------------------------------------------------- analysis

def _resources(dump: Mapping[str, Any], cls: str) -> list[Resource]:
    return [Resource(Class(cls), rid, body) for rid, body in sorted(dump.get(cls, {}).items(),
                                                                     key=lambda kv: (len(kv[0]), kv[0]))]


def analyse(dump: Mapping[str, Any], capabilities: Mapping[str, Any] | None,
            ip: str) -> dict[str, Any]:
    config = dump["config"]
    counts = {c: len(dump.get(c, {})) for c in CLASSES}
    status = Counter(r.get("status") for r in dump.get("rules", {}).values())
    rules_by_status = {s: status.get(s, 0) for s in RULE_STATUSES}
    unknown = sorted(str(k) for k in status if k not in RULE_STATUSES)
    if unknown:
        rules_by_status["other"] = sum(status[k] for k in status if k not in RULE_STATUSES)

    ref_counts: Counter[str] = Counter()
    rule_sensor_refs: set[str] = set()
    for cls in ("rules", "schedules", "resourcelinks", "scenes", "groups"):
        for res in _resources(dump, cls):
            for ref in refs(res):
                ref_counts[f"{cls}.{ref.kind.value}"] += 1
                if cls == "rules" and ref.addr.cls is Class.sensors:
                    rule_sensor_refs.add(ref.addr.id)
    orphans = [res.id for res in _resources(dump, "sensors")
               if res.body.get("type") in VIRTUAL_SENSOR_TYPES and res.id not in rule_sensor_refs]

    labels = {tok: (entry.get("name") if isinstance(entry, Mapping) else None)
              for tok, entry in config.get("whitelist", {}).items()}
    owners: dict[str, dict[str, Any]] = {}
    for cls in OWNER_CLASSES:
        for body in dump.get(cls, {}).values():
            tok = body.get("owner") or "(none)"
            row = owners.setdefault(tok, {"owner": tok, "label": labels.get(tok), "in_whitelist": tok in labels,
                                          **{c: 0 for c in OWNER_CLASSES}})
            row[cls] += 1
    owner_rows = sorted(owners.values(), key=lambda r: (-sum(r[c] for c in OWNER_CLASSES), r["owner"]))

    return {
        "bridge_id": config["bridgeid"],
        "name": config.get("name"),
        "ip": ip,
        "apiversion": config.get("apiversion"),
        "swversion": config.get("swversion"),
        "counts": counts,
        "rules_by_status": rules_by_status,
        "zombies": rules_by_status["resourcedeleted"],
        "disabled": rules_by_status["disabled"],
        "orphan_virtual_sensors": {"count": len(orphans), "ids": orphans},
        "refs": {
            "rule_condition": ref_counts["rules.trigger"],
            "rule_action": ref_counts["rules.target"],
            "rule_body_scene": ref_counts["rules.body_scene"],
            "schedule_target": ref_counts["schedules.target"],
            "resourcelink_link": ref_counts["resourcelinks.link"],
        },
        "owners": owner_rows,
        "capabilities": capabilities,
    }


def build(bridges: Sequence[dict[str, Any]], source: str) -> dict[str, Any]:
    by_id = {b["bridge_id"]: b for b in sorted(bridges, key=lambda b: b["bridge_id"])}
    if len(by_id) != len(bridges):
        raise SystemExit("inventory: duplicate bridge id")
    return {"schema": SCHEMA, "source": source, "bridges": by_id}


# --------------------------------------------------------------------------- input

def from_fixtures(root: Path) -> dict[str, Any]:
    out = []
    for d in sorted(p for p in root.iterdir() if p.is_dir()):
        dump = json.loads((d / "v1_full.json").read_text(encoding="utf-8"))
        out.append(analyse(dump, None, d.name))
    return build(out, f"fixtures:{root.name}")


class _LiveBridge:
    """Holds the raw key for one bridge. GET only; tokenises before returning."""

    def __init__(self, base: str, key: str, get: Getter, salt: bytes) -> None:
        self._base = base.rstrip("/")
        self._key = key
        self._get = get
        self._salt = salt

    def _fetch(self, path: str) -> Any:
        return json.loads(self._get(f"{self._base}/api/{self._key}{path}"))

    def token(self, raw: str) -> str:
        if self._salt:
            digest = hmac.new(self._salt, raw.encode(), hashlib.sha256).hexdigest()
        else:
            digest = hashlib.sha256(raw.encode()).hexdigest()
        return "key:" + digest[:8]

    def _tokenise(self, text: str, usernames: Sequence[str]) -> str:
        for u in sorted(set(usernames) | {self._key}, key=len, reverse=True):
            if u:
                text = text.replace(u, self.token(u))
        return text

    def read(self) -> tuple[dict[str, Any], dict[str, Any]]:
        full = self._fetch("")
        if isinstance(full, list):  # v1 error envelope, e.g. unauthorized user
            raise SystemExit(f"inventory: bridge refused the read: {self._tokenise(json.dumps(full), [])}")
        caps = self._fetch("/capabilities")
        users = list(full.get("config", {}).get("whitelist", {}))
        full_t = json.loads(self._tokenise(json.dumps(full), users))
        caps_t = json.loads(self._tokenise(json.dumps(caps), users))
        return full_t, caps_t


def _urllib_getter(ctx: ssl.SSLContext | None) -> Getter:
    def get(url: str) -> bytes:
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=15, context=ctx) as resp:
            data: bytes = resp.read()
            return data
    return get


def _base_url(spec: str) -> str:
    return spec if re.match(r"^https?://", spec) else f"https://{spec}"


def from_live(bridge_specs: Sequence[str], get: Getter, env: Mapping[str, str]) -> dict[str, Any]:
    salt = env.get("HUE_BRIDGE_UI_TOKEN_SALT", "").encode()
    out = []
    for spec in bridge_specs:
        base = _base_url(spec)
        pub = json.loads(get(f"{base}/api/0/config"))  # unauthenticated subset: bridgeid
        bridge_id = str(pub["bridgeid"]).upper()
        key = env.get(f"HUE_BRIDGE_UI_KEY_{bridge_id}")
        if not key:
            raise SystemExit(f"inventory: env HUE_BRIDGE_UI_KEY_{bridge_id} not set")
        full, caps = _LiveBridge(base, key, get, salt).read()
        host = re.sub(r"^https?://", "", base).split("/")[0]
        out.append(analyse(full, caps, host))
    return build(out, "live")


# --------------------------------------------------------------------------- render

def render_md(gt: Mapping[str, Any]) -> str:
    bridges = list(gt["bridges"].values())
    lines = [
        "# Ground truth (generated)",
        "",
        f"Generated by `scripts/inventory.py` from `{gt['source']}`; do not edit by hand. "
        "Source of truth: `docs/ground-truth.json` (keyed by bridge id).",
        "",
        "| Bridge | Name | IP | API | Rules | Enabled | Disabled | Zombie | Orphan virtual | "
        "Scenes | Sensors | Schedules | Rlinks | Lights | Groups |",
        "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for b in bridges:
        c = b["counts"]
        lines.append(
            f"| {b['bridge_id']} | {b['name']} | {b['ip']} | {b['apiversion']} | {c['rules']} | "
            f"{b['rules_by_status']['enabled']} | {b['disabled']} | {b['zombies']} | "
            f"{b['orphan_virtual_sensors']['count']} | {c['scenes']} | {c['sensors']} | {c['schedules']} | "
            f"{c['resourcelinks']} | {c['lights']} | {c['groups']} |"
        )
    lines += ["", "## References (`hue_bridge_ui.core.refs`)", "",
              "| Bridge | Rule conditions | Rule actions | Rule body scenes | Schedule targets | Link refs |",
              "|---|---|---|---|---|---|"]
    tot: Counter[str] = Counter()
    for b in bridges:
        r = b["refs"]
        tot.update(r)
        lines.append(f"| {b['bridge_id']} | {r['rule_condition']} | {r['rule_action']} | {r['rule_body_scene']} | "
                     f"{r['schedule_target']} | {r['resourcelink_link']} |")
    lines.append(f"| **total** | {tot['rule_condition']} | {tot['rule_action']} | {tot['rule_body_scene']} | "
                 f"{tot['schedule_target']} | {tot['resourcelink_link']} |")
    lines += ["", "## Capabilities", ""]
    if any(b["capabilities"] for b in bridges):
        lines += ["| Bridge | Rules avail | Schedules avail | Sensors avail | Rlinks avail | Scenes avail |",
                  "|---|---|---|---|---|---|"]
        for b in bridges:
            cap = b["capabilities"] or {}
            def av(k: str, cap: Mapping[str, Any] = cap) -> str:
                v = cap.get(k, {})
                return str(v.get("available", "?")) if isinstance(v, Mapping) else "?"
            lines.append(f"| {b['bridge_id']} | {av('rules')} | {av('schedules')} | {av('sensors')} | "
                         f"{av('resourcelinks')} | {av('scenes')} |")
    else:
        lines.append("Not read (offline fixture run); `--live` reads `/capabilities`.")
    lines += ["", "## Owners (tokenised; label = whitelist name, informational only)", ""]
    for b in bridges:
        lines += [f"### {b['bridge_id']} ({b['name']})", "",
                  "| Owner | Label | In whitelist | Rules | Scenes | Rlinks |", "|---|---|---|---|---|---|"]
        for o in b["owners"]:
            lines.append(f"| `{o['owner']}` | {o['label'] or ''} | {'yes' if o['in_whitelist'] else 'no'} | "
                         f"{o['rules']} | {o['scenes']} | {o['resourcelinks']} |")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def dump_json(gt: Mapping[str, Any]) -> str:
    return json.dumps(gt, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


# --------------------------------------------------------------------------- cli

def _render_cmd(argv: Sequence[str]) -> int:
    p = argparse.ArgumentParser(prog="inventory.py render")
    p.add_argument("--check", action="store_true")
    p.add_argument("--json", type=Path, default=DEFAULT_JSON)
    p.add_argument("--md", type=Path, default=DEFAULT_MD)
    a = p.parse_args(argv)
    want = render_md(json.loads(a.json.read_text(encoding="utf-8")))
    if a.check:
        have = a.md.read_text(encoding="utf-8") if a.md.exists() else ""
        if have != want:
            print(f"{a.md} is stale: re-run `scripts/inventory.py render`")
            return 1
        print("table matches json")
        return 0
    a.md.write_text(want, encoding="utf-8")
    print(f"wrote {a.md}")
    return 0


def _ssl_context(ca: Path | None, insecure: bool) -> ssl.SSLContext:
    if ca is not None:
        ctx = ssl.create_default_context(cafile=str(ca))
        ctx.check_hostname = False  # bridge leaf CN is the bridge id, not the IP
        return ctx
    if insecure:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        return ctx
    raise SystemExit("inventory: --live needs --ca <hue bridge CA pem> or --insecure-tls")


def main(argv: Sequence[str] | None = None, *, get: Getter | None = None,
         env: Mapping[str, str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args[:1] == ["render"]:
        return _render_cmd(args[1:])
    p = argparse.ArgumentParser(prog="inventory.py")
    src = p.add_mutually_exclusive_group()
    src.add_argument("--fixtures", type=Path, default=None)
    src.add_argument("--live", action="store_true")
    p.add_argument("--bridges", default="")
    p.add_argument("--ca", type=Path, default=None)
    p.add_argument("--insecure-tls", action="store_true")
    p.add_argument("--dry-run", action="store_true", help="print the JSON, write nothing")
    p.add_argument("--json", type=Path, default=DEFAULT_JSON)
    p.add_argument("--md", type=Path, default=DEFAULT_MD)
    a = p.parse_args(args)
    if a.live:
        specs = [s for s in a.bridges.split(",") if s]
        if not specs:
            p.error("--live needs --bridges")
        getter = get or _urllib_getter(_ssl_context(a.ca, a.insecure_tls))
        gt = from_live(specs, getter, os.environ if env is None else env)
    else:
        gt = from_fixtures(a.fixtures or DEFAULT_FIXTURES)
    if a.dry_run:
        sys.stdout.write(dump_json(gt))
        return 0
    a.json.parent.mkdir(parents=True, exist_ok=True)
    a.json.write_text(dump_json(gt), encoding="utf-8")
    a.md.write_text(render_md(gt), encoding="utf-8")
    print(f"wrote {a.json} and {a.md} ({len(gt['bridges'])} bridges)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
