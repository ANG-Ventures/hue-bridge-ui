"""`hue-bridge-ui-engine` host-side CLI (exemption list, no Hue access).

    python -m hue_bridge_ui.engine init --state DIR            mint the engine bridge id + its CA/leaf (0600)
    python -m hue_bridge_ui.engine linkbutton --state DIR [--seconds 30]   open the virtual link button
    python -m hue_bridge_ui.engine unsuppress --state DIR RULE  clear a rule_loop suppression
    python -m hue_bridge_ui.engine fires --state DIR [--since SEQ]
    python -m hue_bridge_ui.engine serve --state DIR            the engine process (HUE_BRIDGE_UI_ENGINE on|off)

`linkbutton` and `unsuppress` talk to the RUNNING engine through request files in its state dir (the
engine consumes them on its next tick); nothing here opens a socket. A start refusal prints its runbook
section (`docs/runbooks/engine-start-refusals.md`) and exits 2.
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import subprocess
import sys
import time
from collections.abc import Sequence
from pathlib import Path

__all__ = ["main"]


def _openssl(*args: str) -> None:
    subprocess.run(["openssl", *args], check=True, capture_output=True)


def init(state: Path, host: str) -> str:
    """Mint `02` + 14 random hex (locally administered; never a Signify-assigned Hue id) and the engine's CA + leaf."""
    state.mkdir(parents=True, exist_ok=True, mode=0o700)
    idf = state / "bridge-id"
    if idf.exists():
        return idf.read_text().strip()
    bid = ("02" + secrets.token_hex(7)).upper()
    pki = state / "pki"
    pki.mkdir(mode=0o700, exist_ok=True)
    old = os.umask(0o077)
    try:
        _openssl("ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", str(pki / "ca.key"))
        _openssl("req", "-x509", "-new", "-key", str(pki / "ca.key"), "-out", str(pki / "ca.pem"), "-days", "3650",
                 "-subj", f"/O=hue-bridge-ui-engine/CN={bid} CA", "-addext", "basicConstraints=critical,CA:TRUE",
                 "-addext", "keyUsage=critical,keyCertSign,cRLSign")
        _openssl("ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", str(pki / "leaf.key"))
        _openssl("req", "-new", "-key", str(pki / "leaf.key"), "-out", str(pki / "leaf.csr"),
                 "-subj", f"/O=hue-bridge-ui-engine/CN={bid.lower()}")
        (pki / "leaf.ext").write_text(f"basicConstraints=CA:FALSE\nkeyUsage=digitalSignature\n"
                                      f"extendedKeyUsage=serverAuth\nsubjectAltName=DNS:{host}\n")
        _openssl("x509", "-req", "-in", str(pki / "leaf.csr"), "-CA", str(pki / "ca.pem"), "-CAkey",
                 str(pki / "ca.key"), "-CAcreateserial", "-out", str(pki / "leaf.pem"), "-days", "3650",
                 "-extfile", str(pki / "leaf.ext"))
    finally:
        os.umask(old)
    idf.write_text(bid + "\n")
    return bid


def request(state: Path, kind: str, body: dict[str, object]) -> Path:
    d = state / "requests"
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    p = d / f"{time.time_ns()}-{kind}.json"
    p.write_text(json.dumps({"kind": kind, **body}))
    return p


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="hue-bridge-ui-engine")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("init", "linkbutton", "unsuppress", "fires", "serve"):
        sp = sub.add_parser(name)
        sp.add_argument("--state", type=Path, required=True)
        if name == "init":
            sp.add_argument("--host", default="hue-bridge-ui-engine")
        if name == "linkbutton":
            sp.add_argument("--seconds", type=float, default=30.0)
        if name == "unsuppress":
            sp.add_argument("rule")
        if name == "fires":
            sp.add_argument("--since", type=int, default=0)
    a = ap.parse_args(argv)
    if a.cmd == "init":
        print(init(a.state, a.host))
        return 0
    if a.cmd == "linkbutton":
        request(a.state, "linkbutton", {"seconds": a.seconds})
        print(f"link button open for {a.seconds:g} s (consumed by the running engine on its next tick)")
        return 0
    if a.cmd == "unsuppress":
        request(a.state, "unsuppress", {"rule": str(a.rule)})
        return 0
    if a.cmd == "fires":
        p = a.state / "fires" / "fires.jsonl"
        for line in p.read_text(encoding="utf-8").splitlines() if p.exists() else []:
            if line.strip() and int(json.loads(line)["seq"]) > a.since:
                print(line)
        return 0
    from hue_bridge_ui.engine.serve import run
    return run(a.state)


if __name__ == "__main__":
    sys.exit(main())
