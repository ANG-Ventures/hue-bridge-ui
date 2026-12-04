"""A fake Hue bridge for tests: stdlib HTTPS server, openssl-minted throwaway PKI.

Serves a v1 dump (with *raw* synthetic keys substituted in, the way a real bridge
carries them), a CLIP v2 eventstream fed from a queue, and records every request.
PUT `/api/<key>/lights/<id>/state` is accepted ONLY so the liveness harness can be
exercised offline; it is never reachable from app code (the client has no PUT).
"""

from __future__ import annotations

import hashlib
import json
import queue
import secrets
import ssl
import string
import subprocess
import threading
import time
import uuid
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

_ALNUM = string.ascii_letters + string.digits


def synthetic_key() -> str:
    """A 40-char key-shaped value built at runtime (no key-shaped literal in the tree)."""
    return "".join(secrets.choice(_ALNUM) for _ in range(40))


def _openssl(*args: str) -> None:
    subprocess.run(["openssl", *args], check=True, capture_output=True)


@dataclass(frozen=True)
class PKI:
    ca: Path
    leaf_cert: Path
    leaf_key: Path
    wrong_cn_cert: Path
    wrong_cn_key: Path
    other_ca_cert: Path
    other_ca_key: Path


def make_pki(d: Path, bridge_id: str) -> PKI:
    d.mkdir(parents=True, exist_ok=True)

    def ca(name: str) -> tuple[Path, Path]:
        k, c = d / f"{name}.key", d / f"{name}.pem"
        _openssl("ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", str(k))
        _openssl("req", "-x509", "-new", "-key", str(k), "-out", str(c), "-days", "2",
                 "-subj", f"/O=hue-bridge-ui-test/CN={name}", "-addext", "basicConstraints=critical,CA:TRUE",
                 "-addext", "keyUsage=critical,keyCertSign,cRLSign")
        return c, k

    def leaf(name: str, cn: str, ca_c: Path, ca_k: Path) -> tuple[Path, Path]:
        k, csr, c = d / f"{name}.key", d / f"{name}.csr", d / f"{name}.pem"
        ext = d / f"{name}.ext"
        ext.write_text("basicConstraints=CA:FALSE\nkeyUsage=digitalSignature\nextendedKeyUsage=serverAuth\n")
        _openssl("ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", str(k))
        _openssl("req", "-new", "-key", str(k), "-out", str(csr), "-subj", f"/O=hue-bridge-ui-test/CN={cn}")
        _openssl("x509", "-req", "-in", str(csr), "-CA", str(ca_c), "-CAkey", str(ca_k), "-CAcreateserial",
                 "-out", str(c), "-days", "2", "-extfile", str(ext))
        return c, k

    ca_c, ca_k = ca("test-root")
    lc, lk = leaf("leaf", bridge_id.lower(), ca_c, ca_k)
    wc, wk = leaf("wrong-cn", "0011223344556677", ca_c, ca_k)
    oc, ok = ca("other-root")
    oc_leaf, ok_leaf = leaf("other-leaf", bridge_id.lower(), oc, ok)
    return PKI(ca_c, lc, lk, wc, wk, oc_leaf, ok_leaf)


@dataclass
class FakeBridge:
    dump: dict[str, Any]
    key: str
    subscribers: "list[queue.Queue[str | None]]" = field(default_factory=list)
    calls: list[tuple[str, str]] = field(default_factory=list)
    send_keepalive: bool = True
    put_hook: Any = None  # callable(light_id, body) -> None, run after a PUT applies
    pre_put: Any = None  # callable(light_id, body) -> body, may rewrite a PUT (a rule winning the race)
    # a v1 write surface for BridgeWriter tests. Off by default, so the read-only
    # tests keep seeing POST/DELETE -> 405 and non-light PUT -> error 3.
    writable: bool = False
    extra_keys: dict[str, str] = field(default_factory=dict)  # raw key -> label (e.g. a canary key)
    # keys minted through the Hue cloud link path: the bridge stores such a username as its `hue-application-id`
    # (whitelist entry + every schedule `command.address`), measured on a v1 bridge
    cloud_keys: set[str] = field(default_factory=set)
    writes: list[tuple[str, str, Any, str]] = field(default_factory=list)  # (method, keyless path, body, key)
    lightstates: dict[str, dict[str, Any]] = field(default_factory=dict)  # scene id -> {light: state}
    reject_next: Any = None  # callable(method, keyless path, body) -> error list | None
    # deleting a resourcelink garbage-collects every linked `recycle:true` resource no other link holds
    # (measured on a bridge). Opt-in, so older suites keep the bare-DELETE behaviour they assert on.
    cascade_gc: bool = False
    # v2: entertainment configurations; each create also makes its v1 mirror group (type Entertainment)
    v2_configs: dict[str, dict[str, Any]] = field(default_factory=dict)
    v2_writes: list[tuple[str, str, Any, str]] = field(default_factory=list)  # (method, v2 path, body, key)
    # first-run pairing (`hue_bridge_ui setup`): the unauthenticated `GET /api/0/config` and `POST /api`. The round link
    # button is a test-controlled flag; `press_link_after=N` presses it once N pairing attempts were refused.
    link_button: bool = False
    press_link_after: int | None = None
    pair_attempts: int = 0
    paired: dict[str, str] = field(default_factory=dict)  # minted key -> its clientkey

    # ------------------------------------------------------------------ first-run surface
    def public_config(self) -> dict[str, Any]:
        """What a bridge answers to `GET /api/0/config` with no key (a subset of its config, no whitelist)."""
        cfg = self.dump.get("config", {})
        return {k: cfg[k] for k in ("name", "datastoreversion", "swversion", "apiversion", "mac", "bridgeid",
                                    "factorynew", "replacesbridgeid", "modelid", "starterkitid") if k in cfg}

    def pair(self, body: Any) -> list[dict[str, Any]]:
        """`POST /api`: a new key (and a clientkey if asked) while the link button is pressed, else error 101."""
        self.pair_attempts += 1
        if self.press_link_after is not None and self.pair_attempts > self.press_link_after:
            self.link_button = True
        dt = body.get("devicetype") if isinstance(body, dict) else None
        if not isinstance(dt, str) or not dt:
            return [{"error": {"type": 2, "address": "/", "description": "body contains invalid json"}}]
        if not self.link_button:
            return [{"error": {"type": 101, "address": "", "description": "link button not pressed"}}]
        key = synthetic_key()
        ck = secrets.token_hex(16).upper()
        self.paired[key] = ck
        self.extra_keys[key] = dt
        self.dump.setdefault("config", {}).setdefault("whitelist", {})[key] = {"name": dt}
        ok: dict[str, Any] = {"username": key}
        if body.get("generateclientkey") is True:
            ok["clientkey"] = ck
        return [{"success": ok}]

    # ------------------------------------------------------------------ v2 surface
    @staticmethod
    def light_rid(lid: str) -> str:
        return f"00000000-0000-4000-8000-{int(lid):012x}"

    def app_id(self, key: str) -> str:
        return "a0000000-0000-4000-8000-" + hashlib.sha256(key.encode()).hexdigest()[:12]

    def stored_username(self, key: str) -> str:
        """How the bridge stores `key` where a username is persisted: a cloud-minted key as its app id."""
        return self.app_id(key) if key in self.cloud_keys else key

    def _store_command(self, cmd: Any) -> Any:
        if isinstance(cmd, dict) and isinstance(cmd.get("address"), str):
            parts = cmd["address"].split("/", 3)
            if len(parts) == 4 and parts[0] == "" and parts[1] == "api":
                return {**cmd, "address": f"/api/{self.stored_username(parts[2])}/{parts[3]}"}
        return cmd

    def _v2_key(self, key: str | None) -> str | None:
        return key if key is not None and (key == self.key or key in self.extra_keys or key in self.cloud_keys) else None

    def _v2_err(self, code: int, desc: str) -> tuple[int, Any]:
        return code, {"errors": [{"description": desc}], "data": []}

    def v2_lights(self) -> list[dict[str, Any]]:
        return [{"id": self.light_rid(lid), "id_v1": f"/lights/{lid}", "type": "light",
                 "metadata": {"name": b.get("name", "")}} for lid, b in sorted(self.dump.get("lights", {}).items())]

    def v2(self, method: str, path: str, key: str | None, body: Any) -> tuple[int, Any]:
        k = self._v2_key(key)
        if k is None:
            return self._v2_err(403, "unauthorized user")
        rest = path.split("?")[0].removeprefix("/clip/v2/resource/").strip("/").split("/")
        if method == "GET":
            if rest == ["light"]:
                return 200, {"errors": [], "data": self.v2_lights()}
            if rest[0] == "light" and len(rest) == 2:
                one = [x for x in self.v2_lights() if x["id"] == rest[1]]
                return (200, {"errors": [], "data": one}) if one else self._v2_err(404, "Not Found")
            if rest == ["entertainment"]:  # one per light; renderer = v1 capabilities.streaming.renderer
                return 200, {"errors": [], "data": [
                    {"id": "e" + self.light_rid(lid)[1:], "type": "entertainment", "id_v1": f"/lights/{lid}",
                     "renderer": bool(((b.get("capabilities") or {}).get("streaming") or {}).get("renderer")),
                     "renderer_reference": {"rid": self.light_rid(lid), "rtype": "light"}}
                    for lid, b in sorted(self.dump.get("lights", {}).items())]}
            if rest[0] == "entertainment_configuration":
                cfgs = list(self.v2_configs.values()) if len(rest) == 1 else \
                    [self.v2_configs[rest[1]]] if rest[1] in self.v2_configs else None
                if cfgs is None:
                    return self._v2_err(404, "Not Found")
                return 200, {"errors": [], "data": json.loads(json.dumps(cfgs))}
            return self._v2_err(404, "Not Found")
        if not self.writable:
            return self._v2_err(405, "method not allowed")
        self.v2_writes.append((method, path, body, k))
        if rest[0] != "entertainment_configuration":
            return self._v2_err(405, "method not allowed")
        rlights = {self.light_rid(lid): lid for lid in self.dump.get("lights", {})}
        if method == "POST" and len(rest) == 1:
            if not isinstance(body, dict) or body.get("type") != "entertainment_configuration":
                return self._v2_err(400, "invalid body")
            ents = {"e" + r[1:]: r for r in rlights}
            members = [ls.get("rid") for ls in body.get("light_services") or []] + [
                ents.get(str((sl.get("service") or {}).get("rid")))
                for sl in (body.get("locations") or {}).get("service_locations") or []]
            members = list(dict.fromkeys(members))
            if not members or any(r not in rlights for r in members):
                return self._v2_err(400, "light_services: unknown light")
            cid = str(uuid.uuid4())
            gid = self._new_id("groups")
            name = str((body.get("metadata") or {}).get("name", ""))
            self.dump.setdefault("groups", {})[gid] = {"name": name, "lights": [rlights[r] for r in members],
                                                     "sensors": [], "type": "Entertainment", "class": "Other",
                                                     "state": {"all_on": False, "any_on": False}, "recycle": False,
                                                     "stream": {"proxymode": "auto", "proxynode": "/bridge",
                                                                "active": False, "owner": None},
                                                     "action": {"on": False, "alert": "none"}}
            self.v2_configs[cid] = {
                "id": cid, "type": "entertainment_configuration", "id_v1": f"/groups/{gid}", "name": name,
                "status": "inactive", "configuration_type": body.get("configuration_type", "other"),
                "metadata": {"name": name},
                "channels": [{"channel_id": i, "position": {"x": 0, "y": 0, "z": 0},
                              "members": [{"service": {"rid": "e" + r[1:], "rtype": "entertainment"}, "index": 0}]}
                             for i, r in enumerate(members)],
                "light_services": [{"rid": r, "rtype": "light"} for r in members],
                "locations": body.get("locations") or {"service_locations": []}}
            return 200, {"errors": [], "data": [{"rid": cid, "rtype": "entertainment_configuration"}]}
        if len(rest) != 2 or rest[1] not in self.v2_configs:
            return self._v2_err(404, "Not Found")
        cfg = self.v2_configs[rest[1]]
        if method == "DELETE":
            del self.v2_configs[rest[1]]
            self.dump["groups"].pop(cfg["id_v1"].rsplit("/", 1)[1], None)
            return 200, {"errors": [], "data": [{"rid": rest[1], "rtype": "entertainment_configuration"}]}
        if method != "PUT" or not isinstance(body, dict):
            return self._v2_err(405, "method not allowed")
        if "action" in body:
            if body["action"] == "start":
                busy = [c for c in self.v2_configs.values() if c["status"] == "active" and c is not cfg]
                if busy:  # the streaming slot is one per bridge
                    return self._v2_err(409, "another entertainment configuration is active")
                cfg["status"], cfg["active_streamer"] = "active", {"rid": self.app_id(k), "rtype": "auth_v1"}
            elif body["action"] == "stop":
                cfg["status"] = "inactive"
                cfg.pop("active_streamer", None)
            else:
                return self._v2_err(400, "invalid action")
        for f in ("metadata", "light_services", "locations"):
            if f in body:
                cfg[f] = json.loads(json.dumps(body[f]))
        if "metadata" in body:
            cfg["name"] = cfg["metadata"].get("name", "")
        return 200, {"errors": [], "data": [{"rid": rest[1], "rtype": "entertainment_configuration"}]}

    def _key_of(self, path: str) -> tuple[str | None, str]:
        """(raw key, keyless rest) for `/api/<key>/<rest>`; key None if not whitelisted."""
        parts = path.split("/", 3)
        if len(parts) < 3 or parts[1] != "api":
            return None, ""
        k = parts[2]
        rest = parts[3] if len(parts) > 3 else ""
        ok = k == self.key or k in self.extra_keys
        return (k if ok else None), rest.strip("/")

    def _v1(self, path: str) -> tuple[int, Any]:
        key, rest = self._key_of(path)
        if key is None:
            return 200, [{"error": {"type": 1, "address": "/", "description": "unauthorized user"}}]
        if rest == "":
            return 200, self.dump
        parts = rest.split("/")
        if parts[0] == "capabilities":
            return 200, self._capabilities()
        if parts[0] == "scenes" and len(parts) == 2 and parts[1] in self.dump.get("scenes", {}):
            return 200, {**self.dump["scenes"][parts[1]], "lightstates": self.lightstates.get(parts[1], {})}
        node: Any = self.dump.get(parts[0])
        for p in parts[1:]:
            node = node.get(p) if isinstance(node, dict) else None
        if node is None:
            return 200, [{"error": {"type": 3, "address": "/" + rest, "description": "not available"}}]
        return 200, node

    def apply_put(self, light_id: str, body: Mapping[str, Any]) -> None:
        st = self.dump["lights"][light_id]["state"]
        # a light only takes the attributes it has (an on/off plug has no bri/ct; the bridge ignores them)
        st.update({k: v for k, v in body.items() if k in ("on", "bri", "ct", "xy", "hue", "sat") and
                   (k in st or not self.writable)})
        if self.writable and ("xy" in body or "ct" in body or "hue" in body) and "colormode" in st:
            # bridge priority xy > ct > hs (measured on the dev bridge 2026-10-26)
            st["colormode"] = "xy" if "xy" in body else "ct" if "ct" in body else "hs"
            if "xy" not in body and "xy" in st:  # the bridge derives xy from ct/hs; any change will do
                st["xy"] = [round(st["xy"][0] + 0.0013, 4), st["xy"][1]]
        data: dict[str, Any] = {"id": f"fake-{light_id}", "id_v1": f"/lights/{light_id}", "type": "light"}
        if "on" in body:
            data["on"] = {"on": bool(body["on"])}
        if "bri" in body:
            data["dimming"] = {"brightness": round((int(body["bri"]) - 1) / 253 * 100, 2)}
        self.push([{"creationtime": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "data": [data], "id": secrets.token_hex(8), "type": "update"}])
        if self.put_hook is not None:
            self.put_hook(light_id, body)

    # ------------------------------------------------------------------ v1 write surface
    _COUNTED = ("lights", "groups", "scenes", "rules", "schedules", "sensors", "resourcelinks")
    _TOTALS = {"lights": 63, "groups": 64, "scenes": 200, "rules": 250, "schedules": 100, "sensors": 250,
               "resourcelinks": 64}

    def _capabilities(self) -> dict[str, Any]:
        caps: dict[str, Any] = json.loads(json.dumps(self.dump.get("_capabilities", {})))
        for cls in self._COUNTED:
            if cls in caps and isinstance(caps[cls], dict) and "total" in caps[cls]:
                caps[cls]["available"] = caps[cls]["total"] - len(self.dump.get(cls, {}))
        return caps

    def _err(self, t: int, addr: str, desc: str) -> tuple[int, Any]:
        return 200, [{"error": {"type": t, "address": "/" + addr, "description": desc}}]

    def _new_id(self, cls: str) -> str:
        if cls == "scenes":
            return secrets.token_urlsafe(12)[:15].replace("-", "a").replace("_", "b")
        used = [int(k) for k in self.dump.get(cls, {}) if k.isdigit()]
        return str(max(used, default=0) + 1)

    def _owner(self, key: str) -> str:
        return key

    def v1_write(self, method: str, path: str, body: Any) -> tuple[int, Any]:
        """A small, faithful-enough v1 write surface (success/error envelopes as the bridge sends)."""
        key, rest = self._key_of(path)
        if key is None:
            return self._err(1, "", "unauthorized user")
        self.writes.append((method, "/" + rest, body, key))
        if self.reject_next is not None:
            err = self.reject_next(method, "/" + rest, body)
            if err is not None:
                return 200, err
        parts = rest.split("/")
        cls = parts[0]
        now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S")
        if method == "POST" and len(parts) == 1 and cls in ("scenes", "sensors", "rules", "groups", "schedules",
                                                            "resourcelinks"):
            if not isinstance(body, dict):
                return self._err(2, rest, "body contains invalid json")
            caps = self._capabilities().get(cls, {})
            if isinstance(caps, dict) and caps.get("available", 1) <= 0:
                return self._err(301, rest, "resource table full")
            rid = self._new_id(cls)
            rec = json.loads(json.dumps(body))
            ls = rec.pop("lightstates", None)
            if cls == "resourcelinks" and len(rec.get("links") or []) > 64:
                # measured on a bridge: 64 entries created, 65 refused
                return self._err(11, "resourcelinks/links", "too many items in list")
            if cls in ("scenes", "rules", "resourcelinks"):
                rec["owner"] = self._owner(key)
            if cls == "scenes":
                rec.setdefault("appdata", {"version": 0, "data": ""})
                rec.update({"locked": False, "picture": "", "lastupdated": now, "version": 2})
                self.lightstates[rid] = {lid: {a: x for a, x in st.items() if a != "transitiontime"}
                                         for lid, st in ls.items()} if isinstance(ls, dict) else {
                    lid: {k: v for k, v in self.dump["lights"][lid]["state"].items()
                          if k in ("on", "bri", "ct", "xy")} for lid in rec.get("lights", [])}
            if cls == "rules":
                rec.update({"created": now, "lasttriggered": "none", "timestriggered": 0})
                rec.setdefault("status", "enabled")
            if cls == "schedules":
                # measured on a bridge: `autodelete:false` is refused on a W-form (error 6)
                # and on an unbounded `R/` repeat (error 6);
                # R-forms carry `starttime` = the create time; W-forms and absolute times carry none
                lt = str(rec.get("localtime", ""))
                if (lt.startswith("W") or lt.startswith("R/")) and rec.get("autodelete") is False:
                    return self._err(6, rest, "parameter, autodelete, not available")
                rec.update({"created": now, "status": rec.get("status", "enabled")})
                if "command" in rec:
                    rec["command"] = self._store_command(rec["command"])
                if lt.startswith("R"):
                    rec["starttime"] = now
            if cls == "sensors":
                rec.setdefault("state", {})
                rec["state"]["lastupdated"] = "none"
                rec.setdefault("config", {"on": True, "reachable": True})
            self.dump.setdefault(cls, {})[rid] = rec
            return 200, [{"success": {"id": rid}}]
        if len(parts) < 2 or parts[1] not in self.dump.get(cls, {}):
            return self._err(3, rest, f"resource, /{rest}, not available")
        res = self.dump[cls][parts[1]]
        if method == "DELETE" and len(parts) == 2:
            gone = self.dump[cls].pop(parts[1])
            if cls == "resourcelinks" and self.cascade_gc:
                held = {x for lk in self.dump["resourcelinks"].values() for x in lk.get("links") or []}
                for x in gone.get("links") or []:
                    c, _, i = x.strip("/").partition("/")
                    if x not in held and (self.dump.get(c) or {}).get(i, {}).get("recycle") is True:
                        self.dump[c].pop(i)
                        if c == "scenes":
                            self.lightstates.pop(i, None)
            if cls == "scenes":  # lightstates belong to scenes only
                self.lightstates.pop(parts[1], None)
            for link in self.dump.get("resourcelinks", {}).values():
                # a deleted linked resource drops out of every link (measured on a bridge)
                if f"/{rest}" in (link.get("links") or []):
                    link["links"] = [x for x in link["links"] if x != f"/{rest}"]
            return 200, [{"success": f"/{rest} deleted"}]
        if method != "PUT" or not isinstance(body, dict):
            return self._err(4, rest, "method not available")
        sub = parts[2:]
        out = []
        if "recycle" in body:  # measured on the dev bridge 2026-10-26: error 8 on every class
            return self._err(8, f"{rest}/recycle", "parameter, recycle, is not modifiable")
        if cls == "lights" and sub == ["state"]:
            st = res.get("state") or {}
            if not st.get("on") and not body.get("on"):  # the bridge refuses colour/bri on an off light
                bad = [k for k in body if k in ("bri", "ct", "xy", "hue", "sat")]
                if bad:
                    return 200, [{"error": {"type": 201, "address": f"/lights/{parts[1]}/state/{k}",
                                            "description": f"parameter, {k}, is not modifiable. Device is set to off."}}
                                 for k in bad]
            self.apply_put(parts[1], body)
            return 200, [{"success": {f"/lights/{parts[1]}/state/{k}": v}} for k, v in body.items()]
        if cls == "lights" and sub in ([], ["config"]):
            # device_config: a light's name, its config.startup (merged per sub-key). A mixed
            # envelope like the bridge's: accepted keys land and are answered, refused keys get an error each
            for k, v in body.items():
                if (not sub and k != "name") or (sub and k != "startup") or (sub and not isinstance(v, dict)):
                    out.append({"error": {"type": 8, "address": f"/{rest}/{k}",
                                          "description": f"parameter, {k}, is not modifiable"}})
                    continue
                if sub:
                    res.setdefault("config", {}).setdefault("startup", {}).update(json.loads(json.dumps(v)))
                    # a v1 bridge answers at the doubled path /lights/N/config/config/startup/<s> (measured)
                    out += [{"success": {f"/{rest}/config/{k}/{s}": x}} for s, x in v.items()]
                else:
                    res[k] = v
                    # a v1 bridge echoes a stored name normalized (ASCII ' -> U+2019, measured)
                    echo = v.replace("'", "\u2019") if isinstance(v, str) else v
                    out.append({"success": {f"/{rest}/{k}": echo}})
            return 200, out
        if cls == "groups" and sub == ["action"]:
            if "scene" in body:
                sc = self.dump.get("scenes", {}).get(str(body["scene"]))
                if sc is None:
                    return self._err(7, rest + "/scene", "invalid value")
                # baseline scenes carry no lightstates in the fixture: recall re-asserts "on"
                ls = self.lightstates.get(str(body["scene"]), {lid: {"on": True} for lid in sc.get("lights", [])})
                for lid, st in ls.items():
                    if lid in self.dump["lights"]:
                        self.apply_put(lid, st)
            else:
                for lid in res.get("lights", []):
                    self.apply_put(lid, body)
            return 200, [{"success": {f"/groups/{parts[1]}/action/{k}": v}} for k, v in body.items()]
        if cls == "scenes" and sub == []:
            for k, v in body.items():
                if k == "lightstates":
                    # the real bridge does not store/echo a lightstate's transitiontime (measured on a bridge, 2026-10-27)
                    self.lightstates.setdefault(parts[1], {}).update(
                        {lid: {a: x for a, x in st.items() if a != "transitiontime"} for lid, st in v.items()})
                elif k in ("name", "lights", "storelightstate"):
                    res[k] = v
                else:
                    return self._err(8, f"{rest}/{k}", f"parameter, {k}, is not modifiable")
                out.append({"success": {f"/{rest}/{k}": v}})
            res["lastupdated"] = now
            return 200, out
        if cls == "rules" and sub == []:
            for k, v in body.items():
                if k not in ("name", "status", "conditions", "actions"):
                    return self._err(8, f"{rest}/{k}", f"parameter, {k}, is not modifiable")
                res[k] = v
                out.append({"success": {f"/{rest}/{k}": v}})
            return 200, out
        if cls == "schedules" and sub == []:
            for k, v in body.items():
                if k not in ("name", "status", "command", "localtime", "autodelete"):
                    return self._err(8, f"{rest}/{k}", f"parameter, {k}, is not modifiable")
                res[k] = self._store_command(v) if k == "command" else v
                out.append({"success": {f"/{rest}/{k}": v}})  # the echo is what was sent; the store aliases
            return 200, out
        if cls == "groups" and sub == []:
            for k, v in body.items():
                if k not in ("name", "lights", "class"):
                    return self._err(8, f"{rest}/{k}", f"parameter, {k}, is not modifiable")
                res[k] = v
                out.append({"success": {f"/{rest}/{k}": v}})
            return 200, out
        if cls == "sensors" and sub in ([], ["state"], ["config"]):
            node = res if not sub else res.setdefault(sub[0], {})
            for k, v in body.items():
                if not sub and k != "name":
                    return self._err(8, f"{rest}/{k}", f"parameter, {k}, is not modifiable")
                node[k] = v
                out.append({"success": {f"/{rest}/{k}": v}})
            if sub == ["state"]:
                res["state"]["lastupdated"] = now
            return 200, out
        return self._err(3, rest, f"resource, /{rest}, not available")

    def push(self, events: list[dict[str, Any]]) -> None:
        """Fan out to every open eventstream (a real bridge serves each connection)."""
        frame = f"id: {int(time.time())}:0\ndata: {json.dumps(events)}\n\n"
        for q in list(self.subscribers):
            q.put(frame)

    def close_streams(self) -> None:
        for q in list(self.subscribers):
            q.put(None)


def _handler(fb: FakeBridge) -> type[BaseHTTPRequestHandler]:
    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a: object) -> None:
            return None

        def _send(self, code: int, body: Any) -> None:
            data = json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _v2(self) -> bool:
            if self.path == "/auth/v1":
                fb.calls.append((self.command, self.path))
                k = fb._v2_key(self.headers.get("hue-application-key"))
                data = b"{}"
                self.send_response(200 if k else 403)
                if k:
                    self.send_header("hue-application-id", fb.app_id(k))
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return True
            if not self.path.startswith("/clip/v2/resource/"):
                return False
            fb.calls.append((self.command, self.path))
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(n) or b"null") if n else None
            code, out = fb.v2(self.command, self.path, self.headers.get("hue-application-key"), body)
            self._send(code, out)
            return True

        def do_GET(self) -> None:
            if self._v2():
                return
            fb.calls.append(("GET", self.path))
            if self.path == "/eventstream/clip/v2":
                if self.headers.get("hue-application-key") != fb.key:
                    self._send(403, {"error": "forbidden"})
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Connection", "close")
                self.end_headers()
                q: queue.Queue[str | None] = queue.Queue()
                fb.subscribers.append(q)
                try:
                    if fb.send_keepalive:
                        self.wfile.write(b": hi\n\n")
                        self.wfile.flush()
                    while True:
                        try:
                            item = q.get(timeout=0.2)
                        except queue.Empty:
                            continue
                        if item is None:
                            return
                        self.wfile.write(item.encode())
                        self.wfile.flush()
                except OSError:
                    return
                finally:
                    fb.subscribers.remove(q)
            if self.path in ("/api/0/config", "/api/config"):
                self._send(200, fb.public_config())
                return
            code, body = fb._v1(self.path)
            self._send(code, body)

        def _body(self) -> Any:
            n = int(self.headers.get("Content-Length") or 0)
            return json.loads(self.rfile.read(n) or b"null")

        def do_PUT(self) -> None:
            if self._v2():
                return
            fb.calls.append(("PUT", self.path))
            if fb.writable:
                code, out = fb.v1_write("PUT", self.path, self._body())
                self._send(code, out)
                return
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(n) or b"{}")
            parts = self.path.strip("/").split("/")
            if len(parts) == 5 and parts[0] == "api" and parts[1] == fb.key and parts[2] == "lights" \
                    and parts[4] == "state" and parts[3] in fb.dump["lights"]:
                fb.apply_put(parts[3], fb.pre_put(parts[3], body) if fb.pre_put else body)
                self._send(200, [{"success": {f"/lights/{parts[3]}/state/{k}": v}} for k, v in body.items()])
                return
            self._send(200, [{"error": {"type": 3, "address": self.path, "description": "not available"}}])

        def _refuse(self) -> None:
            if self._v2():
                return
            fb.calls.append((self.command, self.path))
            if self.command == "POST" and self.path.rstrip("/") == "/api":
                self._send(200, fb.pair(self._body()))
                return
            if fb.writable:
                code, out = fb.v1_write(self.command, self.path, self._body() if self.command == "POST" else None)
                self._send(code, out)
                return
            self._send(405, {"error": "method"})

        do_POST = do_DELETE = _refuse

    return H


class TLSServer(ThreadingHTTPServer):
    """Loopback HTTPS whose TLS handshake runs on the per-connection thread, not in `accept()`:
    a wrapped LISTENING socket handshakes inline on the one serve_forever thread, so a stalled or starved
    handshake delays every later accept and a bounded-timeout client sees ConnectTimeout (seen in a full-suite run)."""

    daemon_threads = True

    def __init__(self, handler: type[BaseHTTPRequestHandler], cert: Path, key: Path) -> None:
        super().__init__(("127.0.0.1", 0), handler)
        self._ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self._ctx.load_cert_chain(str(cert), str(key))

    def finish_request(self, request: Any, client_address: Any) -> None:
        try:
            conn = self._ctx.wrap_socket(request, server_side=True)
        except (ssl.SSLError, OSError):  # a failed handshake drops that connection only, as accept() did
            return
        try:
            self.RequestHandlerClass(conn, client_address, self)  # type: ignore[arg-type]  # typeshed Self
        finally:
            self.shutdown_request(conn)


@contextmanager
def serve(fb: FakeBridge, cert: Path, key: Path) -> Iterator[int]:
    srv = TLSServer(_handler(fb), cert, key)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        yield int(srv.server_address[1])
    finally:
        fb.close_streams()
        srv.shutdown()
        srv.server_close()
