#!/usr/bin/env python3
"""Recording proxy: the independent floor under every write. EXEMPT MUTATOR: it
forwards the requests Hue Bridge UI's `BridgeWriter` sends; it originates none of its own.

Hue Bridge UI's MUTATING session is pointed at this proxy (`BridgeWriter.open(write_via=...)`). The
proxy terminates TLS with its own test CA (leaf CN = bridge id), and for every request:

  1. tokenises the key in the path (`key:web` / `key:canary` / `key:<hmac8>`), parses the
     address with `core.address.parse` (username discarded);
  2. BEFORE forwarding, reads the live target with its OWN read-only client and runs the
     permit check: `ownership()` × `WriteKind` via `permitted()`, plus the target-ownership
     rule over `refs()` of the body (embedded refs), plus the reverse-reference check on a
     delete. Ownership uses the proxy's OWN receipt index, built from the creates it
     forwarded (never from `BridgeWriter`'s store);
  3. appends the request line `{ts, method, addr, body_sha256, source, key, permitted, reason}`
     to the run log BEFORE forwarding (a prohibited write that lands but
     whose response is lost must still be on the record), then forwards to the bridge (pinned
     Hue CA, SNI + CN = bridge id) and appends `{outcome_of: ts, status, outcome}` after:
     `ok`, or `unknown:<error>` when the transport or the response decoding failed.

The gate: every `source=Hue Bridge UI` mutating line is `permitted`. `unexplained()` lists the ones
that are not. The proxy records and forwards; it does not block (it is a recorder, not a
second writer).
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any

import httpx

from hue_bridge_ui.bridge.client import DEFAULT_CA, KEY_SHAPE, BridgeError, ReadOnlyBridgeClient, bridge_ssl_context
from hue_bridge_ui.core.address import Address, AddressError, Class, Resource, canonical, parse
from hue_bridge_ui.core.adopt import adopt_fingerprint, adoption_legs
from hue_bridge_ui.core.bundle import bundle_problems
from hue_bridge_ui.core.cleanup import cascade_set, fingerprint
from hue_bridge_ui.core.ownership import (MappingView, Ownership, OwnershipContext, WriteKind, classify, permitted,
                                   write_kind)
from hue_bridge_ui.core.receipts import OpKind, OpOutcome, Receipt, ReceiptOp, verify_chain
from hue_bridge_ui.core.refs import RefsError, check_compiled_schedule, check_targets, check_v2_write, reverse_refs
from hue_bridge_ui.writer.writer import (bridge_read, device_config_violation, is_device_config, poison_waived,
                                  referrer_identity)
from tests.fakebridge import TLSServer
from tests.harness.coordinator import admitted, request_identity, require_owner, validate_ack, validate_v2_ack

__all__ = ["ProxyLine", "RecordingProxy", "TransportDropped", "serve_proxy"]


class TransportDropped(Exception):
    """Fault injection: the handler closes the connection without answering."""


_CLASSES = (Class.lights, Class.groups, Class.scenes, Class.rules, Class.schedules, Class.sensors,
            Class.resourcelinks)


@dataclass(frozen=True)
class ProxyLine:
    ts: float
    method: str
    addr: str
    body_sha256: str
    source: str
    key: str
    permitted: bool
    reason: str
    status: int = 0
    outcome: str = "pending"  # pending (logged, not yet answered) | ok | unknown:<error>

    def as_json(self) -> dict[str, Any]:
        return dict(self.__dict__)


@dataclass
class _Index:
    """The proxy's own receipts: one synthetic create receipt per resource it saw created."""

    by: dict[tuple[str, Class, str], Receipt] = field(default_factory=dict)
    # ID_POISONED: for each resource it saw created, the foreign rules that ALREADY named the id the
    # bridge handed out, read before the create -> their `referrer_identity`. Only these waive a delete's reverse ref
    poisoned: dict[tuple[str, Class, str], dict[str, str]] = field(default_factory=dict)

    def lookup(self, bridge_id: str, cls: Class, id: str) -> Receipt | None:
        return self.by.get((bridge_id, cls, id))


@dataclass
class RecordingProxy:
    bridge_id: str
    upstream_host: str
    upstream_port: int
    upstream_ca: Path
    reader: ReadOnlyBridgeClient  # the proxy's OWN read-only view (web key; reads only)
    keys: Mapping[str, str]  # raw key -> label ("web", "canary"); only these may pass
    log_path: Path
    lines: list[ProxyLine] = field(default_factory=list)
    index: _Index = field(default_factory=_Index)
    _lock: threading.Lock = field(default_factory=threading.Lock)
    # mutating forwards between forward() entry and return, so the drain sees handlers still in their
    # _view()/permit() reads; while `_draining`, reopen() admits no new one
    _active: int = 0
    _draining: bool = False
    # listener generation: reopen() bumps it, fencing every handler of an older listener
    _gen: int = 0
    # RigLease.fence: once this run may no longer own the bridge, no write passes
    fence: Callable[[], str | None] | None = None
    # the writer's journal. A DELETE on a NOT-ours resource is permitted only when the journal
    # holds a foreign-delete intent for that address (an intent carrying `predicate`, journaled before the send)
    journal: Path | None = None
    # P4D live selection: every import status PUT must also identify a nonce-owned original in this run's ledger.
    import_canary_check: Callable[[Address], bool] | None = None
    # foreign delete fault injection: after this many forwarded foreign DELETEs, every further one is dropped before
    # it reaches the bridge (the writer sees a transport failure). None = off
    drop_deletes_after: int | None = None
    _fdeletes: int = 0

    def __post_init__(self) -> None:
        require_owner(self.upstream_host, self.bridge_id)
        self._up = httpx.Client(verify=bridge_ssl_context(self.upstream_ca), timeout=15)
        self._base = f"https://{self.upstream_host}:{self.upstream_port}"
        self._sni = {"sni_hostname": self.bridge_id.lower()}

    # ------------------------------------------------------------------ permit check
    def _view(self, lights_only: bool = False) -> dict[tuple[Class, str], Resource]:
        """The bridge as the permit judges it. `lights_only`: a write whose verdict needs nothing but the lights (a
        light's own state; a v2 configuration's members) skips the full GET (~0.46 s on Middle per write)."""
        if lights_only:
            lights = bridge_read(lambda: self.reader.get_class("lights"))
            return {(Class.lights, str(i)): Resource(Class.lights, str(i), b) for i, b in (lights or {}).items()}
        full = bridge_read(self.reader.full)
        return {(c, str(i)): Resource(c, str(i), b) for c in _CLASSES for i, b in (full.get(c.value) or {}).items()}

    def _ctx(self, view: Mapping[tuple[Class, str], Resource]) -> OwnershipContext:
        return OwnershipContext(frozenset({"key:web"}), self.index, self.bridge_id, MappingView(view))

    def _schedule_body(self, body: Mapping[str, Any]) -> tuple[Mapping[str, Any] | None, str]:
        """the raw username in a schedule body's `command.address` must be one of the
        `sched` keys the proxy was given; returns the body with it re-tokenised `key:sched@<n>` for the
        compiled-shape check, or (None, why)."""
        cmd = body.get("command")
        a = cmd.get("address") if isinstance(cmd, Mapping) else None
        parts = a.split("/", 3) if isinstance(a, str) else []
        if len(parts) != 4 or parts[1] != "api":
            return None, "schedule_command_shape"
        if self.keys.get(parts[2]) != "sched":
            return None, "schedule_command_key_not_sched"
        out = json.loads(json.dumps(dict(body)))
        out["command"]["address"] = f"/api/{self.reader.generation(parts[2])}/{parts[3]}"
        return out, "ok"

    def permit_create(self, cls: Class, body: Any, key_label: str,
                      view: Mapping[tuple[Class, str], Resource] | None = None) -> tuple[bool, str]:
        if key_label != "web":
            return False, f"key_{key_label}_is_not_hue_bridge_ui_web"
        if cls is Class.schedules and isinstance(body, Mapping):
            tok, why = self._schedule_body(body)
            if tok is None:
                return False, why
            viol = check_compiled_schedule(Resource(cls, "$ref:new", tok))
            if viol:
                return False, f"create_schedule_{viol[0].code.lower()}"
            view = self._view() if view is None else view
            return self._embedded(Resource(cls, "$ref:new", tok), self._ctx(view), "create")
        if cls not in (Class.scenes, Class.rules, Class.sensors, Class.resourcelinks):
            return False, f"create_{cls.value}_not_permitted"
        if not isinstance(body, Mapping):
            return False, "create_without_body"
        if cls is Class.sensors and body.get("type") not in ("CLIPGenericStatus", "CLIPGenericFlag"):
            return False, "create_non_memory_sensor"
        if cls is Class.resourcelinks and bundle_problems(body):
            return False, "create_resourcelink_not_a_bundle"  # the only resourcelink Hue Bridge UI authors
        view = self._view() if view is None else view
        return self._embedded(Resource(cls, "$ref:new", body), self._ctx(view), "create")

    def permit(self, method: str, addr: Address, body: Any, key_label: str) -> tuple[bool, str]:
        if key_label != "web":
            return False, f"key_{key_label}_is_not_hue_bridge_ui_web"
        if method == "POST":
            return False, "post_to_a_resource"
        view = self._view(lights_only=method == "PUT" and addr.cls is Class.lights and addr.subpath == ("state",))
        ctx = self._ctx(view)
        live = view.get((addr.cls, addr.id))
        if live is None:
            return False, "target_missing"
        own = classify(live, ctx).ownership
        kind = write_kind(method, addr)
        if is_device_config(own, method, addr, live.body):
            kind = WriteKind.device_config  # the writer's own classifier (one definition)
        if method == "DELETE" and own in (Ownership.foreign, Ownership.adopted) and not addr.subpath:
            permit = self._journaled_row(addr, live)
            if permit is None:
                return False, f"{own.value}_delete_not_journaled"
            batch, children = permit
            victims = cascade_set(addr, view)
            removed = {addr, *victims}
            for victim in sorted(victims, key=canonical):  # what this DELETE garbage-collects
                vres = view[(victim.cls, victim.id)]
                if batch.get(canonical(victim)) != fingerprint(vres):
                    return False, f"cascade_not_journaled_{victim.cls.value}/{victim.id}"
                if children.get(canonical(victim)) != fingerprint(vres):
                    return False, f"cascade_preimage_not_journaled_{victim.cls.value}/{victim.id}"
                # a victim's permit is its link's; a resource OUTSIDE the journaled batch that names the victim now
                # would be left pointing at a garbage-collected resource
                for referrer, _ in reverse_refs(victim, list(view.values())):
                    if referrer.address not in removed:
                        return False, f"cascade_victim_referenced_{referrer.cls.value}/{referrer.id}"
            for referrer, _ in reverse_refs(addr, list(view.values())):
                return False, f"reverse_ref_{referrer.cls.value}/{referrer.id}"
            return True, "foreign_delete_journaled_row"
        if own is Ownership.recovered_claim and method == "PUT" and addr.cls is Class.sensors and \
                addr.subpath == ("state",) and body in ({"status": 0}, {"flag": False}):
            from hue_bridge_ui.core.sequence import recovered_sequence_stop
            if (live.body.get("type") == "CLIPGenericFlag") == ("flag" in body) and recovered_sequence_stop(addr.id, live.body,
                    {rid: res.body for (cls, rid), res in view.items() if cls is Class.rules}):
                return True, "recovered_sequence_stop"  # writer journals typed confirmation before forwarding
        if method == "PUT" and not addr.subpath and addr.cls in (Class.rules, Class.schedules) \
                and isinstance(body, Mapping) and set(body) == {"status"}:
            if self._journaled_adopt(addr, live, body):
                return True, "import_status_journaled"
        if not permitted(own, kind, addr.subpath, cls=addr.cls):
            return False, f"{own.value}_{kind.value}"
        if kind is WriteKind.device_config:
            why = device_config_violation(addr, body if isinstance(body, Mapping) else {}, live.body)
            return (False, "device_config_key") if why is not None else (True, f"{own.value}_{kind.value}")
        if method == "DELETE":
            # the writer's ID_POISONED identity waiver, by the SAME predicate: only for a resource this proxy saw
            # created (`permitted` above already refused any delete that is not ours), only for the rules that
            # named its id before that create, only while each is still that rule
            stale = self.index.poisoned.get((self.bridge_id, addr.cls, addr.id), {})
            waived = False
            for referrer, ref in reverse_refs(addr, list(view.values())):
                if classify(referrer, ctx).ownership is not Ownership.ours:
                    if poison_waived(stale, referrer):
                        waived = True
                        continue
                    return False, f"reverse_ref_{referrer.cls.value}/{referrer.id}"
            return True, "id_poisoned" if waived else f"{own.value}_{kind.value}"
        if addr.cls is Class.schedules and isinstance(body, Mapping) and "command" in body:
            tok, why = self._schedule_body(body)
            if tok is None:
                return False, why
            body = tok
        if own is Ownership.ours and not addr.subpath and isinstance(body, Mapping) and \
                not (addr.cls is Class.rules and dict(body) == {"status": "disabled"}):
            # (a disable-only modify adds no reference: target_drift's neutraliser)
            ok, why = self._embedded(Resource(live.cls, live.id, {**live.body, **body}), ctx, "modify")
            if not ok:
                return ok, why
        if isinstance(body, Mapping) and "scene" in body:
            scene = view.get((Class.scenes, str(body["scene"])))
            if scene is None:
                return False, "recall_scene_missing"
        return True, f"{own.value}_{kind.value}"

    # ------------------------------------------------------------------ v2
    def _v2_view(self, lights_only: bool = False) -> tuple[dict[tuple[Class, str], Resource], dict[str, Resource]]:
        """The bridge's v1 view plus every entertainment configuration (members resolved to v1 light ids).
        `lights_only`: everything but a DELETE (whose mirror group any v1 class may name) is judged on the lights."""
        rid_to_v1 = {str(x.get("id")): str(x.get("id_v1")) for x in bridge_read(lambda: self.reader.get_v2("light"))}
        configs: dict[str, Resource] = {}
        for c in bridge_read(lambda: self.reader.get_v2("entertainment_configuration")):
            body = {**c, "light_services": [{**ls, "id_v1": rid_to_v1.get(str(ls.get("rid")))}
                                            for ls in c.get("light_services") or [] if isinstance(ls, Mapping)]}
            configs[str(c["id"])] = Resource(Class.entertainment_configuration, str(c["id"]), body)
        return self._view(lights_only), configs

    def _v2_ctx(self, view: Mapping[tuple[Class, str], Resource], configs: Mapping[str, Resource]) -> OwnershipContext:
        full = {**view, **{(Class.entertainment_configuration, k): r for k, r in configs.items()}}
        mirrors = {str(r.body["id_v1"]).rsplit("/", 1)[1]: r for r in configs.values()
                   if str(r.body.get("id_v1", "")).startswith("/groups/")}
        return OwnershipContext(frozenset({"key:web"}), self.index, self.bridge_id, MappingView(full), mirrors)

    def permit_v2(self, method: str, path: str, body: Any, key_label: str) -> tuple[bool, str]:
        """The independent v2 permit check: the four v2 writes (`check_v2_write`), ownership x WriteKind on the
        live configuration from the proxy's OWN index, members `shared_unowned` lights through `state`."""
        if key_label != "web":
            return False, f"key_{key_label}_is_not_hue_bridge_ui_web"
        collection = path.rstrip("/") == "/clip/v2/resource/entertainment_configuration"
        why = check_v2_write(method, collection, body if isinstance(body, Mapping) or body is None else {})
        if why is not None:
            return False, "v2_write_not_allowed"
        view, configs = self._v2_view(lights_only=method != "DELETE")
        ctx = self._v2_ctx(view, configs)
        rid_to_v1 = {str(x.get("id")): str(x.get("id_v1")) for x in bridge_read(lambda: self.reader.get_v2("light"))}
        ent = {str(e.get("id")): str((e.get("renderer_reference") or {}).get("rid"))
               for e in bridge_read(lambda: self.reader.get_v2("entertainment"))}

        def members(b: Mapping[str, Any]) -> list[dict[str, Any]]:
            # light_services AND locations (entertainment services -> their light): the bridge streams to both
            rids = [str(ls.get("rid")) for ls in b.get("light_services") or [] if isinstance(ls, Mapping)]
            for sl in (b.get("locations") or {}).get("service_locations") or []:
                svc = sl.get("service") if isinstance(sl, Mapping) else None
                rids.append(ent.get(str((svc or {}).get("rid")), "unknown-service"))
            return [{"rid": r, "rtype": "light", "id_v1": rid_to_v1.get(r)} for r in dict.fromkeys(rids)]
        if collection:
            res = Resource(Class.entertainment_configuration, "$ref:new", {**body, "light_services": members(body)})
            return self._embedded(res, ctx, "create")
        try:
            addr = parse(path)
        except AddressError:
            return False, "unparseable_address"
        live = configs.get(addr.id)
        if live is None:
            return False, "target_missing"
        own = classify(live, ctx).ownership
        kind = write_kind(method, addr, body if isinstance(body, Mapping) else None)
        if not permitted(own, kind, (), cls=addr.cls):
            return False, f"{own.value}_{kind.value}"
        if method == "DELETE":  # deleting a configuration deletes its v1 mirror group: the writer's referrer gate
            v1 = str(live.body.get("id_v1", ""))
            if v1.startswith("/groups/"):
                for referrer, _ in reverse_refs(parse(v1), list(view.values())):
                    if classify(referrer, ctx).ownership is not Ownership.ours:
                        return False, f"reverse_ref_{referrer.cls.value}/{referrer.id}"
        if isinstance(body, Mapping) and ("light_services" in body or "locations" in body):
            res = Resource(addr.cls, addr.id, {**body, "light_services": members(body)})
            ok, why2 = self._embedded(res, ctx, "modify")
            if not ok:
                return ok, why2
        elif isinstance(body, Mapping) and body.get("action") == "start":
            ok, why2 = self._embedded(live, ctx, "start")  # streaming goes to the LIVE members: the writer's gate
            if not ok:
                return ok, why2
        return True, f"{own.value}_{kind.value}"

    def _learn_v2(self, method: str, path: str, body: Any, out: Any) -> None:
        if method == "POST" and isinstance(out, dict):
            rid = next((d.get("rid") for d in out.get("data") or [] if isinstance(d, dict)), None)
            if isinstance(rid, str):
                a = Address(Class.entertainment_configuration, rid)
                op = ReceiptOp(a, OpKind.create, None, {"metadata": dict((body or {}).get("metadata") or {})},
                               OpOutcome.ok)
                self.index.by[(self.bridge_id, a.cls, rid)] = Receipt("proxy:" + rid, self.bridge_id, "proxy", "",
                                                                      "proxy", (op,))
        elif method == "DELETE":
            try:
                a = parse(path)
            except AddressError:
                return
            # the ack alone does not prove it gone (the writer keeps its record until a readback shows absence):
            # forget the creation only when the bridge no longer lists it, so a retry / cleanup stays explained
            try:
                still = any(str(c.get("id")) == a.id
                            for c in bridge_read(lambda: self.reader.get_v2("entertainment_configuration")))
            except BridgeError:
                still = True
            if not still:
                self.index.by.pop((self.bridge_id, a.cls, a.id), None)

    def _forward_v2(self, method: str, raw_path: str, raw_body: bytes, key: str) -> tuple[int, bytes]:
        label = self.keys.get(key)
        if label is None:
            self.record(ProxyLine(time.time(), method, "?", "", "Hue Bridge UI", "key:unknown", False, "unknown_key", 403,
                                  "refused"))
            return 403, b'{"errors":[{"description":"unauthorized user"}],"data":[]}'
        body = json.loads(raw_body) if raw_body else None
        try:
            addr_s = raw_path if raw_path.rstrip("/").endswith("/entertainment_configuration") else canonical(parse(raw_path))
        except AddressError:
            addr_s = "?"
        mutating = method in ("PUT", "POST", "DELETE")
        ok, why = (True, "read") if not mutating else self.permit_v2(method, raw_path, body, label)
        lost = self.fence() if mutating and self.fence is not None else None
        if lost is not None:
            self.record(ProxyLine(time.time(), method, addr_s, hashlib.sha256(raw_body).hexdigest(), "Hue Bridge UI",
                                  f"key:{label}", False, "lease_lost", 503, "refused"))
            return 503, json.dumps({"errors": [{"description": f"rig lease lost: {lost}"}], "data": []}).encode()
        idx = self.record(ProxyLine(time.time(), method, addr_s, hashlib.sha256(raw_body).hexdigest(), "Hue Bridge UI",
                                    f"key:{label}", ok, why)) if mutating else -1
        status = 0
        try:
            with admitted(self.upstream_host, self.bridge_id, request_identity("v2", method, raw_path, body)) \
                    if mutating else nullcontext():
                resp = self._up.request(method, self._base + raw_path, content=raw_body or None, extensions=self._sni,
                                        headers={"hue-application-key": key, "Content-Type": "application/json"})
                status = resp.status_code
                out = resp.json() if resp.content else None
                if mutating:
                    validate_v2_ack(status, out, method, raw_path)
                    self.settle(idx, status, "ok" if status < 300 else "refused")
                    if status < 300:
                        self._learn_v2(method, raw_path, body, out)
        except Exception as e:
            if mutating:
                self.settle(idx, status, f"unknown:{type(e).__name__}")
            raise
        return resp.status_code, resp.content

    def permit_delete(self, addr: Address, key_label: str = "web") -> tuple[bool, str]:
        """The permit verdict a DELETE of `addr` would get, without sending anything."""
        return self.permit("DELETE", addr, None, key_label)

    def _journaled_adopt(self, addr: Address, live: Resource, body: Mapping[str, Any]) -> bool:
        """Independently bind a status PUT to an open WAL intent and a diffed cluster fingerprint.

        Completed receipts never authorize a replay. Owner/pre-image checks apply to release as to adopt.
        """
        if self.journal is None or not self.journal.is_file():
            return False
        if self.import_canary_check is not None and not self.import_canary_check(addr):
            return False
        from hue_bridge_ui.writer.journal import Journal, pending_plans
        journal = Journal(self.journal, lock=False)
        try:
            records = list(journal.records())
            verify_chain(records)
            pending = pending_plans(journal)
        finally:
            journal.close()
        imports: dict[str, dict[str, Any]] = {}
        held: dict[str, ReceiptOp] = {}
        seen_ops: set[tuple[str, int]] = set()  # (receipt_id, op): a re-journaled receipt projects nothing twice
        from hue_bridge_ui.writer.journal import receipt_from_json
        for record in records:
            payload = record.payload
            if record.kind.value == "import_record":
                iid = str(payload["import_id"])
                imports[iid] = {**imports.get(iid, {}), **dict(payload.get("record") or {}),
                                "state": payload["state"], "bridge_id": payload["bridge_id"]}
            elif record.kind.value == "write_log":
                receipt = receipt_from_json(payload["receipt"])
                if receipt.bridge_id != self.bridge_id:
                    continue
                for j, op in enumerate(receipt.ops):
                    key = canonical(op.addr)
                    if op.outcome is not OpOutcome.ok or (receipt.receipt_id, j) in seen_ops:
                        continue
                    seen_ops.add((receipt.receipt_id, j))
                    if op.kind is OpKind.adopt:
                        held[key] = op
                    elif op.kind is OpKind.release:
                        held.pop(key, None)
                    elif op.kind is OpKind.delete and not op.addr.subpath and key in held:
                        # a delete of the adopted original (its fingerprint) ends the binding,
                        # exactly as the store's projection does; a delete of a reused id does not
                        b = held[key]
                        if op.pre_image is not None and b.post_image is not None and \
                                adopt_fingerprint(Resource(op.addr.cls, op.addr.id, op.pre_image)) == \
                                adopt_fingerprint(Resource(op.addr.cls, op.addr.id, b.post_image)):
                            held.pop(key)
        for plan in pending.values():
            if plan["meta"].get("principal") != "ace":
                continue
            for n, intent in plan["intents"].items():
                if n in plan["outcomes"] or intent.get("path") != canonical(addr) or intent.get("body") != dict(body):
                    continue
                if intent.get("method") != "PUT" or body.get("status") not in ("enabled", "disabled"):
                    continue
                if plan["meta"].get("source_snapshot", {}).get("bridge_id", self.bridge_id) != self.bridge_id:
                    continue
                if intent.get("kind") == "modify":
                    # an ace status modify of an adopted original, bound by the WAL to a binding
                    # whose owner + pre-image legs still hold on the live resource
                    held_op = held.get(canonical(addr))
                    if held_op is not None and held_op.adopt is not None \
                            and not [x for x in adoption_legs(live, held_op) if x != "status"]:
                        return True
                    continue
                leg = intent.get("adopt") or {}
                if leg.get("written_status") != body["status"]:
                    continue
                iid = str(leg.get("import_id"))
                if intent.get("kind") == "adopt":
                    rec = imports.get(iid, {})
                    if rec.get("state") == "diffed" and rec.get("bridge_id") == self.bridge_id \
                            and (rec.get("fingerprints") or {}).get(canonical(addr)) == adopt_fingerprint(live):
                        return True
                elif intent.get("kind") == "release":
                    held_op = held.get(canonical(addr))
                    if held_op is not None and held_op.adopt is not None and held_op.adopt.import_id == iid \
                            and not [x for x in adoption_legs(live, held_op) if x != "status"]:
                        return True
        return False

    def _journaled_row(self, addr: Address, live: Resource) -> tuple[dict[str, str], dict[str, str]] | None:
        """The batch (canonical path -> dry-run fingerprint) of a CURRENT writer-journal intent for a foreign DELETE of
        exactly `addr`, or None. Current = no outcome record settles it yet, and its fingerprint is the live
        resource's: a finished intent (an outcome, or its receipt's terminal write_log), or one for a resource
        since edited or re-created under the same id,
        authorizes nothing. The batch rows ride in the receipt's plan (op 0's intent)."""
        if self.journal is None or not self.journal.exists():
            return None
        want, fp = canonical(addr), fingerprint(live)
        open_: dict[tuple[Any, Any], dict[str, Any]] = {}
        plans: dict[Any, dict[str, str]] = {}
        for line in self.journal.read_text(encoding="utf-8").splitlines():
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if not isinstance(rec, dict) or not isinstance(rec.get("payload"), dict):
                continue
            body, key = rec["payload"], (rec["payload"].get("receipt_id"), rec["payload"].get("op"))
            if rec.get("kind") == "write_log":
                # the receipt's terminal record (crash recovery closes intent-only ops this way, with no outcome):
                # it settles every intent of that receipt
                rid = (body.get("receipt") or {}).get("receipt_id") if isinstance(body.get("receipt"), dict) else None
                for k in [k for k in open_ if k[0] == rid]:
                    del open_[k]
                continue
            if rec.get("kind") == "intent" and isinstance(body.get("plan"), dict):
                rows = (body["plan"].get("source_snapshot") or {}).get("rows") or []
                plans[body.get("receipt_id")] = {f"/{r.get('cls')}/{r.get('id')}": str(r.get("fingerprint"))
                                                 for r in rows if isinstance(r, dict)}
            if rec.get("kind") == "intent" and isinstance(body.get("predicate"), str) and \
                    (body.get("method") == "CASCADE" or body.get("method") == "DELETE" and body.get("path") == want):
                open_[key] = body
            elif rec.get("kind") == "outcome":
                open_.pop(key, None)
        for (rid, op), b in open_.items():
            if b.get("method") == "DELETE" and b.get("path") == want and b.get("fingerprint") == fp:
                children = {str(c["path"]): str(c["fingerprint"]) for (crid, _), c in open_.items()
                            if crid == rid and c.get("method") == "CASCADE" and c.get("parent_op") == op
                            and c.get("cascade_of") == want and isinstance(c.get("pre_image"), dict)}
                return plans.get(rid, {want: fp}), children
        return None

    @staticmethod
    def _embedded(res: Resource, ctx: OwnershipContext, what: str) -> tuple[bool, str]:
        try:
            viol = check_targets(res, ctx)
        except RefsError as e:
            return False, f"{what}_refs_unparseable:{e.reason}"
        if viol:
            v = viol[0]
            return False, f"{what}_embedded_{v.ref.kind.value}_{v.code.lower()}"
        return True, f"{what}_ours"

    # ------------------------------------------------------------------ bookkeeping
    def _learn_create(self, cls: Class, body: Any, out: Any,
                      pre: Mapping[tuple[Class, str], Resource] | None = None) -> None:
        """The proxy's own receipt index, from a forwarded successful create (never the writer's store). `pre`: the
        bridge as the proxy read it BEFORE forwarding the create; a foreign rule there that already names the new id
        is recorded as poisoning it (the writer's ID_POISONED map, rebuilt independently)."""
        if isinstance(out, list) and out and isinstance(out[0], dict):
            new = (out[0].get("success") or {}).get("id")
            if new is not None:
                a = Address(cls, str(new))
                op = ReceiptOp(a, OpKind.create, None, dict(body or {}), OpOutcome.ok)
                k = (self.bridge_id, cls, str(new))
                self.index.by[k] = Receipt("proxy:" + str(new), self.bridge_id, "proxy", "", "proxy", (op,))
                if pre is not None:
                    ctx = self._ctx(pre)
                    named: dict[str, str] = {}
                    for key, x in pre.items():
                        if key == (cls, str(new)) or classify(x, ctx).ownership is Ownership.ours:
                            continue
                        try:
                            hits = reverse_refs(a, [x])
                        except RefsError:  # unparseable: never waived (bookkeeping must not fail a forwarded create)
                            continue
                        if hits:
                            named[canonical(x.address)] = referrer_identity(x)
                    if named:
                        self.index.poisoned[k] = named
                    else:  # a reused id never inherits the waiver of an earlier allocation
                        self.index.poisoned.pop(k, None)
                else:
                    self.index.poisoned.pop(k, None)

    def record(self, line: ProxyLine) -> int:
        with self._lock:
            self.lines.append(line)
            with self.log_path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(line.as_json(), sort_keys=True) + "\n")
                f.flush()
            return len(self.lines) - 1

    def settle(self, idx: int, status: int, outcome: str, reply: Any = None) -> None:
        with self._lock:
            ln = self.lines[idx]
            self.lines[idx] = ProxyLine(ln.ts, ln.method, ln.addr, ln.body_sha256, ln.source, ln.key, ln.permitted,
                                        ln.reason, status, outcome)
            rec: dict[str, Any] = {"outcome_of": ln.ts, "status": status, "outcome": outcome}
            if reply is not None:
                # the bridge's answer, kept even when validate_ack rejects it; tokenised like every read, since
                # an error can echo the request path with its key in it
                rec["reply"] = self.reader.tokenise(reply) if self.reader is not None \
                    else json.loads(KEY_SHAPE.sub("key:***", json.dumps(reply)))  # no reader: still no key
            with self.log_path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(rec, sort_keys=True, ensure_ascii=False) + "\n")

    def unexplained(self, *, allow: set[float] | None = None) -> list[ProxyLine]:
        return [ln for ln in self.lines if ln.source == "Hue Bridge UI" and not ln.permitted
                and ln.ts not in (allow or set())]

    # ------------------------------------------------------------------ forward
    def enter(self, method: str, gen: int | None = None) -> str | None:
        """Count a mutating request from the moment its handler starts serving, BEFORE it reads the body
       . `gen`: the listener generation the handler was served by; a listener from before
        the last reopen() is fenced, so an accepted-but-not-forwarded request never reaches the recovery
        transport. Returns the refusal reason, or None when counted (the caller must leave())."""
        with self._lock:
            if self._draining:
                why = "proxy_draining"
            elif gen is not None and gen != self._gen:
                why = "proxy_fenced"
            else:
                self._active += 1
                return None
        self.record(ProxyLine(time.time(), method, "?", "", "Hue Bridge UI", "key:?", False, why, 503, "refused"))
        return why

    def leave(self) -> None:
        with self._lock:
            self._active -= 1

    @staticmethod
    def refusal(why: str) -> tuple[int, bytes]:
        text = "proxy draining: transport reopening" if why == "proxy_draining" else \
            "proxy fenced: listener predates the recovery transport"
        return 503, json.dumps([{"error": {"type": 901, "address": "/", "description": text}}]).encode()

    def generation(self) -> int:
        with self._lock:
            return self._gen

    def forward(self, method: str, raw_path: str, raw_body: bytes, *, entered: bool = False,
                v2_key: str = "") -> tuple[int, bytes]:
        go = (lambda: self._forward_v2(method, raw_path, raw_body, v2_key)) if raw_path.startswith("/clip/v2/") \
            else (lambda: self._forward(method, raw_path, raw_body))
        if entered or method not in ("PUT", "POST", "DELETE"):
            return go()
        why = self.enter(method)
        if why is not None:  # refused before any read or permit; the line shows why
            return self.refusal(why)
        try:
            return go()
        finally:
            self.leave()

    def _forward(self, method: str, raw_path: str, raw_body: bytes) -> tuple[int, bytes]:
        parts = raw_path.split("/", 3)
        key = parts[2] if len(parts) > 2 and parts[1] == "api" else ""
        label = self.keys.get(key)
        if label is None:
            # terminal outcome: never forwarded, so never in flight
            line = ProxyLine(time.time(), method, "?", "", "Hue Bridge UI", "key:unknown", False, "unknown_key", 403,
                             "refused")
            self.record(line)
            return 403, b'[{"error":{"type":1,"address":"/","description":"unauthorized user"}}]'
        keyless = "/" + parts[3] if len(parts) > 3 else "/"
        body = json.loads(raw_body) if raw_body else None
        create_cls = next((c for c in Class if keyless.strip("/") == c.value), None) if method == "POST" else None
        addr: Address | None = None
        pre: dict[tuple[Class, str], Resource] | None = None
        if create_cls is not None:
            addr_s = "/" + create_cls.value
            pre = self._view() if label == "web" else None
            ok, why = self.permit_create(create_cls, body, label, pre)
        else:
            try:
                addr = parse(keyless)
                addr_s = canonical(addr)
            except AddressError:
                addr_s = "?"
            ok, why = (False, "unparseable_address") if addr is None else (
                (True, "read") if method == "GET" else self.permit(method, addr, body, label))
        url = f"{self._base}/api/{key}{keyless}"
        mutating = method in ("PUT", "POST", "DELETE")
        lost = self.fence() if mutating and self.fence is not None else None
        if lost is not None:  # refused before the bridge sees it; the line shows why
            self.record(ProxyLine(time.time(), method, addr_s, hashlib.sha256(raw_body).hexdigest(), "Hue Bridge UI",
                                  f"key:{label}", False, "lease_lost", 503, "refused"))
            return 503, json.dumps([{"error": {"type": 901, "address": addr_s,
                                               "description": f"rig lease lost: {lost}"}}]).encode()
        if method == "DELETE" and why == "foreign_delete_journaled_row" and self.drop_deletes_after is not None:
            with self._lock:
                self._fdeletes += 1
                drop = self._fdeletes > self.drop_deletes_after
            if drop:  # injected: never forwarded; the writer settles it by readback
                self.record(ProxyLine(time.time(), method, addr_s, "", "Hue Bridge UI", f"key:{label}", True,
                                      "fault_injected_drop", 0, "dropped"))
                raise TransportDropped(addr_s)
        idx = self.record(ProxyLine(time.time(), method, addr_s, hashlib.sha256(raw_body).hexdigest(), "Hue Bridge UI",
                                    f"key:{label}", ok, why)) if mutating else -1
        status = 0
        out: Any = None
        try:
            with admitted(self.upstream_host, self.bridge_id, request_identity("v1", method, keyless, body)) \
                    if mutating else nullcontext():
                resp = self._send(method, url, raw_body)
                status = resp.status_code
                out = resp.json() if resp.content else None
                if mutating:
                    try:
                        validate_ack(status, out, method, keyless, body)
                        outcome = "ok"
                    except RuntimeError:
                        # An unrecognised ack shape whose write the bridge provably applied settles by readback
                        # (after two live runs each retained a pending intent for an applied write).
                        # An inconclusive readback re-raises: the intent stays pending for the operator.
                        if not self._readback_confirms(method, status, out, addr, body):
                            raise
                        outcome = "ok:readback"
                    # Retain the intent if acknowledged-response bookkeeping fails.
                    self.settle(idx, status, outcome, out)
                    if create_cls is not None:
                        self._learn_create(create_cls, body, out, pre)
                    elif method == "DELETE" and addr is not None and isinstance(out, list) and out \
                            and all(isinstance(x, dict) and "success" in x for x in out):
                        # Only an accepted DELETE forgets the resource; rejected deletes stay tracked.
                        self.index.by.pop((self.bridge_id, addr.cls, addr.id), None)
                        self.index.poisoned.pop((self.bridge_id, addr.cls, addr.id), None)
        except Exception as e:
            if mutating:
                self.settle(idx, status, f"unknown:{type(e).__name__}", out)
            raise
        return resp.status_code, resp.content

    def _readback_confirms(self, method: str, status: int, out: Any, addr: Address | None, body: Any) -> bool:
        """A PUT answered 200 with success entries only, whose every written field now reads back exactly as
        written (the proxy's own GET of the resource). Anything else is inconclusive: an error entry, a
        non-PUT, a failed read, a missing or different value."""
        if not (method == "PUT" and status == 200 and addr is not None and isinstance(body, dict) and body
                and isinstance(out, list) and out
                and all(isinstance(e, dict) and set(e) == {"success"} for e in out)):
            return False
        try:
            node: Any = bridge_read(lambda: self.reader.get_class(f"{addr.cls.value}/{addr.id}"))
        except Exception:
            return False
        for seg in addr.subpath:
            node = node.get(seg) if isinstance(node, dict) else None
        return _written_reads_back(node, body)

    def _send(self, method: str, url: str, raw_body: bytes) -> httpx.Response:
        if method == "PUT":
            return self._up.put(url, content=raw_body, extensions=self._sni)
        if method == "POST":
            return self._up.post(url, content=raw_body, extensions=self._sni)
        if method == "DELETE":
            return self._up.delete(url, extensions=self._sni)
        return self._up.get(url, extensions=self._sni)

    def in_flight(self) -> int:
        """Mutating requests from forward() entry until their answer is recorded."""
        with self._lock:
            return max(self._active, sum(1 for ln in self.lines if ln.outcome == "pending"))

    def close(self) -> None:
        if self.in_flight():
            raise RuntimeError("proxy still draining admitted mutations; transport kept open")
        self._up.close()

    def reopen(self, drain_s: float = 3 * 15.0) -> None:
        """A FRESH upstream transport: a recovery retry after `serve_proxy` stopped
        must not reuse the closed client. The receipt index and the lines are kept. A forward still
        in flight finishes on the OLD transport first (up to `drain_s`, the per-phase 15 s timeout x3):
        closing it under that handler turned an answered POST into `unknown` and dropped the create
        from the proxy's index. No new mutating forward is admitted
        while it drains: one would otherwise start on the transport being closed."""
        with self._lock:
            if self._draining:
                raise RuntimeError("proxy already draining for another reopen")
            self._draining = True
        try:
            end = time.monotonic() + drain_s
            while self.in_flight() and time.monotonic() < end:
                time.sleep(0.05)
            if self.in_flight():
                raise RuntimeError("proxy still draining admitted mutations; transport kept open")
            with self._lock:  # fence the old listener BEFORE the recovery transport exists
                self._gen += 1
            self._up.close()
            self._up = httpx.Client(verify=bridge_ssl_context(self.upstream_ca), timeout=15)
        finally:
            with self._lock:
                self._draining = False


def _written_reads_back(node: Any, body: Any) -> bool:
    """Every key of `body` is present in `node` with an equal value; object values compare per sub-key, so a
    sibling the bridge manages (`startup.configured`) is not part of the comparison. A scene's `lightstates`
    entry is REPLACED by a PUT (`written_mask`), so each written entry must read back exactly."""
    if not isinstance(node, dict) or not isinstance(body, dict):
        return False
    for k, v in body.items():
        if k == "transitiontime":
            continue
        if k not in node:
            return False
        if k == "lightstates" and isinstance(v, dict):
            have = node[k] if isinstance(node[k], dict) else {}
            if any(not isinstance(st, dict) or have.get(lid) != {a: x for a, x in st.items() if a != "transitiontime"}
                   for lid, st in v.items()):
                return False
        elif isinstance(v, dict):
            if not _written_reads_back(node[k], v):
                return False
        elif node[k] != v:
            return False
    return True


def _handler(px: RecordingProxy) -> type[BaseHTTPRequestHandler]:
    gen = px.generation()  # this listener's generation; fenced once reopen() moves past it

    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *a: object) -> None:  # noqa: A002
            return None

        def _go(self) -> None:
            mutating = self.command in ("PUT", "POST", "DELETE")
            # counted before the body is read: the drain sees every accepted mutation
            why = px.enter(self.command, gen) if mutating else None
            try:
                n = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(n) if n else b""
                if why is not None:
                    code, data = px.refusal(why)
                else:
                    try:
                        code, data = px.forward(self.command, self.path, raw, entered=True,
                                                v2_key=self.headers.get("hue-application-key") or "")
                    except TransportDropped:
                        self.close_connection = True
                        return  # no status line: the client sees the connection drop
                    except Exception as e:  # never hang the writer: answer with a bridge-shaped error
                        code, data = 502, json.dumps([{"error": {"type": 901, "address": "/",
                                                                  "description": f"proxy: {type(e).__name__}"}}]).encode()
            finally:
                if mutating and why is None:
                    px.leave()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_GET = do_PUT = do_POST = do_DELETE = _go

    return H


@contextmanager
def serve_proxy(px: RecordingProxy, cert: Path, key: Path) -> Iterator[int]:
    srv = TLSServer(_handler(px), cert, key)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        yield int(srv.server_address[1])
    finally:
        srv.shutdown()
        srv.server_close()
        px.close()


def make_reader(ip: str, bridge_id: str, key_path: Path, *, ca: Path = DEFAULT_CA, port: int = 443,
                salt: bytes = b"", labels: Mapping[str, str] | None = None) -> ReadOnlyBridgeClient:
    """`labels`: hmac8 -> label (the `sched` generations, so a schedule's key leg reads `sched`)."""
    return ReadOnlyBridgeClient(ip, bridge_id, key_path, ca_path=ca, port=port, salt=salt, labels=labels)
