"""kill -9 inside step 5 of an import (the trial plan): a REAL child process
runs `start_trial` on the Mid Closet cluster and is SIGKILLed between op k and op k+1 of the ONE writer plan
(every k), plus mid-op (a disabling adopt's PUT sent, no outcome) and after the plan closed but before the
record went `trial`. Then a fresh writer reopens the same journal.

Declared outcome, for every kill point:
  * the reconciler closes the plan; every journaled op is in the receipt as journaled, an intent-only adopt is
    `ok` iff the bridge shows its status write, else `unknown`; nothing is re-sent;
  * the record stays `diffed` (step 5 never reached `trial`);
  * `check_imports` raises `switch_unbound` exactly when the switch is left with adopt-disabled originals and
    no enabled rule of ours bound to it;
  * `restore` then puts the bridge back: ours gone, the originals enabled exactly as before, every adoption
    released, nothing foreign deleted (byte-equal outside the volatile fields).
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import textwrap
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from hue_bridge_ui.backend.hue_v1_rules import HueV1RulesBackend
from hue_bridge_ui.core.receipts import OpKind
from hue_bridge_ui.importer import flow
from hue_bridge_ui.writer.allowlist import Allowlist
from tests._fixtures import DEV_BRIDGE
from hue_bridge_ui.writer.journal import Journal, pending_plans
from hue_bridge_ui.writer.writer import BridgeWriter
from tests._fixtures import REPO
from tests.compiler.rulesim import RuleBridge
from tests.fakebridge import PKI, serve, synthetic_key
from tests.importer.conftest import MID_CLOSET, MID_SWITCH, import_rig_bridge

# Mid Closet: 24 adopts (17 rules, 2 memory sensors, 4 scenes, the bundle) + 4 compiled rule creates
N_ADOPT = 24
N_OURS = 6  # one memory sensor, four rules, one bundle
VOLATILE = ("lasttriggered", "timestriggered", "state")


@dataclass
class KRig:
    rb: RuleBridge
    port: int
    pki: PKI
    keyfile: Path
    tmp: Path
    w: BridgeWriter

    def writer(self) -> BridgeWriter:
        return BridgeWriter.open("127.0.0.1", DEV_BRIDGE, self.keyfile, journal=self.tmp / "j" / "j.jsonl",
                                 db=self.tmp / "state.db",
                                 allowlist=Allowlist(frozenset({DEV_BRIDGE}), frozenset({DEV_BRIDGE})),
                                 ca_path=self.pki.ca, port=self.port)

    def structure(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for cls in ("rules", "sensors", "scenes", "resourcelinks"):
            out[cls] = {rid: {k: v for k, v in body.items() if k not in VOLATILE}
                        for rid, body in json.loads(json.dumps(self.rb.dump[cls])).items()}
        return out


@pytest.fixture
def krig(tmp_path: Path, pki_dir: PKI, monkeypatch: pytest.MonkeyPatch) -> Iterator[KRig]:
    monkeypatch.setenv("HUE_BRIDGE_UI_IMPORT_BRIDGES", DEV_BRIDGE)
    monkeypatch.delenv("HUE_BRIDGE_UI_IMPORT_OWNER_LABELS", raising=False)
    ours, foreign = synthetic_key(), synthetic_key()
    rb = import_rig_bridge(ours, foreign)
    kf = tmp_path / "web.key"
    kf.write_text(ours + "\n")
    with serve(rb, pki_dir.leaf_cert, pki_dir.leaf_key) as port:
        k = KRig(rb, port, pki_dir, kf, tmp_path, None)  # type: ignore[arg-type]
        k.w = k.writer()
        try:
            yield k
        finally:
            k.w.close()


CHILD = textwrap.dedent('''
    import os, signal, sys
    sys.path.insert(0, {repo!r})
    from pathlib import Path
    from hue_bridge_ui.backend.hue_v1_rules import HueV1RulesBackend
    from hue_bridge_ui.core.receipts import RecordKind
    from hue_bridge_ui.importer import flow
    from hue_bridge_ui.writer.allowlist import Allowlist
    from hue_bridge_ui.writer.writer import BridgeWriter

    KILL_OP, KILL_AT = {op}, {at!r}
    die = lambda: os.kill(os.getpid(), signal.SIGKILL)
    w = BridgeWriter.open("127.0.0.1", {bid!r}, Path({key!r}), journal=Path({journal!r}), db=Path({db!r}),
                          allowlist=Allowlist(frozenset({{{bid!r}}}), frozenset({{{bid!r}}})),
                          ca_path=Path({ca!r}), port={port})
    orig_log, orig_send, orig_rec = w._log, w._session.send, w.record_import
    state = {{"op": -1}}

    def log(kind, payload):
        orig_log(kind, payload)
        if kind is RecordKind.intent:
            state["op"] = int(payload.get("op", -1))
        if kind is RecordKind.outcome and KILL_AT == "between" and int(payload.get("op", -1)) == KILL_OP:
            die()

    def send(method, path, body=None):
        out = orig_send(method, path, body)
        if KILL_AT == "after_send" and state["op"] == KILL_OP:
            die()
        return out

    def rec(import_id, st, record):
        if KILL_AT == "before_trial" and st == "trial":
            die()
        return orig_rec(import_id, st, record)

    w._log, w._session.send, w.record_import = log, send, rec
    be = HueV1RulesBackend({{{bid!r}: w}})
    flow.start_trial(be, {bid!r}, {iid!r})
    print("COMPLETED")
''')


def _points() -> list[tuple[int, str]]:
    # between op k and k+1 for every op of the plan (N_ADOPT adopts, then N_OURS creates; the adopt -> install
    # seam is k = N_ADOPT - 1); op 2 (/rules/101, enabled: its adopt PUTs the disable) sent with no outcome;
    # the plan closed, the record not yet `trial`
    return [(k, "between") for k in range(N_ADOPT + N_OURS - 1)] + [(2, "after_send"), (0, "before_trial")]


@pytest.mark.parametrize("op,at", _points(), ids=[f"{a}-{o}" for o, a in _points()])
def test_kill9_in_step5_has_declared_outcome(krig: KRig, op: int, at: str) -> None:
    be = HueV1RulesBackend({DEV_BRIDGE: krig.w})
    before = krig.structure()
    iid, p = flow.propose_import(be, DEV_BRIDGE, MID_CLOSET)
    assert len(p.fingerprints) == N_ADOPT and len(p.plan.ops) == N_OURS
    krig.w.close()  # the child takes the journal lock
    j = krig.tmp / "j" / "j.jsonl"
    src = CHILD.format(repo=str(REPO), op=op, at=at, bid=DEV_BRIDGE, key=str(krig.keyfile), journal=str(j),
                       db=str(krig.tmp / "state.db"), ca=str(krig.pki.ca), port=krig.port, iid=iid)
    env = {**os.environ, "HUE_BRIDGE_UI_IMPORT_BRIDGES": DEV_BRIDGE}
    child = subprocess.run([sys.executable, "-c", src], capture_output=True, text=True, timeout=120, env=env)
    assert child.returncode == -signal.SIGKILL, (child.returncode, child.stdout, child.stderr[-3000:])
    assert "COMPLETED" not in child.stdout
    plan_open = at != "before_trial"
    assert bool(pending_plans(Journal(j))) is plan_open

    # reopen: the reconciler closes the plan (declared outcome per op; nothing re-sent)
    sends_before = len(krig.rb.writes)
    krig.w = krig.writer()
    assert not pending_plans(Journal(j))
    assert krig.rb.writes[sends_before:] == []  # the reconciler only reads (`writes` logs PUT/POST/DELETE)
    rec = krig.w.store.import_record(iid)
    assert rec is not None and rec[1] == "diffed"
    be = HueV1RulesBackend({DEV_BRIDGE: krig.w})
    if plan_open:
        (r,) = [x for x in krig.w.recovered if x.source_snapshot.get("import_id") == iid]
        assert r.source_snapshot.get("recovered") is True
        landed_adopts = [o for o in r.ops if o.kind is OpKind.adopt]
        want = min(op + 1, N_ADOPT) if at == "between" else op + 1  # after_send: op 2's intent is in the WAL
        assert len(landed_adopts) == want, len(landed_adopts)
        # NO reap here: Restore itself must remove our landed creates before it releases

    # the switch has an originally enabled rule bound to its button events that is now disabled, and
    # no enabled rule outside the cluster (ours) bound to them
    bound = f"/sensors/{MID_SWITCH}/state/buttonevent"
    disabled = [rid for rid in p.enabled if krig.rb.dump["rules"][rid]["status"] == "disabled"
                and bound in json.dumps(krig.rb.dump["rules"][rid]["conditions"])]
    ours_bound = [rid for rid, b in krig.rb.dump["rules"].items() if b.get("status") == "enabled"
                  and rid not in p.read.cluster.rules and bound in json.dumps(b.get("conditions"))]
    found = flow.check_imports(be, DEV_BRIDGE, lambda *a: None)
    unbound = [d for k, d in found if k == "switch_unbound"]
    assert bool(unbound) == bool(disabled and not ours_bound), (found, disabled, ours_bound)

    flow.restore(be, DEV_BRIDGE, iid)
    assert krig.structure() == before
    assert krig.w.store.adopted_rows() == []
    rec = krig.w.store.import_record(iid)
    assert rec is not None and rec[1] == "restored"
    assert flow.check_imports(be, DEV_BRIDGE, lambda *a: None) == []
