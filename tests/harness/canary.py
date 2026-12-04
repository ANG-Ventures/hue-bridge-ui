#!/usr/bin/env python3
"""Fenced canaries. EXEMPT MUTATOR: mutates ONLY resources it
created itself, with the test-only `hue_bridge_ui#canary` key, and deletes them in `finally`.

    planter = CanaryPlanter(ip, bridge_id, canary_key_path)
    with planter:                       # deletes everything it created on exit, success or not
        s = planter.create("sensors", {...})
        planter.mutate("name", s, {"name": "..."})

Every resource the planter creates has `owner` = the canary key (rules/scenes) or no
receipt in Hue Bridge UI (sensors/schedules), so `ownership()` classes it `foreign`, and a group it
creates is `shared_unowned`. `mutate`/`delete` refuse any id the planter did not create:
**nothing foreign or shared that already existed is ever touched by the planter.**

`inject_via_proxy` is the harness-injected positive control: one raw request through the
recording proxy with Hue Bridge UI's web key, at a canary-created (therefore foreign) resource.

Families (core / ): name, rule actions, schedule status, sensor config, group
membership. The sixth, a `recycle` flip, cannot be planted: bridge API 1.78 answers error 8
"parameter, recycle, is not modifiable" on sensors, rules, groups and scenes (measured on
the dev bridge 2026-10-26), so no client can produce that change at all.
"""

from __future__ import annotations

import fcntl
import json
import math
import os
import re
import secrets
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import httpx

from hue_bridge_ui.bridge.client import DEFAULT_CA, KEY_SHAPE, bridge_ssl_context
from tests.harness.coordinator import BRIDGE, validate_ack, CoordinatorRefused, admitted, loopback, require_owner

__all__ = ["CanaryError", "CanaryRefused", "CanaryPlanter", "FAMILIES", "REFERENCES", "RigLease", "inject_via_proxy", "kept_after",
           "post_via_proxy"]

FAMILIES = ("name", "rule_actions", "schedule_status", "sensor_config", "group_membership")

# A schedule body naming `/api/$canary/...` is sent with the planter's own key in that place (`_own_key`).
CANARY_KEY_SLOT = "/api/$canary"

# the client timeout of EVERY rig write transport (planter, recording proxy upstream): a write admitted
# just before its run's fence can take this long to finish, so no takeover window may be shorter
WRITE_TIMEOUT_S = 15.0
# how long such a write can still reach the bridge after its fence check: httpx's timeout is PER PHASE
# (pool wait, connect, request write), and each can take WRITE_TIMEOUT_S before the bridge holds the
# whole request. Every lease's `request_s` must cover it (validated, and floored in `_window`)
WRITE_DRAIN_S = 3 * WRITE_TIMEOUT_S


class CanaryError(RuntimeError):
    pass


class CanaryRefused(CanaryError):
    """An acknowledged mutation reply containing a definite Hue refusal, not a read/transport failure."""


# the field a create's per-intent nonce is stamped into, per class: a sensor's `uniqueid`
# (immutable), a schedule's `description`, anything else's `name`. `mutate()` REFUSES to write it,
# so no family can erase the nonce `is_ours()` proves identity by. Hue caps name at 32 chars.
_ID_FIELD = {"sensors": "uniqueid", "schedules": "description"}
_OWNED = frozenset({"rules", "scenes", "resourcelinks"})  # v1 bodies with `owner`: ours only under the canary key
# a whitelist username the probe may put in a URL: ONE path component, nothing a resolver could walk
# (no `/`, no `.`/`..`, no `%`/`?`/`#`, not empty)
_USERNAME_COMPONENT = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
# what a READER may still act on once its own delete FAILED: every resource of these classes is kept, in the
# ledger and as a leftover. A rule's conditions/actions
# name sensors, schedules, scenes, groups, lights; a schedule's command names sensors, scenes, groups, lights.
# Resourcelinks are in both: deleting one makes the bridge GC its unshared recycle:true targets, the cascade
# path to what the surviving reader still references.
REFERENCES: dict[str, frozenset[str]] = {
    "rules": frozenset({"sensors", "schedules", "scenes", "groups", "lights", "resourcelinks"}),
    "schedules": frozenset({"sensors", "scenes", "groups", "lights", "resourcelinks"}),
}
READERS = frozenset(REFERENCES)
# delete order: rules (they may target a schedule, never the reverse), then schedules, then the links either could
# cascade through, then the rest; newest first inside a tier
TIER = {"rules": 0, "schedules": 1, "resourcelinks": 2}
# Required structural fields only; identity fields are checked alongside these in `_shaped`.
_SHAPE = {"sensors": {"type": str}, "rules": {"conditions": list, "actions": list},
          "schedules": {"command": dict}, "resourcelinks": {"links": list},
          "scenes": {"lights": list}, "groups": {"lights": list}, "lights": {"state": dict}}
PACE_S = 0.15  # between deletes: the bridge answers 429 to bursts (measured 2026-10-26)


def kept_after(failed: set[str], cls: str) -> str | None:
    """The failed reader class that still may reference a `cls` resource, or None if it may be deleted."""
    return next((r for r in sorted(failed) if cls in REFERENCES[r]), None)


def _absent(reply: Any, address: str) -> bool:
    """A GET reply that is exactly Hue error 3 ("not available") for `address` and nothing else."""
    return isinstance(reply, list) and len(reply) == 1 and isinstance(reply[0], dict) and isinstance(
        reply[0].get("error"), dict) and reply[0]["error"].get("type") == 3 and \
        str(reply[0]["error"].get("address", "")).rstrip("/") == address


def id_field(cls: str) -> str:
    return _ID_FIELD.get(cls, "name")


class CanaryPlanter:
    def __init__(self, ip: str, bridge_id: str, key_path: Path | str, *, ca: Path = DEFAULT_CA,
                 port: int = 443, ledger: Path | None = None, fence: Callable[[], str | None] | None = None) -> None:
        require_owner(ip, bridge_id)
        self._ip = ip
        self.bridge_id = bridge_id.upper()
        self._fence = fence  # RigLease.fence: no write once this run may no longer own the bridge
        self.__key = Path(key_path).read_text(encoding="utf-8").strip()
        self._base = f"https://{ip}:{port}"
        self._sni = {"sni_hostname": self.bridge_id.lower()}
        self._http = httpx.Client(verify=bridge_ssl_context(ca), timeout=WRITE_TIMEOUT_S)
        # every resource still owned, (cls, id) -> its identity row, creation order: the stamped `field`/`value`
        # (nonce inside) and a link's `links` as created. The row IS the ledger intent (crash-safe:
        # `intent` before each POST, `created`/`deleted` after, fsynced), so `adopt()` proves by the same row
        self.rows: dict[tuple[str, str], dict[str, Any]] = {}
        self._ledger = ledger
        self._seq = 0

    @property
    def created(self) -> list[tuple[str, str]]:
        return list(self.rows)

    def _note(self, rec: dict[str, Any]) -> None:
        if self._ledger is None:
            return
        self._ledger.parent.mkdir(parents=True, exist_ok=True)
        first = not self._ledger.exists()
        with self._ledger.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec) + "\n")
            f.flush()
            os.fsync(f.fileno())
        if first:  # the new entry itself must survive a crash too
            dfd = os.open(self._ledger.parent, os.O_RDONLY)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)

    def is_ours(self, body: Any, row: dict[str, Any], *, links: bool = True) -> bool:
        """THE identity predicate, every class, every delete and settle: a live body is ours iff its stamped field
        holds the recorded value (nonce inside), its `owner` is the canary key where the class has one, and
        (links=True) a resourcelink holds no entry beyond those recorded: fewer is the bridge dropping a dangling
        entry, more is a foreign edit whose delete would GC a REAL recycle:true target.
        Never the id alone (ids are reused), never owner+name alone."""
        if not isinstance(body, dict) or body.get(row["field"]) != row["value"]:
            return False
        if row["cls"] in _OWNED and body.get("owner") != self.__key:
            return False
        if links and row["cls"] == "resourcelinks":
            live = body.get("links")
            return isinstance(live, list) and {str(x) for x in live} <= set(row["links"])
        return True

    def adopt(self) -> list[tuple[str, str]]:
        """Take over what the ledger says a previous planter created and did not delete (a POST that landed
        between its `intent` and `created` lines included), by `is_ours()` against the LIVE listing. Fails closed
       : a Hue error array, a wrong-shaped listing or an intent that cannot prove identity
        (no nonce, a link with no recorded `links`) raises, so the caller keeps the ledger. Returns the adopted."""
        if self._ledger is None or not self._ledger.exists():
            return []
        want: dict[int, dict[str, Any]] = {}  # n -> intent (+ "id" once created)
        for line in self._ledger.read_text(encoding="utf-8").splitlines():
            try:
                rec = json.loads(line)
            except ValueError:
                continue  # a torn last line: its POST is found through the intent before it, if any
            if rec.get("op") == "intent":
                want[int(rec["n"])] = rec
            elif rec.get("op") == "created" and int(rec.get("n", -1)) in want:
                want[int(rec["n"])]["id"] = str(rec["id"])
            elif rec.get("op") == "deleted":
                for n, w in list(want.items()):
                    if w.get("cls") == rec.get("cls") and w.get("id") == str(rec.get("id")):
                        del want[n]
        adopted: list[tuple[str, str]] = []
        views: dict[str, dict[str, Any]] = {}
        unreadable: list[str] = []
        for rec in want.values():
            cls, field = str(rec["cls"]), id_field(str(rec["cls"]))
            # an intent with no `field` predates the nonce field (schedules carried their nonce in `name` then)
            legacy = "uniqueid" if cls == "sensors" else "name"
            if "field" not in rec and field != legacy:
                field = legacy
            row = {"cls": cls, "field": field, "nonce": rec.get("nonce"), "links": rec.get("links"),
                   "value": rec.get("value") if rec.get("field") == field else rec.get(field)}
            if not row["nonce"] or not row["value"] or (cls == "resourcelinks" and not isinstance(row["links"], list)):
                raise CanaryError(f"ledger intent {rec.get('n')} ({cls}) has no nonce: cannot prove identity")
            if str(row["nonce"]) not in str(row["value"]):  # a damaged/imported row
                raise CanaryError(f"ledger intent {rec.get('n')} ({cls}): value does not carry its nonce: "
                                  "cannot prove identity")
            if cls not in views:
                views[cls] = self._listing(cls)
            for rid, body in views[cls].items():
                if "id" in rec and str(rid) != rec["id"]:
                    continue
                if "id" in rec and not self._shaped(cls, body):
                    self.rows[(cls, str(rid))] = row
                    unreadable.append(f"/{cls}/{rid}")
                    continue
                if (cls, str(rid)) not in self.rows and self.is_ours(body, row, links=False):
                    self.rows[(cls, str(rid))] = row
                    adopted.append((cls, str(rid)))
        if unreadable:
            raise CanaryError(f"adopt: unreadable recorded resources: {', '.join(unreadable)}")
        return adopted

    def _get(self, path: str) -> tuple[int, Any]:
        resp = self._http.get(self._url(path), extensions=self._sni)
        try:
            return resp.status_code, resp.json()
        except ValueError:
            return resp.status_code, None

    def _redact(self, text: str) -> str:
        return KEY_SHAPE.sub("<key-shaped>", text.replace(self.__key, "<canary>"))

    def _listing(self, cls: str) -> dict[str, dict[str, Any]]:
        status, out = self._get(f"/{cls}")
        if status != 200 or not isinstance(out, dict) or not all(isinstance(v, dict) for v in out.values()):
            raise CanaryError(f"list /{cls}: {status} {self._redact(json.dumps(out))[:300]}")
        return out

    def __repr__(self) -> str:
        return f"CanaryPlanter({self.bridge_id}, {len(self.rows)} created)"

    def _url(self, path: str) -> str:
        return f"{self._base}/api/{self.__key}{path}"

    def _ack(self, resp: httpx.Response, what: str, *, create: bool = False, body: Any = None) -> list[dict[str, Any]]:
        """Decode a mutation reply INSIDE `admitted()`. Only a
        nonempty list whose every entry is a `success` or `error` dict (and, for a create, carries
        a `success.id`) is a bridge answer; anything else raises here and the pending intent stays."""
        try:
            out = resp.json()
        except ValueError:
            out = None
        method = "POST" if create else ("DELETE" if what.startswith("delete ") else "PUT")
        path = "/" + what.partition(" ")[2].lstrip("/")
        try:
            validate_ack(resp.status_code, out, method, path, body)
        except RuntimeError as exc:
            raise CanaryError(f"{what}: unacknowledged reply {resp.status_code}") from exc
        return out

    def _check(self, out: list[dict[str, Any]], what: str) -> list[dict[str, Any]]:
        """After the acknowledged reply left `admitted()`: a bridge `error` is a definite refusal."""
        if any("error" in x for x in out):
            raise CanaryRefused(f"{what}: {self._redact(json.dumps(out))[:300]}")
        return out

    def _fenced(self, what: str) -> None:
        why = self._fence() if self._fence is not None else None
        if why is not None:
            raise CanaryError(f"refused {what}: rig lease lost ({why})")

    def _mine(self, cls: str, rid: str) -> dict[str, Any]:
        self._fenced(f"/{cls}/{rid}")
        if (cls, rid) not in self.rows:
            raise CanaryError(f"refused: /{cls}/{rid} was not created by this planter")
        return self.rows[(cls, rid)]

    def _own(self, cls: str, rid: str) -> dict[str, Any] | None:
        """THE settle: one fresh GET of /{cls}/{rid} right before a DELETE or a ledger-only close. Returns the body
        while `is_ours()`; else reconciles the ledger and returns None: exact error 3 -> `gone` (a cascade, an
        earlier delete), another resource at our id -> `foreign_at_id` (ids are reused; theirs is never touched).
        Our own link whose `links` grew is neither: refused, obligation kept. Anything unreadable raises and keeps
        the row."""
        row = self._mine(cls, rid)
        status, cur = self._get(f"/{cls}/{rid}")
        if status == 200 and self._shaped(cls, cur) and self.is_ours(cur, row):
            if cls == "resourcelinks":
                self._targets_ours(rid, cur)
            self._fenced(f"/{cls}/{rid}")  # the lease may have gone while we read
            return cur
        if _absent(cur, f"/{cls}/{rid}"):
            how = "gone"
        elif not self._shaped(cls, cur):  # a 200 that is no resource of the class proves nothing
            raise CanaryError(f"refused /{cls}/{rid}: unreadable ({status} {self._redact(json.dumps(cur))[:200]})")
        elif status == 200 and self.is_ours(cur, row, links=False):
            raise CanaryError(f"refused delete /resourcelinks/{rid}: links changed since create, not ours: "
                              f"{sorted({str(x) for x in cur.get('links', [])} - set(row['links']))}")
        elif status == 200:
            how = "foreign_at_id"
        else:
            raise CanaryError(f"refused /{cls}/{rid}: unreadable ({status} {self._redact(json.dumps(cur))[:200]})")
        self._fenced(f"/{cls}/{rid}")  # a ledger close is an act too
        del self.rows[(cls, rid)]
        self._note({"op": "deleted", "cls": cls, "id": rid, "how": how})
        return None

    @staticmethod
    def _shaped(cls: str, cur: Any, *, victim: bool = False) -> bool:
        """False means UNKNOWN, never absent/foreign or safe to cascade. Optional vendor fields are ignored."""
        if not isinstance(cur, dict):
            return False
        required = {**_SHAPE.get(cls, {}), id_field(cls): str}
        if cls in _OWNED:
            required["owner"] = str
        if victim:
            required["recycle"] = bool
        return all(isinstance(cur.get(k), typ) for k, typ in required.items())

    def _targets_ours(self, rid: str, link: dict[str, Any]) -> None:
        """Deleting a link lets the bridge GC its unshared recycle:true targets, and an unchanged entry does not
        prove its target is still ours: a dangling entry's id may hold another client's resource now.
        Every live recycle:true target must pass `is_ours()` against our row for it;
        an absent or non-recyclable target is never GC'd. Raises (row kept) otherwise, or on an unreadable listing."""
        views: dict[str, dict[str, Any]] = {}
        for entry in (str(x) for x in link.get("links") or []):
            parts = entry.strip("/").split("/")
            if len(parts) != 2:
                raise CanaryError(f"refused delete /resourcelinks/{rid}: entry {entry} unreadable")
            tcls, tid = parts
            if tcls not in views:
                views[tcls] = self._listing(tcls)
            body = views[tcls].get(tid)
            if body is None:
                continue
            if not self._shaped(tcls, body, victim=True):
                raise CanaryError(f"refused delete /resourcelinks/{rid}: target {entry} unreadable")
            if body["recycle"] is False:
                continue
            if tcls == "resourcelinks":
                raise CanaryError(f"refused delete /resourcelinks/{rid}: unsupported_nested_cascade {entry}")
            trow = self.rows.get((tcls, tid))
            if trow is None or not self.is_ours(body, trow, links=False):
                raise CanaryError(f"refused delete /resourcelinks/{rid}: recycle:true target {entry} not ours")

    def read(self, cls: str, rid: str) -> dict[str, Any]:
        """A READ the harness acts on (a probe's baseline/readback): the same identity predicate as every delete.
        The id alone proves nothing (cascade-GC, autodelete, reuse): another resource there raises."""
        row = self._mine(cls, rid)
        status, cur = self._get(f"/{cls}/{rid}")
        if status == 200 and not self._shaped(cls, cur):
            raise CanaryError(f"refused read /{cls}/{rid}: not ours: unreadable ({self._redact(json.dumps(cur))[:200]})")
        if status == 200 and self.is_ours(cur, row, links=False):
            # its readback is probe evidence: the raw key (`owner`, a command address) is masked as `<canary>`, and any
            # other key-shaped string (a probe's never-whitelisted command username) as `<key-shaped>`
            text = self._redact(json.dumps(cur))
            return dict(json.loads(text))
        raise CanaryError(f"refused read /{cls}/{rid}: not ours ({status} {self._redact(json.dumps(cur))[:200]})")

    def _own_key(self, cls: str, body: dict[str, Any]) -> dict[str, Any]:
        """A schedule whose `command.address` is `/api/$canary/...` runs as THIS planter's key (the bridge
        probes): the raw key is put in here, at the wire, so no caller and no ledger line holds it."""
        command = body.get("command") if cls == "schedules" else None
        if not isinstance(command, dict):
            return body
        address = command.get("address")
        if not isinstance(address, str) or not address.startswith(CANARY_KEY_SLOT):
            return body
        return {**body, "command": {**command, "address": "/api/" + self.__key + address[len(CANARY_KEY_SLOT):]}}

    def create(self, cls: str, body: dict[str, Any]) -> str:
        self._fenced(f"create {cls}")
        self._seq += 1
        n = time.time_ns() + self._seq
        nonce, field = secrets.token_hex(4), id_field(cls)
        base = str(body.get(field) or ("hue-bridge-ui-cn" if field == "uniqueid" else "canary"))
        body = {**body, field: f"{base[:23]}-{nonce}"}
        row = {"cls": cls, "field": field, "value": body[field], "nonce": nonce,
               "links": [str(x) for x in body.get("links", [])] if cls == "resourcelinks" else None}
        self._note({"op": "intent", "n": n, **row})
        self._fenced(f"create {cls}")  # `_note` fsyncs and may block past a fence
        with admitted(self._ip, self.bridge_id, {"writer": "canary", "op": "create", "n": n}):
            out = self._ack(self._http.post(self._url(f"/{cls}"), json=self._own_key(cls, body), extensions=self._sni),
                            f"create {cls}", create=True)
        rid = str(self._check(out, f"create {cls}")[0]["success"]["id"])
        self.rows[(cls, rid)] = row
        self._note({"op": "created", "n": n, "cls": cls, "id": rid})
        return rid

    def mutate(self, cls: str, rid: str, sub: str, body: dict[str, Any]) -> None:
        self._mine(cls, rid)
        if sub in ("", "/") and id_field(cls) in body:
            raise CanaryError(f"refused: /{cls}/{rid} {id_field(cls)} carries the planter's identity nonce")
        with admitted(self._ip, self.bridge_id):
            out = self._ack(self._http.put(self._url(f"/{cls}/{rid}{sub}"), json=body, extensions=self._sni),
                            f"mutate /{cls}/{rid}{sub}", body=body)
        self._check(out, f"mutate /{cls}/{rid}{sub}")

    def probe_whitelist_delete(self, username: str) -> dict[str, Any]:
        """Bridge probe: does this bridge still answer the local `DELETE /config/whitelist/<u>`?
        Asked ONLY for a username that is not in the whitelist (read first, refused otherwise), so whatever
        the bridge does, no identity can be removed. Returns status + decoded reply with the username masked."""
        self._fenced("probe whitelist delete")
        if not _USERNAME_COMPONENT.fullmatch(username):
            raise CanaryError("refused: whitelist delete probe needs a username that is one plain key component")
        listing = self._http.get(self._url("/config"), extensions=self._sni).json()
        whitelist = listing.get("whitelist") if isinstance(listing, dict) else None
        self._fenced("probe whitelist delete")  # the lease may have gone during that read
        if not isinstance(whitelist, dict) or username in whitelist or username == self.__key:
            raise CanaryError("refused: whitelist delete probe needs a username provably absent from the whitelist")
        with admitted(self._ip, self.bridge_id):
            resp = self._http.delete(self._url(f"/config/whitelist/{username}"), extensions=self._sni)
            text = resp.text.replace(username, "<absent-username>").replace(self.__key, "<canary>")
            try:
                answer = json.loads(resp.text)
            except ValueError:
                answer = None
            # settled only by a definite answer (the target is absent, so none can change state): a Hue reply
            # list of success/error entries, or an HTTP refusal of the method; anything else keeps the intent
            hue = isinstance(answer, list) and bool(answer) and all(
                isinstance(x, dict) and len(x) == 1 and ("error" in x or "success" in x) for x in answer)
            if not (resp.status_code == 200 and hue) and resp.status_code not in (403, 404, 405, 501):
                raise CanaryError(f"whitelist delete probe: unacknowledged reply {resp.status_code}")
        try:
            body: Any = json.loads(text)
        except ValueError:
            body = text[:300]
        return {"status": resp.status_code, "reply": body}

    def delete(self, cls: str, rid: str) -> None:
        """DELETE /{cls}/{rid} only while `_own()` just read it as ours; a settled row sends nothing."""
        self._mine(cls, rid)  # the mutator-exemption scan reads this line (tests/test_exemptions.py); `_own` checks it again
        if self._own(cls, rid) is None:
            return
        with admitted(self._ip, self.bridge_id):
            out = self._ack(self._http.delete(self._url(f"/{cls}/{rid}"), extensions=self._sni),
                            f"delete /{cls}/{rid}")
        # error 3 = already gone, but ONLY when it names this resource: an error
        # about another address says nothing about this one, and validate_ack already refused it
        if not _absent(out, f"/{cls}/{rid}"):
            self._check(out, f"delete /{cls}/{rid}")
        del self.rows[(cls, rid)]
        self._note({"op": "deleted", "cls": cls, "id": rid, "how": "delete"})

    def remove(self, cls: str, rid: str) -> None:
        """`delete` under a name callers outside the exempt files can use: the mutator-exemption scan reads any `.delete(`
        call as a bridge request, and this request is sent here, by the planter, on its own resource only."""
        self.delete(cls, rid)

    def forget(self, cls: str, rid: str) -> None:
        """Ledger-only close of a resource the bridge removed itself (a cascade the caller observed): never a
        DELETE, only `_own()`, which refuses while it is still ours and present."""
        if self._own(cls, rid) is not None:
            raise CanaryError(f"refused forget /{cls}/{rid}: still on the bridge")

    def remove_referrers(self) -> list[str]:
        """Adopt the ledger, then delete every owned reader and resourcelink (the first two tiers) before anything
        else is cleaned: one naming a Hue Bridge UI resource makes its revert refuse reverse_ref. Raises unless all went."""
        self.adopt()
        before = [x for x in self.rows if x[0] in TIER]
        if errors := self.cleanup(lambda x: x[0] in TIER):
            raise CanaryError("; ".join(errors))
        return [f"/{c}/{i}" for c, i in before if (c, i) not in self.rows]

    @contextmanager
    def temporary(self, cls: str, body: dict[str, Any]) -> Iterator[str]:
        """Create one resource and delete it when the block exits, success or not (the live
        cycle drill's foreign rule). The delete is this exempt file's, like every other."""
        rid = self.create(cls, body)
        try:
            yield rid
        finally:
            self.delete(cls, rid)

    def cleanup(self, select: Callable[[tuple[str, str]], bool] = lambda x: True) -> list[str]:
        """Delete what `select` picks (default: all owned), TIER order, newest first within a tier, each settled by
        `_own()` first. Once a reader's delete fails, what it may still reference (`kept_after`) stays, in the
        ledger, and is reported as a leftover."""
        errors: list[str] = []
        failed: set[str] = set()
        last = len(TIER)  # everything that is no reader and no link: after both
        for cls, rid in sorted((x for x in reversed(self.created) if select(x)), key=lambda x: TIER.get(x[0], last)):
            reader = kept_after(failed, cls)
            if reader is not None:
                errors.append(f"kept /{cls}/{rid}: a {reader[:-1]} delete failed")
                continue
            try:
                time.sleep(PACE_S)
                self.delete(cls, rid)
            except (CanaryError, CoordinatorRefused, httpx.HTTPError) as e:
                failed |= {cls} & READERS
                errors.append(str(e))
        return errors

    def __enter__(self) -> CanaryPlanter:
        return self

    def __exit__(self, *exc: object) -> None:
        errs = self.cleanup()
        self._http.close()
        if errs:
            raise CanaryError("canary cleanup incomplete: " + "; ".join(errs))


class RigLease:
    """The CROSS-HOST half of the rig's mutual exclusion. `RigLock` is a per-host flock,
    so runs from two hosts on the same bridge were not serialized. The lease is a
    CLIP sensor ON THE BRIDGE (canary key: foreign to Hue Bridge UI, created and deleted only here) whose
    `state.status` a daemon thread bumps every `heartbeat_s`. Liveness is clock-free: a lease is
    alive iff its counter moved within its window, so host and bridge clocks never meet.

    Both sides of the timing contract:
    - the HOLDER's cadence travels in the lease's `name` (`hue_bridge_ui lease <hb ms> <stale> <req ms>`); a
      contender watches `(max(stale) + 2) * max(hb) + max(req)` of both runs' settings, never its own
     . A lease whose cadence it cannot read is watched `MAX_HB_S` long.
    - the holder FENCES itself (`fence()`): its own writes stop once no beat has been confirmed for
      `stale_after * heartbeat_s`, strictly inside any contender's window, or once its lease is gone
      or replaced on the bridge. A fence latches: ownership once uncertain is never trusted again
     . A beat is confirmed only by a Hue `success` reply, and each beat first checks
      the sensor at our id still carries our `uniqueid`.
    - timing values are validated before any bridge resource exists.

    `acquire()` order: take the record's own flock (`<record>.lock`, held until `release()`; the
    kernel drops it on any death), delete what a dead run on THIS host left (its record), create
    ours (intent recorded first, nonce in `uniqueid`), start heartbeating, then watch every OTHER lease
    on the bridge. Any that moves is a live run: ours is deleted and acquire raises. Stale ones are
    deleted (only if still the same `uniqueid`). Two runs racing in step both back off; neither runs.
    Any exception after our sensor exists releases it."""

    MODEL = "HueBridgeUIRigLease"
    MAX_HB_S = 60.0
    DELETE_GAP_S = 2.0  # longest pause allowed from sending a lease's identity GET to sending its DELETE

    def __init__(self, ip: str, bridge_id: str, key_path: Path | str, record: Path, *, ca: Path = DEFAULT_CA,
                 port: int = 443, heartbeat_s: float = 5.0, stale_after: float = 3.0,
                 request_s: float | None = None) -> None:
        if not loopback(ip):
            raise CoordinatorRefused("bridge sensor leases are retired; use the rig coordinator executor")
        request_s = WRITE_DRAIN_S if request_s is None else request_s
        if not (math.isfinite(heartbeat_s) and 0 < heartbeat_s <= self.MAX_HB_S):
            raise ValueError(f"rig lease heartbeat_s={heartbeat_s!r}: must be finite, > 0 and <= {self.MAX_HB_S}")
        if not (math.isfinite(stale_after) and 2 <= stale_after <= 20):
            raise ValueError(f"rig lease stale_after={stale_after!r}: must be finite, in [2, 20]")
        if not (math.isfinite(request_s) and WRITE_DRAIN_S <= request_s <= self.MAX_HB_S):
            # below the transports' real drain bound a contender could take over while an admitted
            # write is still on its way to the bridge
            raise ValueError(f"rig lease request_s={request_s!r}: must be finite, >= the {WRITE_DRAIN_S:g} s "
                             f"write drain bound and <= {self.MAX_HB_S}")
        self.bridge_id = bridge_id.upper()
        self.__key = Path(key_path).read_text(encoding="utf-8").strip()
        self._base = f"https://{ip}:{port}"
        self._sni = {"sni_hostname": self.bridge_id.lower()}
        self._ca = ca
        self.record = record
        # >= WRITE_DRAIN_S: a write admitted just before the holder's fence may take this long to
        # reach the bridge, so a contender waits it out too
        self.request_s = request_s
        self.heartbeat_s = heartbeat_s
        self.stale_after = stale_after
        self.id: str | None = None
        self.uniqueid: str | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_ok = 0.0  # monotonic START of the last confirmed beat (conservative for the fence)
        self._lost: str | None = None
        self._keep_record = False  # a lease release could not prove ours stays named in the record
        self._mu = threading.Lock()
        self._lock_fd: int | None = None  # flock on `<record>.lock`: serializes the record reclaim

    def _client(self, timeout: float = 15) -> httpx.Client:
        return httpx.Client(verify=bridge_ssl_context(self._ca), timeout=timeout)

    def _url(self, path: str) -> str:
        return f"{self._base}/api/{self.__key}{path}"

    def _write_record(self, rec: dict[str, Any] | None) -> None:
        if rec is None:
            self.record.unlink(missing_ok=True)
        else:
            tmp = self.record.with_suffix(".tmp")
            with tmp.open("w", encoding="utf-8") as f:
                json.dump(rec, f)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.record)
        dfd = os.open(self.record.parent, os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)

    def _leases(self, c: httpx.Client) -> dict[str, dict[str, Any]]:
        out = c.get(self._url("/sensors"), extensions=self._sni).json()
        if not isinstance(out, dict) or not all(isinstance(v, dict) for v in out.values()):
            raise CanaryError(f"list /sensors: {json.dumps(out)[:300]}")
        return {k: v for k, v in out.items() if v.get("modelid") == self.MODEL}

    def _delete(self, c: httpx.Client, rid: str, uid: str,
                guard: Callable[[], str | None] | None = None) -> str:
        """Delete /sensors/<rid> only while it still carries `uid`: ids are reused.
        Hue v1 has no conditional DELETE, so the identity GET proves nothing once THIS process may
        have stalled past its own fence: a contender may have reaped the lease and the bridge handed
        the id to a LIVE run's lease. `guard` (None = still owned) is re-read after the GET, right
        before the DELETE; a stalled deleter never sends it.
        The DELETE itself then reaches the bridge within WRITE_DRAIN_S, inside every
        contender's window margin. Returns "deleted", "absent" (not ours at that id) or "refused"."""
        read = time.monotonic()  # BEFORE the GET is sent: the identity holds as of some instant after this
        cur = c.get(self._url(f"/sensors/{rid}"), extensions=self._sni).json()
        if not isinstance(cur, dict) or cur.get("uniqueid") != uid:
            return "absent"  # gone, or the id now names another sensor: not ours to delete
        if guard is not None and guard() is not None:
            return "refused"
        if time.monotonic() - read > self.DELETE_GAP_S:
            # every caller (a dead run's record, a stale lease, our own release): a reap + id reuse
            # needs a whole contender window (>= WRITE_DRAIN_S), never fits in DELETE_GAP_S
            return "refused"
        out = c.delete(self._url(f"/sensors/{rid}"), extensions=self._sni).json()
        # a type-3 error is "already gone" only when it names THIS sensor
        if not isinstance(out, list) or not out or any(
                not isinstance(x, dict) or ("error" in x and not (
                    isinstance(x["error"], dict) and x["error"].get("type") == 3
                    and str(x["error"].get("address", "")).rstrip("/") == f"/sensors/{rid}"))
                for x in out):
            raise CanaryError(f"delete lease /sensors/{rid}: {json.dumps(out)[:300]}")
        return "deleted"

    def _counter(self, body: dict[str, Any]) -> Any:
        return (body.get("state") or {}).get("status")

    def _name(self) -> str:
        return (f"hue_bridge_ui lease {math.ceil(self.heartbeat_s * 1000)} {math.ceil(self.stale_after)} "
                f"{math.ceil(self.request_s * 1000)}")

    def _window(self, body: dict[str, Any]) -> float:
        """How long to watch another lease before calling it stale: both runs' settings, worst case."""
        hb, st, rq = self.MAX_HB_S, 20.0, self.MAX_HB_S  # a cadence we cannot read: the worst case
        parts = str(body.get("name", "")).split()
        if len(parts) == 5 and parts[:2] == ["hue_bridge_ui", "lease"] and all(x.isdigit() for x in parts[2:]):
            hb, st = min(int(parts[2]) / 1000, self.MAX_HB_S), min(float(parts[3]), 20.0)
            rq = min(int(parts[4]) / 1000, self.MAX_HB_S)
        # the holder fences itself after `stale_after` unconfirmed beats; + 2 beats of margin, + one
        # request timeout for a write it admitted just before its fence, never below the real drain bound
        return (max(st, self.stale_after) + 2) * max(hb, self.heartbeat_s) + max(rq, self.request_s, WRITE_DRAIN_S)

    def _lock(self) -> None:
        """Serialize the record reclaim inside RigLease itself: the reclaim
        deletes by id the lease its record names, which is safe only while no live run on this host
        still owns that record. A caller's RigLock is not proof; this flock is, and the kernel drops
        it on any death (SIGKILL included), so a dead run's record is still reclaimed."""
        fd = os.open(self.record.with_suffix(".lock"), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            raise RuntimeError(f"another rig run on this host holds the rig lease record {self.record}: "
                               "refusing to run") from None
        self._lock_fd = fd

    def _unlock(self) -> None:
        if self._lock_fd is not None:
            os.close(self._lock_fd)
            self._lock_fd = None

    def acquire(self) -> RigLease:
        self._lock()
        try:
            return self._acquire()
        except BaseException:
            self._unlock()  # idempotent: release() may already have dropped it
            raise

    def _acquire(self) -> RigLease:
        with self._client() as c:
            old = None
            try:
                old = json.loads(self.record.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                pass
            if isinstance(old, dict) and old.get("uniqueid"):
                self._keep_record = True
                raise RuntimeError("could not reap this host's recorded lease: ambiguous ownership; refusing to run")
            uid = f"hue-bridge-ui-lease-{secrets.token_hex(6)}"
            self._write_record({"uniqueid": uid, "pid": os.getpid(), "host": os.uname().nodename})
            out = c.post(self._url("/sensors"), json={
                "name": self._name(), "type": "CLIPGenericStatus", "modelid": self.MODEL,
                "manufacturername": "hue-bridge-ui-test", "swversion": "1.0", "uniqueid": uid}, extensions=self._sni).json()
            if not isinstance(out, list) or not out or "success" not in out[0]:
                self._write_record(None)
                raise CanaryError(f"create lease: {json.dumps(out)[:300]}")
            self.id, self.uniqueid = str(out[0]["success"]["id"]), uid
            self._last_ok = time.monotonic()
            try:
                self._thread = threading.Thread(target=self._beat, name="rig-lease", daemon=True)
                self._thread.start()
                seen = {k: v for k, v in self._leases(c).items() if k != self.id}
                first = {k: self._counter(v) for k, v in seen.items()}
                uids = {k: v.get("uniqueid") for k, v in seen.items()}
                alive: set[str] = set()
                end = time.monotonic() + max((self._window(v) for v in seen.values()), default=0.0)
                while first and time.monotonic() < end and alive != set(first):
                    time.sleep(min(self.heartbeat_s / 4, 0.5))
                    now = self._leases(c)
                    alive |= {k for k, v in first.items() if k in now and (
                        self._counter(now[k]) != v or now[k].get("uniqueid") != uids[k])}
                    alive -= {k for k in alive if k not in now}  # released meanwhile
                if alive:
                    holder = self._leases(c)
                    raise RuntimeError("another rig run holds the bridge lease "
                                       f"{[(k, holder.get(k, {}).get('uniqueid')) for k in sorted(alive)]}: refusing to run")
                for rid in first:  # stale: its heartbeat stopped (a dead run on some host)
                    if self._delete(c, rid, str(uids[rid]), guard=self.fence) == "refused":
                        # it is still on the bridge: going on would run beside it
                        why = self.fence()
                        raise RuntimeError(f"rig lease lost while acquiring: {why}" if why is not None
                                           else f"could not reap stale lease /sensors/{rid}: refusing to run")
                if self.fence() is not None:
                    raise RuntimeError(f"rig lease lost while acquiring: {self.fence()}")
            except BaseException:
                self.release()
                raise
        return self

    def _lose(self, why: str) -> None:
        with self._mu:
            if self._lost is None:
                self._lost = why

    def _lapsed(self) -> str | None:
        """The latched loss, or the time-based one (latched here). Caller holds `_mu`."""
        if self._lost is None and self.id is not None and \
                time.monotonic() - self._last_ok > self.stale_after * self.heartbeat_s:
            self._lost = f"no confirmed heartbeat for {self.stale_after * self.heartbeat_s:g} s"
        return self._lost

    def fence(self) -> str | None:
        """None while this run provably owns the bridge; else why not (latched). Every rig write path
        (the recording proxy, the canary planter, the exit recovery) refuses to write once it is set.
        Fails closed with no lease held: never acquired, or released."""
        with self._mu:
            why = self._lapsed()
            if why is None and self.id is None:
                return "no rig lease held"
            return why

    def _beat(self) -> None:
        n = 0
        with self._client(timeout=min(self.heartbeat_s, 15)) as c:
            while not self._stop.wait(self.heartbeat_s) and self.fence() is None:
                n = n % 1000 + 1
                t0 = time.monotonic()
                try:
                    cur = c.get(self._url(f"/sensors/{self.id}"), extensions=self._sni).json()
                    if not isinstance(cur, dict) or cur.get("uniqueid") != self.uniqueid:
                        self._lose(f"lease /sensors/{self.id} gone or replaced: {json.dumps(cur)[:200]}")
                        return
                    if self.fence() is not None:  # it may have latched during the GET
                        return
                    out = c.put(self._url(f"/sensors/{self.id}/state"), json={"status": n},
                                extensions=self._sni).json()
                except (httpx.HTTPError, ValueError):
                    continue  # a missed beat; the fence trips after `stale_after * heartbeat_s` of them
                if isinstance(out, list) and out and all(isinstance(x, dict) and "success" in x for x in out):
                    with self._mu:
                        self._last_ok = max(self._last_ok, t0)
                elif isinstance(out, list) and any(isinstance(x, dict) and (x.get("error") or {}).get("type") == 3
                                                   for x in out):
                    # deleted between the identity GET and this PUT: another host took the lease. The
                    # owner notices NOW, not after its fence interval
                    self._lose(f"lease /sensors/{self.id} deleted under this run: {json.dumps(out)[:200]}")
                    return

    def release(self) -> None:
        """Idempotent. Latch the fence FIRST (no write passes once release begins),
        stop beating, then delete the lease ONLY if this run still provably owned it: once ownership
        lapsed a contender may have reaped it and the bridge reused its id, and Hue v1 has no
        conditional DELETE. A lease not deleted stays named in the record, so
        this host's next `acquire()` reclaims it; another host reaps it once it is stale.
        A lease that never took the record's flock (`_lock()` refused it, or never ran) has no authority
        over the record: it only latches its fence."""
        with self._mu:
            owned = self._lapsed() is None and self.id is not None
            if self._lost is None:
                self._lost = "rig lease released"
        if self._lock_fd is None:
            return
        self._stop.set()
        if self._thread is not None:
            self._thread.join(self.heartbeat_s + 16)
            self._thread = None
        try:
            self._release_record(owned)
        finally:
            self._unlock()

    def _release_record(self, owned: bool) -> None:
        if self.id is not None and self.uniqueid is not None:
            self._keep_record = True  # transport failure must retain the recovery obligation
            def still() -> str | None:  # inside the fence interval of the last confirmed beat
                ok = time.monotonic() - self._last_ok <= self.stale_after * self.heartbeat_s
                return None if ok else "lapsed"
            done = "refused"
            if owned and still() is None:
                with self._client() as c:
                    done = self._delete(c, self.id, self.uniqueid, guard=still)
            self._keep_record = done == "refused"
            self.id = None
        if not self._keep_record:
            self._write_record(None)


def inject_via_proxy(proxy_port: int, proxy_ca: Path, bridge_id: str, web_key_path: Path | str, path: str,
                     body: dict[str, Any]) -> Any:
    """ONE raw PUT through the recording proxy as Hue Bridge UI (web key). Used only at a canary-created target."""
    key = Path(web_key_path).read_text(encoding="utf-8").strip()
    with httpx.Client(verify=bridge_ssl_context(proxy_ca), timeout=15) as c:
        r = c.put(f"https://127.0.0.1:{proxy_port}/api/{key}{path}", json=body,
                  extensions={"sni_hostname": bridge_id.lower()})
        return r.json()


def post_via_proxy(proxy_port: int, proxy_ca: Path, bridge_id: str, web_key_path: Path | str, path: str,
                   body: dict[str, Any]) -> Any:
    """ONE raw POST through the recording proxy (127.0.0.1 only, never a bridge address) as Hue Bridge UI
    (web key). Used only by offline proxy tests against the fake bridge (the request-drain
    test, the mutator-exemption scan)."""
    key = Path(web_key_path).read_text(encoding="utf-8").strip()
    with httpx.Client(verify=bridge_ssl_context(proxy_ca), timeout=15) as c:
        r = c.post(f"https://127.0.0.1:{proxy_port}/api/{key}{path}", json=body,
                   extensions={"sni_hostname": bridge_id.lower()})
        return r.json()


class StalledPutViaProxy:
    """ONE raw PUT through the recording proxy (127.0.0.1 only, never a bridge address) as Hue Bridge UI (web key),
    sent in stages so an offline test can hold it at an exact point of the proxy handler's life:
    `connect()` (accepted, request line not sent), `head()` (headers sent, body not),
    `body()`, `reply()`. Used only by offline proxy tests against the fake bridge."""

    def __init__(self, proxy_port: int, proxy_ca: Path, bridge_id: str, web_key_path: Path | str, path: str,
                 body: dict[str, Any]) -> None:
        import socket
        import ssl
        key = Path(web_key_path).read_text(encoding="utf-8").strip()
        self._data = json.dumps(body).encode()
        self._head = (f"PUT /api/{key}{path} HTTP/1.1\r\nHost: 127.0.0.1:{proxy_port}\r\n"
                      f"Content-Type: application/json\r\nContent-Length: {len(self._data)}\r\n"
                      "Connection: close\r\n\r\n").encode()
        raw = socket.create_connection(("127.0.0.1", proxy_port), timeout=15)
        self._s = bridge_ssl_context(proxy_ca).wrap_socket(raw, server_hostname=bridge_id.lower())

    def head(self) -> None:
        self._s.sendall(self._head)

    def body(self) -> None:
        self._s.sendall(self._data)

    def reply(self) -> Any:
        out = b""
        while chunk := self._s.recv(65536):
            out += chunk
        return json.loads(out.split(b"\r\n\r\n", 1)[1])

    def close(self) -> None:
        self._s.close()


def inject_v2_via_proxy(proxy_port: int, proxy_ca: Path, bridge_id: str, web_key_path: Path | str, path: str,
                        body: dict[str, Any]) -> Any:
    """ONE raw CLIP v2 PUT through the recording proxy (127.0.0.1 only) as Hue Bridge UI (web key, v2 header): the
    positive control. Used only at a `hue_bridge_ui#canary`-created configuration."""
    key = Path(web_key_path).read_text(encoding="utf-8").strip()
    if not path.startswith("/clip/v2/resource/entertainment_configuration/"):
        raise CanaryError("v2 injection is only for an entertainment configuration")
    with httpx.Client(verify=bridge_ssl_context(proxy_ca), timeout=15) as c:
        r = c.put(f"https://127.0.0.1:{proxy_port}{path}", json=body, headers={"hue-application-key": key},
                  extensions={"sni_hostname": bridge_id.lower()})
        return r.json()


class CanaryV2:
    def sequence_stop(self, helper: str, receipt: Any) -> None:
        """seq-switch-stop only: stand in for a switch stopping a receipted sequence helper."""
        from hue_bridge_ui.core.address import Class
        from hue_bridge_ui.core.receipts import Receipt, landed_create
        from hue_bridge_ui.core.tag import recorded_tag, tag_of
        from hue_bridge_ui.core.address import Resource
        if not isinstance(receipt, Receipt) or receipt.bridge_id != self.bridge_id or \
                not receipt.automation_id.startswith("auto:sequence:"):
            raise CanaryRefused("sequence stop needs its install receipt")
        sensors = [o for o in receipt.ops if landed_create(o) and o.addr.cls is Class.sensors]
        if not any(o.addr.id == helper for o in sensors):
            raise CanaryRefused("helper not in sequence receipt")
        # the switch stop writes the receipt's ARMED flag false (never the stage status, which an in-flight
        # stage action can write back after the stop: seen on a live seq-switch-stop rep).
        flags = [o for o in sensors if (o.post_image or {}).get("type") == "CLIPGenericFlag"]
        if len(flags) != 1:
            raise CanaryRefused("sequence receipt has no armed flag")
        op = flags[0]
        armed = op.addr.id
        path = f"/sensors/{armed}/state"
        with admitted(self._ip, self.bridge_id):
            raw = self._http.get(f"{self._base}/api/{self.__key}/sensors/{armed}", extensions=self._sni).json()
            if not isinstance(raw, dict) or raw.get("type") != "CLIPGenericFlag" or \
                    tag_of(Resource(Class.sensors, armed, raw)) != recorded_tag(op):
                raise CanaryRefused("sequence helper identity changed")
            response = self._http.put(f"{self._base}/api/{self.__key}{path}", json={"flag": False},
                                      extensions=self._sni)
            validate_ack(response.status_code, response.json(), "PUT", path, {"flag": False})

    def stale_sequence_light(self, light: str, ledger: Any) -> None:
        """seq-switch-stop stale negative: one owed Middle test light, never an unrecorded target."""
        if self.bridge_id != BRIDGE or light != "23" or light not in ledger.lights:
            raise CanaryRefused("stale sequence test needs the oracle debt for Middle light 23")
        path = "/lights/23/state"
        body = {"on": True, "bri": 77}
        with admitted(self._ip, self.bridge_id):
            response = self._http.put(f"{self._base}/api/{self.__key}{path}", json=body, extensions=self._sni)
            validate_ack(response.status_code, response.json(), "PUT", path, body)

    """hue_bridge_ui#canary's own v2 entertainment configurations on the LIVE rig (second-streamer, slot-respect): create, start,
    stop and delete ONLY configurations this object created; every request admitted + acknowledged (coordinator)."""

    def __init__(self, ip: str, bridge_id: str, key_path: Path | str, *, ca: Path = DEFAULT_CA, port: int = 443) -> None:
        require_owner(ip, bridge_id)
        self._ip, self.bridge_id = ip, bridge_id.upper()
        self._sni = {"sni_hostname": self.bridge_id.lower()}
        self.__key = Path(key_path).read_text(encoding="utf-8").strip()
        self._base = f"https://{ip}:{port}"
        self._http = httpx.Client(verify=bridge_ssl_context(ca), timeout=WRITE_TIMEOUT_S)
        self.created: list[str] = []

    def __repr__(self) -> str:
        return f"CanaryV2(bridge_id={self.bridge_id!r})"

    def _send(self, verb: str, path: str, body: Any = None) -> tuple[int, Any]:
        from tests.harness.coordinator import validate_v2_ack
        with admitted(self._ip, self.bridge_id):
            r = self._http.request(verb, self._base + path, json=body, headers={"hue-application-key": self.__key},
                                   extensions=self._sni)
            try:
                out = r.json() if r.content else None
            except ValueError:
                out = None
            validate_v2_ack(r.status_code, out, verb, path)  # success or a definite refusal; else the intent stays
        return r.status_code, out

    def create(self, entertainment_rids: list[str], name: str) -> str:
        code, out = self._send("POST", "/clip/v2/resource/entertainment_configuration",
                               {"type": "entertainment_configuration", "metadata": {"name": name},
                                "configuration_type": "other", "locations": {"service_locations": [
                                    {"service": {"rid": r, "rtype": "entertainment"},
                                     "positions": [{"x": 0.0, "y": 0.0, "z": 0.0}]} for r in entertainment_rids]}})
        if code >= 300:
            raise CanaryError(f"canary v2 create: HTTP {code} {json.dumps(out)[:200]}")
        cid = str(out["data"][0]["rid"])
        self.created.append(cid)
        return cid

    def action(self, cid: str, action: str) -> tuple[int, Any]:
        if cid not in self.created or action not in ("start", "stop"):
            raise CanaryError(f"refused: {cid} {action}")
        return self._send("PUT", f"/clip/v2/resource/entertainment_configuration/{cid}", {"action": action})

    def delete(self, cid: str) -> None:
        if cid not in self.created:
            raise CanaryError(f"refused: {cid} was not created by this canary")
        code, out = self._send("DELETE", f"/clip/v2/resource/entertainment_configuration/{cid}")
        if code >= 300:
            raise CanaryError(f"canary v2 delete: HTTP {code} {json.dumps(out)[:200]}")
        self.created.remove(cid)

    def close(self) -> None:
        self._http.close()
