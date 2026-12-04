"""The v2 write path: entertainment configurations only.

`V2Writer` is the ONE place a CLIP v2 mutation is sent, through the writer package's
`MutatingSession.send_v2` (the same chokepoint). It accepts exactly the four v2 writes
(`hue_bridge_ui.core.refs.V2_WRITES` / `check_v2_write`):

    create  POST   /clip/v2/resource/entertainment_configuration            structural (ours_pending)
    action  PUT    /clip/v2/resource/entertainment_configuration/<ours>     {action: start|stop}  state
    edit    PUT    /clip/v2/resource/entertainment_configuration/<ours>     {metadata, light_services, locations}
    delete  DELETE /clip/v2/resource/entertainment_configuration/<ours>     delete

Every op: `allowlist.check_effects` (writable_bridges AND effects_bridges, fail closed), ownership x
WriteKind from `hue_bridge_ui.core` (receipt index = the host-ops store; tag = suffix of `metadata.name`),
the target rule over the configuration's member lights (each `shared_unowned`, stream-capable),
`config_intent` journaled BEFORE the request, readback after, `config_receipt` at the end. All of it
goes to `journal/host_ops.jsonl`: nothing v2 ever enters the v0.1 journal.

A plan's `$ref` create can be addressed by later ops of the same plan (`$ref:<sym>`), as in v1.
Settlement (`_settle`), never by re-sending, with ONE rule for a create (`_claim_create`, also `resolve_unknown`):
an acknowledged id is journaled before any readback and is the only place that create can be; a lost answer is
found by its tag, exactly one hit; else `unknown` with its tag. Delete absent = `ok`; an action/edit = `unknown`
(revert never runs a v2 receipt; the effect engine's stop is the inverse). It runs on open for a plan with intents
and no receipt (this bridge's plans only), and in-line when a request or its readback fails ambiguously after the
intent is journaled; if the bridge cannot be read then, the plan stays open (no receipt) for the next open. A delete
refuses while a v1 resource names the configuration's mirror group (the v1 writer's reverse-reference check, at
validation and again before the DELETE).
"""

from __future__ import annotations

import secrets
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from hue_bridge_ui.bridge.client import BridgeError
from hue_bridge_ui.core.address import REF_PREFIX, Address, Class, Resource, canonical, parse
from hue_bridge_ui.core.ownership import MappingView, Ownership, OwnershipContext, classify, permitted, write_kind
from hue_bridge_ui.core.receipts import OpKind, OpOutcome, Receipt, ReceiptOp
from hue_bridge_ui.core.refs import RefsError, check_targets, check_v2_write
from hue_bridge_ui.core.tag import place_tag, tag_for, tag_of
from hue_bridge_ui.stream.journal import HOST_OPS_FILE, HostJournal, HostKind, HostOpsStore, pending_config_plans
from hue_bridge_ui.writer.errors import Code, WriteFailed, WriteRefused, WriteUnverified
from hue_bridge_ui.writer.journal import receipt_to_json
from hue_bridge_ui.writer.session import BridgeRejected
from hue_bridge_ui.writer.writer import BridgeWriter, Op, Plan, _now, bridge_read
from hue_bridge_ui.config import principals

__all__ = ["CFG", "SYSTEM_PRINCIPALS", "V2Writer", "v2_path"]

CFG = Class.entertainment_configuration
COLLECTION = "/clip/v2/resource/entertainment_configuration"
# system-initiated effect writes record `system:<reason>`
SYSTEM_PRINCIPALS = frozenset({"system:supervisor", "system:reconciler", "system:sigterm", "system:stop-all",
                               "system:probe", "system:rig-recovery"})


def locations_match(want: Mapping[str, Any], got: Mapping[str, Any] | None) -> bool:
    """The requested `service_locations` (service rid -> positions) are what the bridge holds; extra bridge fields
    (`position`, `equalization_factor`) are ignored, each coordinate within an absolute 1e-3."""
    def norm(loc: Mapping[str, Any] | None) -> dict[str, list[tuple[float, ...]]]:
        out: dict[str, list[tuple[float, ...]]] = {}
        for sl in ((loc or {}).get("service_locations") or []):
            if not isinstance(sl, Mapping):
                continue
            rid = str((sl.get("service") or {}).get("rid"))
            out[rid] = [tuple(float(p.get(a, 0.0)) for a in ("x", "y", "z"))
                        for p in sl.get("positions") or [] if isinstance(p, Mapping)]
        return out
    a, b = norm(want), norm(got)
    return a.keys() == b.keys() and all(
        len(a[k]) == len(b[k]) and all(abs(x - y) <= 1e-3 for pa, pb in zip(a[k], b[k], strict=True)
                                       for x, y in zip(pa, pb, strict=True)) for k in a)


class _Ambiguous(Exception):
    """A v2 request was sent after its intent was journaled and its outcome is unknown (transport error, or the
    readback failed): settle it from the live bridge, never treat it as a definite refusal."""

    def __init__(self, intent: Mapping[str, Any], cause: BaseException) -> None:
        super().__init__(str(cause))
        self.intent, self.cause = intent, cause


def v2_path(addr: Address) -> str:
    return canonical(addr)


class V2Writer:
    """v2 writes for ONE bridge, through `writer`'s mutating session, journaled in `host_ops.jsonl`."""

    def __init__(self, writer: BridgeWriter, journal: HostJournal, store: HostOpsStore) -> None:
        self.w = writer
        self.bridge_id = writer.bridge_id
        self.journal = journal
        self.store = store
        store.roll_forward(journal)
        self.recovered = self._reconcile()

    @classmethod
    def open(cls, writer: BridgeWriter, journal_dir: Path | str, db: Path | str) -> V2Writer:
        forbid = writer.journal._forbid  # the writer's key is refused here too, byte for byte
        j = HostJournal(Path(journal_dir) / HOST_OPS_FILE, forbid=forbid)
        try:
            return cls(writer, j, HostOpsStore(db))
        except BaseException:
            j.close()
            raise

    def close(self) -> None:
        self.store.close()
        self.journal.close()

    # ------------------------------------------------------------------ reads
    def configs(self) -> dict[str, Resource]:
        """Every entertainment configuration, members resolved to their v1 light ids (`light_services[].id_v1`)."""
        rid_to_v1 = {str(x.get("id")): str(x.get("id_v1")) for x in bridge_read(lambda: self.w.reader.get_v2("light"))}
        out: dict[str, Resource] = {}
        for c in bridge_read(lambda: self.w.reader.get_v2("entertainment_configuration")):
            body = dict(c)
            body["light_services"] = [{**ls, "id_v1": rid_to_v1.get(str(ls.get("rid")))} for ls in
                                      (c.get("light_services") or []) if isinstance(ls, Mapping)]
            out[str(c["id"])] = Resource(CFG, str(c["id"]), body)
        return out

    def member_rids(self, body: Mapping[str, Any]) -> list[str]:
        """The light rids a configuration body addresses: `light_services[].rid` plus every
        `locations.service_locations[].service` (an entertainment service) mapped to its light."""
        ent = {str(e.get("id")): str((e.get("renderer_reference") or {}).get("rid"))
               for e in bridge_read(lambda: self.w.reader.get_v2("entertainment"))}
        out: list[str] = [str(ls.get("rid")) for ls in body.get("light_services") or [] if isinstance(ls, Mapping)]
        for sl in ((body.get("locations") or {}).get("service_locations") or []):
            svc = sl.get("service") if isinstance(sl, Mapping) else None
            rid = str(svc.get("rid")) if isinstance(svc, Mapping) and svc.get("rtype") == "entertainment" else None
            if rid is None or rid not in ent:
                raise WriteRefused(Code.MISSING, "entertainment_service_missing", str(rid))
            out.append(ent[rid])
        return sorted(set(out))

    def _ctx(self, view: Mapping[tuple[Class, str], Resource], configs: Mapping[str, Resource]) -> OwnershipContext:
        mirrors = {str(r.body["id_v1"]).rsplit("/", 1)[1]: r for r in configs.values()
                   if str(r.body.get("id_v1", "")).startswith("/groups/")}
        full = dict(view)
        full.update({(CFG, k): r for k, r in configs.items()})
        return OwnershipContext(frozenset({self.w.reader.our_token}), self.store, self.bridge_id, MappingView(full),
                                mirrors)

    def _judge(self, res: Resource, view: Mapping[tuple[Class, str], Resource], ctx: OwnershipContext) -> None:
        """The member rule: every light `shared_unowned` (`check_targets`) and stream-capable."""
        self._targets(res, ctx)
        for ls in res.body.get("light_services") or []:
            v1 = ls.get("id_v1") if isinstance(ls, Mapping) else None
            light = view.get((Class.lights, parse(v1).id)) if isinstance(v1, str) else None
            caps = (light.body.get("capabilities") or {}) if light is not None else {}
            if not (caps.get("streaming") or {}).get("renderer"):
                raise WriteRefused(Code.SHAPE, "light_not_streamable", str(v1))

    def _view(self, plan_or_full: Plan | bool) -> dict[tuple[Class, str], Resource]:
        """What a v2 op is judged against. A configuration's members are lights and its ownership is receipt + tag,
        so the lights are the whole view, except for a delete: the configuration's v1 mirror group goes with it and
        any v1 class may name that group (`_refuse_mirror_referrers`), so a delete reads the full bridge."""
        full = plan_or_full if isinstance(plan_or_full, bool) else \
            any(op.kind is OpKind.delete for op in plan_or_full.ops)
        if full:
            return self.w._snapshot()
        lights = bridge_read(lambda: self.w.reader.get_class("lights"))
        return {(Class.lights, str(k)): Resource(Class.lights, str(k), v) for k, v in (lights or {}).items()}

    # ------------------------------------------------------------------ execute
    def execute(self, plan: Plan, *, principal: str, confirm: str | None = None) -> Receipt:
        with self.w.lock:
            return self._execute(plan, principal=principal, confirm=confirm)

    def _execute(self, plan: Plan, *, principal: str, confirm: str | None) -> Receipt:
        if plan.bridge_id.upper() != self.bridge_id:
            raise WriteRefused(Code.OWNERSHIP, "plan_for_other_bridge", plan.bridge_id)
        self.w.allowlist.check_effects(self.bridge_id)
        if principal not in principals() | SYSTEM_PRINCIPALS:
            raise WriteRefused(Code.OWNERSHIP, "unknown_principal", principal)
        if not plan.ops:
            raise WriteRefused(Code.SHAPE, "empty_plan")
        view = self._view(plan)
        configs = self.configs()
        self._validate(plan, view, configs, confirm=confirm)
        rid = "rc_" + secrets.token_hex(8)
        created: dict[str, str] = {}  # $ref symbol -> uuid
        tags: dict[str, str] = {}
        done: list[ReceiptOp] = []
        meta = {"automation_id": plan.automation_id, "principal": principal, "source_snapshot": dict(plan.source_snapshot)}
        try:
            for i, op in enumerate(plan.ops):
                r = self._one(rid, i, op, created, tags, meta, plan)
                done.append(r)
                if r.outcome is not OpOutcome.ok:
                    rec = self._finish(rid, plan, principal, done)
                    raise WriteUnverified(f"unverified: op {i} {canonical(r.addr)}: {r.outcome.value}", rid, rec)
        except _Ambiguous as e:
            try:
                live = {c.id: c for c in self.configs().values()}
            except BridgeError:  # cannot settle now: no receipt, the plan stays pending for the next open
                raise WriteFailed(f"{e.cause}; plan {rid} left open for settlement", rid) from None
            settled = self._settle(e.intent, live)
            if settled is not None:
                done.append(settled)
            self._finish(rid, plan, principal, done)
            raise WriteFailed(str(e.cause), rid) from None
        except (BridgeError, WriteRefused) as e:
            self._finish(rid, plan, principal, done)
            raise WriteFailed(str(e), rid) from None
        return self._finish(rid, plan, principal, done)

    def _validate(self, plan: Plan, view: Mapping[tuple[Class, str], Resource], configs: Mapping[str, Resource], *,
                  confirm: str | None) -> None:
        ctx = self._ctx(view, configs)
        light_rids = {str(x.get("id")): str(x.get("id_v1")) for x in bridge_read(lambda: self.w.reader.get_v2("light"))}
        pending: set[str] = set()
        for i, op in enumerate(plan.ops):
            if op.addr.cls is not CFG:
                raise WriteRefused(Code.SHAPE, "not_a_v2_class", canonical(op.addr))
            body = None if op.body is None else dict(op.body)
            if op.kind is OpKind.create:
                if not op.addr.is_ref:
                    raise WriteRefused(Code.SHAPE, "create_needs_ref", canonical(op.addr))
                why = check_v2_write("POST", True, body)
                if why is not None or (body or {}).get("type") != "entertainment_configuration":
                    raise WriteRefused(Code.SHAPE, "v2_body", f"op {i}: {why or 'type'}")
                self._judge(self._resolved(op.addr.id, body or {}, light_rids, self.member_rids(body or {})), view, ctx)
                pending.add(op.addr.id)
                continue
            if op.addr.is_ref:
                if op.addr.id not in pending:
                    raise WriteRefused(Code.OWNERSHIP, "ref_undefined", canonical(op.addr))
                own = Ownership.ours_pending
            else:
                live = configs.get(op.addr.id)
                if live is None:
                    raise WriteRefused(Code.MISSING, "target_missing", canonical(op.addr))
                if tag_of(live) != op.expect_tag:
                    raise WriteRefused(Code.OWNERSHIP, "identity_mismatch",
                                       f"{canonical(op.addr)}: live tag {tag_of(live)} != {op.expect_tag}")
                own = classify(live, ctx).ownership
            method = "DELETE" if op.kind is OpKind.delete else "PUT"
            why = check_v2_write(method, False, body)
            if why is not None:
                raise WriteRefused(Code.SHAPE, "v2_body", f"op {i}: {why}")
            kind = write_kind(method, op.addr, body)
            if not permitted(own, kind, (), cls=CFG):
                raise WriteRefused(Code.OWNERSHIP, f"{own.value}_{kind.value}", canonical(op.addr))
            if op.kind is OpKind.delete and confirm != f"delete {canonical(op.addr)}" and \
                    plan.source_snapshot.get("internal_delete") is not True:
                raise WriteRefused(Code.CONFIRM, "delete_needs_typed_confirmation", f"delete {canonical(op.addr)}")
            if op.kind is OpKind.delete:
                self._refuse_mirror_referrers(plan, op, configs[op.addr.id].body, view, ctx)
            if body and ("light_services" in body or "locations" in body):
                self._judge(self._resolved(op.addr.id, body, light_rids, self.member_rids(body)), view, ctx)
            elif body and body.get("action") == "start" and not op.addr.is_ref:
                self._judge(configs[op.addr.id], view, ctx)  # streaming goes to the LIVE members, not the create's

    @staticmethod
    def _resolved(cid: str, body: Mapping[str, Any], light_rids: Mapping[str, str], rids: Sequence[str]) -> Resource:
        members = [{"rid": r, "rtype": "light", "id_v1": light_rids.get(r)} for r in rids]
        if not members:
            raise WriteRefused(Code.SHAPE, "no_members", cid)
        return Resource(CFG, cid, {**body, "light_services": members})

    @staticmethod
    def _targets(res: Resource, ctx: OwnershipContext) -> None:
        try:
            viol = check_targets(res, ctx)
        except RefsError as e:
            raise WriteRefused(Code.REFS, "refs_unparseable", str(e)) from None
        for v in viol:
            raise WriteRefused(Code.OWNERSHIP if v.code == "OWNERSHIP" else Code.MISSING,
                               f"{v.ref.kind}_{v.code.lower()}", f"{v.ref.where} -> {canonical(v.ref.addr)}")

    def _refuse_mirror_referrers(self, plan: Plan, op: Op, cfg: Mapping[str, Any],
                                 view: Mapping[tuple[Class, str], Resource], ctx: OwnershipContext, when: str = "") -> None:
        """Deleting a configuration deletes its v1 Entertainment group: whatever names that group refuses the delete."""
        v1 = cfg.get("id_v1")
        if isinstance(v1, str) and v1.startswith("/groups/"):
            self.w._refuse_referrers(plan, op, parse(v1), view, ctx, when)

    def _read(self, cid: str) -> dict[str, Any] | None:
        return next((dict(c) for c in bridge_read(lambda: self.w.reader.get_v2("entertainment_configuration"))
                     if c.get("id") == cid), None)

    def _log(self, kind: HostKind, payload: Mapping[str, Any]) -> None:
        rec = self.journal.append(kind, payload)
        if self.store.head[0] != rec.seq - 1:
            self.store.roll_forward(self.journal)
            return
        self.store.apply(rec)

    def _one(self, rid: str, i: int, op: Op, created: dict[str, str], tags: dict[str, str],
             meta: Mapping[str, Any], plan: Plan) -> ReceiptOp:
        body = None if op.body is None else dict(op.body)
        tag: str | None = None
        want_rids: list[str] = []
        if body is not None and ("light_services" in body or "locations" in body):
            want_rids = self.member_rids(body)
        if op.kind is OpKind.create:
            assert body is not None  # validated: a create body carries its members, so `want_rids` is set above
            tag = tag_for(rid, i)
            md = dict(body.get("metadata") or {})
            body["metadata"] = {**md, "name": place_tag(CFG, str(md.get("name", "")), tag)}
            method, path, pre, addr = "POST", COLLECTION, None, op.addr
        else:
            cid = created[op.addr.id] if op.addr.is_ref else op.addr.id
            addr = Address(CFG, cid)
            method, path, pre = "DELETE" if op.kind is OpKind.delete else "PUT", v2_path(addr), self._read(cid)
            want = tags.get(op.addr.id) if op.addr.is_ref else op.expect_tag
            if tag_of(Resource(CFG, cid, pre or {})) != want:
                raise WriteRefused(Code.OWNERSHIP, "identity_mismatch", f"{path}: live tag != {want} at write time")
            if (body or {}).get("action") == "stop" and (pre or {}).get("status") == "active" and \
                    ((pre or {}).get("active_streamer") or {}).get("rid") != self.w.reader.application_id():
                # never stop another app's stream, judged on the read right before the PUT
                raise WriteRefused(Code.SLOT_BUSY, "slot_held_by_another_app", cid)
            if (body or {}).get("action") == "start" or op.kind is OpKind.delete:  # judged on the bridge as it is NOW
                view, configs = self._view(op.kind is OpKind.delete), self.configs()
                live_cfg = configs.get(cid)
                if live_cfg is None or tag_of(live_cfg) != want:
                    raise WriteRefused(Code.OWNERSHIP, "identity_mismatch", f"{path}: changed at write time")
                if op.kind is not OpKind.delete:  # never start over another app's stream
                    active = [c for c in configs.values() if c.body.get("status") == "active"]
                    me = self.w.reader.application_id() if active else None  # read only when it can matter
                    held = [c for c in active if (c.body.get("active_streamer") or {}).get("rid") != me]
                    if held:
                        raise WriteRefused(Code.SLOT_BUSY, "slot_held_by_another_app", held[0].id)
                if op.kind is OpKind.delete:  # a referrer may have appeared since `_validate`
                    self._refuse_mirror_referrers(plan, op, live_cfg.body, view, self._ctx(view, configs), " at write time")
                else:  # the members streamed to are the ones live now
                    self._judge(live_cfg, view, self._ctx(view, configs))
            if body is not None and isinstance(body.get("metadata"), Mapping) and "name" in body["metadata"]:
                assert want is not None  # a rename keeps the ownership tag (classify reads the name suffix)
                body["metadata"] = {**body["metadata"], "name": place_tag(CFG, str(body["metadata"]["name"]), want)}
        intent: dict[str, Any] = {"receipt_id": rid, "op": i, "kind": op.kind.value, "method": method, "path": path,
                                  "body": body, "pre_image": pre, "tag": tag, "bridge": self.bridge_id}
        intent.update({**({"plan": dict(meta)} if i == 0 else {}), **({"ref": op.addr.id} if tag else {})})
        self._log(HostKind.config_intent, intent)
        if op.kind is not OpKind.create:
            self._recheck_at_send(op, body, addr.id, path, tags.get(op.addr.id) if op.addr.is_ref else op.expect_tag)
        try:
            out = self.w._session.send_v2(method, path, body)
        except BridgeRejected:
            raise  # a definite refusal: nothing of a v2 write lands on an `errors` answer
        except BridgeError as e:
            raise _Ambiguous(intent, e) from None  # sent, answer lost: it may have landed
        if op.kind is OpKind.create:
            new = next((d.get("rid") for d in out.get("data") or [] if isinstance(d, Mapping)), None)
            if not isinstance(new, str):  # accepted without a resource id: it may exist
                raise _Ambiguous(intent, BridgeError(f"{method} {path}: 2xx without a resource id"))
            created[op.addr.id] = new
            assert tag is not None
            tags[op.addr.id] = tag
            addr = Address(CFG, new)
            intent = {**intent, "created_id": new}  # acknowledged: journaled BEFORE the readback, so any later
            self._log(HostKind.config_intent, intent)  # settlement (in-line or after a crash) looks only here
        try:
            post = self._read(addr.id)
            app = self.w.reader.application_id() if (body or {}).get("action") == "start" else None
        except BridgeError as e:
            raise _Ambiguous(intent, e) from None  # it landed; only the readback is missing
        ok = self._verify(op, body, post, tag, want_rids, app)
        return ReceiptOp(addr, op.kind, pre, post, OpOutcome.ok if ok else OpOutcome.lost_race, None, tag)

    def _recheck_at_send(self, op: Op, body: Mapping[str, Any] | None, cid: str, path: str,
                         want_tag: str | None) -> None:
        """the journal append above can outlast another
        app taking the configuration. ONE fresh read, AFTER the intent is durable and immediately before the send,
        judged by `slot.act_refusal`; a refusal sends nothing (the intent settles as not landed)."""
        from hue_bridge_ui.stream.slot import act_refusal
        action = (body or {}).get("action")
        act = "gc_delete" if op.kind is OpKind.delete else f"{action}_put" if action in ("start", "stop") else None
        if act is None:
            return
        cfgs = [dict(c) for c in bridge_read(lambda: self.w.reader.get_v2("entertainment_configuration"))]
        me = self.w.reader.application_id() if any(c.get("status") == "active" for c in cfgs) else None
        live = next((c for c in cfgs if c.get("id") == cid), None)
        if live is None:
            raise WriteRefused(Code.MISSING, "target_missing", path)
        if tag_of(Resource(CFG, cid, live)) != want_tag:
            raise WriteRefused(Code.OWNERSHIP, "identity_mismatch", f"{path}: changed after intent")
        targets = [c for c in cfgs if c.get("status") == "active"] if act == "start_put" else [live]
        for c in targets:  # a start also never goes over another app's stream elsewhere
            why = act_refusal(act, app_id=me, cfg=c)
            if why is not None:
                raise WriteRefused(Code.SLOT_BUSY, why, f"{cid} at send time")

    @staticmethod
    def _verify(op: Op, body: Mapping[str, Any] | None, post: Mapping[str, Any] | None, tag: str | None,
                want_rids: Sequence[str] = (), app: str | None = None) -> bool:
        if op.kind is OpKind.delete:
            return post is None
        if post is None:
            return False
        b = body or {}
        if op.kind is OpKind.create:
            got = sorted({str(x.get("rid")) for x in post.get("light_services") or []})
            return tag_of(Resource(CFG, str(post.get("id")), post)) == tag and got == sorted(want_rids) and \
                (post.get("metadata") or {}).get("name") == (b.get("metadata") or {}).get("name") and \
                ("configuration_type" not in b or post.get("configuration_type") == b["configuration_type"]) and \
                ("locations" not in b or locations_match(b["locations"], post.get("locations")))
        if "action" in b and post.get("status") != ("active" if b["action"] == "start" else "inactive"):
            return False
        if b.get("action") == "start" and (post.get("active_streamer") or {}).get("rid") != app:
            return False  # active, but another application holds the stream
        if "metadata" in b and (post.get("metadata") or {}).get("name") != b["metadata"].get("name"):
            return False
        if "light_services" in b or "locations" in b:
            got = sorted({str(x.get("rid")) for x in post.get("light_services") or [] if isinstance(x, Mapping)})
            if got != sorted(want_rids):
                return False
        if "locations" in b and not locations_match(b["locations"], post.get("locations")):
            return False
        return True

    def _finish(self, rid: str, plan: Plan, principal: str, ops: Sequence[ReceiptOp], **extra: Any) -> Receipt:
        r = Receipt(rid, self.bridge_id, plan.automation_id, _now(), principal, tuple(ops),
                    {**dict(plan.source_snapshot), **extra})
        self._log(HostKind.config_receipt, {"receipt": receipt_to_json(r)})
        return r

    # ------------------------------------------------------------------ settlement + crash recovery
    @staticmethod
    def _claim_create(live: Mapping[str, Resource], tag: str, at: Address) -> ReceiptOp:
        """The one rule for finding a create. `at` concrete (acknowledged id): only that id, carrying the tag, is it
        (a copy of the tag elsewhere is someone else's). `at` a `$ref` (answer lost): the tag, exactly one hit."""
        pool = list(live.values()) if at.is_ref else [live[at.id]] if at.id in live else []
        hits = [c for c in pool if tag_of(c) == tag]
        if len(hits) == 1:
            return ReceiptOp(hits[0].address, OpKind.create, None, dict(hits[0].body), OpOutcome.ok, None, tag)
        return ReceiptOp(at, OpKind.create, None, None, OpOutcome.unknown, None, tag)

    @classmethod
    def _settle(cls, it: Mapping[str, Any], live: Mapping[str, Resource]) -> ReceiptOp | None:
        """What one journaled intent did, read from the live bridge (never re-sent)."""
        kind = OpKind(it["kind"])
        if kind is OpKind.create:
            acked = it.get("created_id")
            return cls._claim_create(live, it["tag"], Address(CFG, str(acked if isinstance(acked, str) else
                                                                      it.get("ref") or REF_PREFIX + "recovered")))
        addr = parse(it["path"])
        if kind is OpKind.delete:
            return ReceiptOp(addr, kind, it["pre_image"], None, OpOutcome.ok) if addr.id not in live else None
        post = live.get(addr.id)
        return ReceiptOp(addr, kind, it["pre_image"], None if post is None else dict(post.body), OpOutcome.unknown)

    def _reconcile(self) -> list[Receipt]:
        return self._settle_open_plans() + self.resolve_unknown()

    def resolve_unknown(self) -> list[Receipt]:
        """Claim an `unknown` create of a CLOSED receipt that the bridge now shows (its POST finished after the
        settlement read): `_claim_create` -> `ok` with its post-image, re-journaled under the same receipt id (the
        projection records only what newly landed). Not found -> it stays `unknown`. The v1 writer's `resolve_unknown`."""
        out: list[Receipt] = []
        todo = [r for r in self.store.receipts(self.bridge_id)
                if any(o.kind is OpKind.create and o.outcome is OpOutcome.unknown and o.tag for o in r.ops)]
        if not todo:
            return out
        live = {c.id: c for c in self.configs().values()}
        for r in todo:
            ops, resolved = list(r.ops), []
            for j, o in enumerate(ops):
                if not (o.kind is OpKind.create and o.outcome is OpOutcome.unknown and o.tag):
                    continue
                got = self._claim_create(live, o.tag, o.addr)
                if got.outcome is OpOutcome.ok:
                    ops[j] = got
                    resolved.append(j)
            if not resolved:
                continue
            new = Receipt(r.receipt_id, r.bridge_id, r.automation_id, r.created_at, r.principal, tuple(ops),
                          {**r.source_snapshot,
                           "resolved": sorted({*r.source_snapshot.get("resolved", []), *resolved})})
            self._log(HostKind.config_receipt, {"receipt": receipt_to_json(new)})
            out.append(new)
        return out

    def _settle_open_plans(self) -> list[Receipt]:
        out: list[Receipt] = []
        # a plan is settled only against the bridge it was written to (intents before `bridge` was recorded
        # predate multi-bridge journals and belong to the bridge that opened them)
        plans = {k: v for k, v in pending_config_plans(self.journal).items()
                 if all(str(it.get("bridge", self.bridge_id)).upper() == self.bridge_id for it in v.values())}
        if not plans:
            return out
        live = {c.id: c for c in self.configs().values()}
        for rid, intents in sorted(plans.items()):
            meta = intents.get(0, {}).get("plan") or {}
            ops = [op for op in (self._settle(intents[i], live) for i in sorted(intents)) if op is not None]
            r = Receipt(rid, self.bridge_id, str(meta.get("automation_id", "recovered")), _now(),
                        str(meta.get("principal", "system:reconciler")), tuple(ops),
                        {**(meta.get("source_snapshot") or {}), "recovered": True})
            self._log(HostKind.config_receipt, {"receipt": receipt_to_json(r)})
            out.append(r)
        return out
