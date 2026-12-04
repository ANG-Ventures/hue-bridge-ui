"""The re-read-before-act class is ENFORCED, not reviewed.

Every site in hue_bridge_ui/stream and hue_bridge_ui/writer that
  (a) sends a bridge write (a v1 `_session.send`, a v2 `_session.send_v2`, a RestoreHandle `__send`),
  (b) journals an `effect_restore` record (the only record that can say `verified: ok`), or
  (c) appends a `restored` obligation event (clears an obligation for good)
is lexically preceded, in its own function, by a call to that module's recheck entry point; or sits in a function
whose every in-package caller does that first. And every alert / notice / `on_*` callback is invoked only inside a
function named `_notify` (which swallows and logs the callback's failure).

Reverting any of these sites (write_many's per-light recheck, the engine's `_verified_now` before an `ok`/`restored`,
an alert called around `_notify`) turns this RED. `run()` takes source overrides so the mutants below prove it."""

from __future__ import annotations

import ast
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCOPE = ("hue_bridge_ui/stream", "hue_bridge_ui/writer", "hue_bridge_ui/control/sequence.py")
# the recheck entry points (one per write path) and what each one proves
RECHECKS = {
    "_recheck_restore",   # sequence helper + holder, immediately before op-bound restore
    "_recheck",           # writer/restore.py RestoreHandle: not released + op still allowed (per light, per PUT)
    "_recheck_at_send",   # writer/writer.py + writer/v2.py: interlock / holder / GC victim on a fresh read
    "recheck",            # core.cleanup.recheck (foreign_delete) and _send_device's injected re-read
    "_verified_now",      # stream/engine.py: light reachable + signature AND holder, before `ok` / `restored`
}
# the raw send primitive behind RestoreHandle.__send: `mint` hands it to the handle, which rechecks before calling it
PRIMITIVES = {("hue_bridge_ui/writer/restore.py", "send")}
SEND_ATTRS = {"send", "send_v2", "__send"}
CALLBACK_ATTRS = {"_alert", "_on_alert", "_on_notice"}


@dataclass(frozen=True)
class Site:
    path: str
    func: str
    line: int
    what: str


def _sources(overrides: Mapping[str, str] | None = None) -> dict[str, str]:
    out: dict[str, str] = {}
    for d in SCOPE:
        directory = ROOT / d
        for p in ([directory] if directory.is_file() else sorted(directory.glob("*.py"))):
            rel = p.relative_to(ROOT).as_posix()
            out[rel] = (overrides or {}).get(rel, p.read_text(encoding="utf-8"))
    return out


def _funcs(tree: ast.AST) -> Iterator[tuple[list[ast.FunctionDef | ast.AsyncFunctionDef], ast.AST]]:
    """(enclosing function chain, node) for every node."""
    def walk(node: ast.AST, chain: list[ast.FunctionDef | ast.AsyncFunctionDef]) -> Iterator[
            tuple[list[ast.FunctionDef | ast.AsyncFunctionDef], ast.AST]]:
        for child in ast.iter_child_nodes(node):
            c = chain + [child] if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) else chain
            yield c, child
            yield from walk(child, c)
    yield from walk(tree, [])


def _callee(call: ast.Call) -> str | None:
    f = call.func
    return f.attr if isinstance(f, ast.Attribute) else f.id if isinstance(f, ast.Name) else None


def _receiver(call: ast.Call) -> str:
    return ast.unparse(call.func.value) if isinstance(call.func, ast.Attribute) else ""


def _is_send(call: ast.Call) -> bool:
    name = _callee(call)
    if name == "write" and _receiver(call) == "handle":
        return True
    if name not in SEND_ATTRS:
        return False
    return name == "__send" or "_session" in _receiver(call)  # never the DTLS transport (frames, not REST)


def _journals_restore(call: ast.Call) -> bool:
    return _callee(call) == "_log" and bool(call.args) and ast.unparse(call.args[0]).endswith("effect_restore")


def _appends_restored(call: ast.Call) -> bool:
    if _callee(call) != "append_obligation" or len(call.args) < 2:
        return False
    return any(isinstance(n, ast.Constant) and n.value == "restored" for n in ast.walk(call.args[1]))


def _calls_recheck_before(fn: ast.AST, line: int) -> bool:
    def own_nodes(node: ast.AST) -> Iterator[ast.AST]:
        yield node
        for child in ast.iter_child_nodes(node):
            if not isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                yield from own_nodes(child)
    return any(isinstance(n, ast.Call) and _callee(n) in RECHECKS and n.lineno < line for n in own_nodes(fn))


def sites(overrides: Mapping[str, str] | None = None) -> tuple[list[Site], list[Site]]:
    """(act sites, callback invocations) with their enclosing function."""
    acts, callbacks = [], []
    for rel, src in _sources(overrides).items():
        for chain, node in _funcs(ast.parse(src)):
            if not isinstance(node, ast.Call):
                continue
            func = chain[-1].name if chain else "<module>"
            what = None
            if _is_send(node):
                what = "send"
            elif _journals_restore(node):
                what = "effect_restore"
            elif _appends_restored(node):
                what = "restored"
            if what:
                acts.append(Site(rel, func, node.lineno, what))
            name = _callee(node)
            if name in CALLBACK_ATTRS or (name or "").startswith("on_") and isinstance(node.func, ast.Attribute):
                callbacks.append(Site(rel, func, node.lineno, name or ""))
    return acts, callbacks


def violations(overrides: Mapping[str, str] | None = None) -> list[str]:
    srcs = _sources(overrides)
    trees = {rel: ast.parse(src) for rel, src in srcs.items()}
    fn_at: dict[tuple[str, str], list[ast.AST]] = {}
    calls_of: dict[str, list[tuple[ast.AST, int]]] = {}  # function name -> (enclosing fn, line) of each call
    for rel, tree in trees.items():
        for chain, node in _funcs(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                fn_at.setdefault((rel, node.name), []).append(node)
            if isinstance(node, ast.Call) and chain and _callee(node):
                calls_of.setdefault(_callee(node) or "", []).append((chain[-1], node.lineno))
    bad: list[str] = []
    acts, callbacks = sites(overrides)
    for s in acts:
        if (s.path, s.func) in PRIMITIVES:
            continue
        fns = fn_at.get((s.path, s.func), [])
        if any(_calls_recheck_before(f, s.line) for f in fns if f.lineno <= s.line <= (f.end_lineno or 0)):
            continue
        callers = calls_of.get(s.func, [])
        if callers and all(_calls_recheck_before(f, ln) for f, ln in callers):
            continue  # "a function that calls it first": every caller rechecks before calling this one
        bad.append(f"{s.path}:{s.line} {s.what} in {s.func}() is not preceded by a recheck ({sorted(RECHECKS)})")
    for c in callbacks:
        if c.func != "_notify":
            bad.append(f"{c.path}:{c.line} callback {c.what}() invoked in {c.func}(), not through _notify")
    return bad


def test_every_write_and_verification_site_goes_through_the_recheck() -> None:
    assert violations() == []


def test_the_scan_sees_every_known_site() -> None:
    """The guard is only as good as its census: each site is found, so a rename cannot silently drop it."""
    acts, callbacks = sites()
    found = {(s.path, s.func, s.what) for s in acts}
    for want in [("hue_bridge_ui/writer/restore.py", "one", "send"), ("hue_bridge_ui/writer/restore.py", "_write", "send"),
                 ("hue_bridge_ui/writer/v2.py", "_one", "send"), ("hue_bridge_ui/writer/writer.py", "_one", "send"),
                 ("hue_bridge_ui/writer/writer.py", "_foreign_delete", "send"),
                 ("hue_bridge_ui/stream/engine.py", "_journal_restore", "effect_restore"),
                 ("hue_bridge_ui/stream/engine.py", "restore_obligation", "restored"),
                 ("hue_bridge_ui/control/sequence.py", "_finish", "send")]:
        assert want in found, want
    # every effect_restore record is written in ONE place
    assert {s.func for s in acts if s.what == "effect_restore"} == {"_journal_restore"}
    # every sequence journal site goes through that one place, and the sequence engine sends only in _finish
    seq = ast.parse(_sources()["hue_bridge_ui/control/sequence.py"])
    journals = {chain[-1].name for chain, n in _funcs(seq) if isinstance(n, ast.Call) and chain
                and _callee(n) in ("_journal_restore", "_log", "append_obligation")}
    assert journals == {"_finish", "start_sequence"}, journals  # start_sequence logs only effect_intent
    assert {s.func for s in acts if s.path == "hue_bridge_ui/control/sequence.py"} == {"_finish"}
    assert {(c.path, c.what) for c in callbacks} >= {("hue_bridge_ui/stream/engine.py", "_on_alert"),
                                                     ("hue_bridge_ui/stream/engine.py", "_on_notice"),
                                                     ("hue_bridge_ui/writer/writer.py", "_alert"),
                                                     ("hue_bridge_ui/writer/restore.py", "on_ack")}


def _mutate(rel: str, old: str, new: str) -> dict[str, str]:
    src = (ROOT / rel).read_text(encoding="utf-8")
    assert src.count(old) == 1, f"{rel}: anchor matched {src.count(old)}x"
    return {rel: src.replace(old, new)}


@pytest.mark.parametrize("rel,old,new", [
    # write_many's worker sends without its own recheck
    ("hue_bridge_ui/writer/restore.py", "                self._recheck(item[0])  # per light", "                pass  # per light"),
    # an `ok` effect_restore journaled without the light+holder re-read
    ("hue_bridge_ui/stream/engine.py", "                ok, rb = self._verified_now(cid, light, pre, gamut)",
     "                ok, rb = True, None"),
    # obligation site: `restored` appended on a readback without the holder re-read
    ("hue_bridge_ui/stream/engine.py", "                    ok, rb = self._verified_now(cid, light, pre)",
     "                    ok, rb = True, {}"),
    # an effect_restore record written outside `_journal_restore`
    ("hue_bridge_ui/stream/engine.py", "        self._log(HostKind.effect_restore, {\"op_id\": op_id, \"light\": light, \"principal\": principal, **out})",
     "        self._log(HostKind.effect_restore, {\"op_id\": op_id, \"light\": light, \"principal\": principal, **out})\n"
     "\n    def _shadow(self, op_id: str) -> None:\n        self._log(HostKind.effect_restore, {\"op_id\": op_id})"),
    # an alert callback called directly from the run loop
    ("hue_bridge_ui/stream/engine.py", "                    self._notify(\"effect_degraded\", ",
     "                    self._on_alert(\"effect_degraded\", self.bridge_id, "),
    # writer: the alert hook called directly
    ("hue_bridge_ui/writer/writer.py", "            self._notify(\"write_failed\", self.bridge_id, f\"{rid} op {len(ops_done)}: {e}\")",
     "            self._alert(\"write_failed\", self.bridge_id, f\"{rid} op {len(ops_done)}: {e}\")"),
    ("hue_bridge_ui/control/sequence.py", "                    self._recheck_restore(eng, op, lights)\n", ""),
    # the v1 writer's post-intent recheck dropped
    ("hue_bridge_ui/writer/writer.py", "        self._recheck_at_send(rid, i, addr)\n", ""),
    # adopt/release: the status PUT sent without the post-intent recheck
    ("hue_bridge_ui/writer/writer.py",
     "            self._recheck_at_send(rid, i, addr)  # adopt: re-read-before-act after the durable intent\n", ""),
    # adopt/release: lost_race alerted around _notify
    ("hue_bridge_ui/writer/writer.py", "            self._notify(\"lost_race\", self.bridge_id, f\"{rid} op {i} {canonical(addr)}\")\n"
     "        self._log(RecordKind.outcome, {\"receipt_id\": rid, \"op\": i, \"outcome\": outcome.value, \"post_image\": post,\n"
     "                                       \"created_id\": None})",
     "            self._alert(\"lost_race\", self.bridge_id, f\"{rid} op {i} {canonical(addr)}\")\n"
     "        self._log(RecordKind.outcome, {\"receipt_id\": rid, \"op\": i, \"outcome\": outcome.value, \"post_image\": post,\n"
     "                                       \"created_id\": None})"),
])
def test_reverting_a_site_turns_the_contract_red(rel: str, old: str, new: str) -> None:
    assert violations() == []
    assert violations(_mutate(rel, old, new)) != []
