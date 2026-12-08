"""Only `hue_bridge_ui/writer/` and the enumerated exemptions may send a mutating
request. AST scan of every .py in the repo for mutating HTTP verbs; the set of files that
contain one must equal the exemption list's present members.
"""

from __future__ import annotations

import ast
from pathlib import Path

from hue_bridge_ui.exemptions import MUTATOR_EXEMPTIONS
from tests._fixtures import REPO

MUTATING = {"put", "post", "delete", "patch"}
VERB_STRINGS = {"PUT", "POST", "DELETE", "PATCH"}
# Test doubles that SERVE (not send) mutating verbs, and this scanner itself.
# exemptions for private scripts the public cut does not ship
PRIVATE_SCRIPT_EXEMPTIONS = frozenset({"scripts/mint_identity.py"})
SERVERS = {"tests/fakebridge.py", "tests/test_exemptions.py"}
# These calls either validate an envelope, execute the in-memory fake, or delegate to the
# already-exempt CanaryV2. They do not send HTTP; direct requests in these files remain scanned.
HELPER_CALLS = {
    "tests/compiler/test_coordinator_effects.py": {"c.validate_v2_ack"},
    "tests/writer/test_proxy_gate.py": {"fb.v2", "px.permit_v2", "px.permit"},  # permit = a verdict, no request
    "tests/writer/test_v2_writer.py": {"fb.v2"},
    "tests/importer/test_proxy_import.py": {"proxy.permit"},  # verdict only; writer remains the sender
    "tests/importer/test_stage.py": {"rp.engine.apply_v1_write"},  # in-process engine write door (CLIP owner check), no HTTP
    "tests/e2e/probes_effects.py": {"p.canary.delete"},
    "tests/e2e/test_effects_stream.py": {"p.canary.delete"},  # delegates to the exempt CanaryV2
    "tests/cleanup/test_door.py": {"ProxyLine"},  # a proxy-log record built as test data, no request
}
# Tests that POST to Hue Bridge UI's OWN web app (FastAPI TestClient), never to a bridge; asserted below.
APP_CLIENTS = {"tests/e2e/test_phase2.py", "tests/writer/test_http_boundary.py", "tests/writer/test_controls_write_paths.py",
               "tests/web/test_programmer.py", "tests/web/test_light_page.py", "tests/web/test_switch_pages.py",
               "tests/compiler/test_c2_switch_conflict.py", "tests/web/test_scenes_depth.py",
               "tests/web/test_effects_ui.py", "tests/cleanup/test_routes.py",
               "tests/compiler/test_sequence_removal_routes.py", "tests/web/test_page_speed.py",
               "tests/web/test_pins.py", "tests/web/test_device_settings.py",
               "tests/web/test_rendered_old_name.py",
               "tests/web/test_addon_mode.py", "tests/web/test_pairing.py",
               "tests/web/test_moved_bridge.py"}  # test_pins, test_rendered_old_name: client from test_programmer._web
# POSTs to the deployed Hue Bridge UI's /api/write through Caddy (HTTPS), never to a bridge; asserted below.
FRONTDOOR_CLIENTS = {"tests/harness/frontdoor_relight_gate.py"}
# Effects UI integration: TestClient owns the app in-process; the browser leg posts only observations
# through its per-run SSH loopback tunnel. Each destination and every mutating site is asserted below.
EFFECTS_UI_CLIENTS = {"tests/stream/test_effects_web_runtime.py", "tests/harness/effects_ui_driver.py"}
# Gamut Undo gate: POSTs Hue Bridge UI /api/write through Caddy, plus ONE direct bridge PUT as the
# `hue_bridge_ui#canary` key (the "other client" of the negative control) on light 8's state; asserted below.
GAMUT_GATE_CLIENTS = {"tests/harness/gamut_undo_gate.py"}
# engine tests: their verbs go to the engine's IN-PROCESS handler (`api.handle` / the rig's `write`), never
# over a socket to a bridge; asserted below (no HTTP client imported). The engine's HTTPS path is BridgeWriter's.
ENGINE_CLIENTS = {"tests/engine/test_auth.py", "tests/engine/test_differential.py", "tests/engine/test_goldens_engine.py",
                  "tests/engine/test_persistence.py", "tests/engine/test_safety.py", "tests/engine/test_rules_unit.py",
                  "tests/engine/test_serve.py", "tests/engine/test_ich_playback.py",
                  "tests/engine/test_household_semantics.py", "tests/engine/test_plug_daylight.py",
                  "tests/engine/test_timer_schedules.py",
                  "tests/engine/test_official_app_v2.py", "hue_bridge_ui/engine/v2.py"}  # v2.py: apply_v1_write, in process
# MQTT to a disposable loopback mosquitto (the engine's MQTT floor); its "POST" is the engine's in-process crud
MQTT_FLOOR = {"tests/engine/test_mosquitto_floor.py"}
# owned-accessory ingest; its "POST /rules" is the rig's in-process write (asserted with ENGINE_CLIENTS)
ENGINE_CLIENTS |= {"tests/engine/test_accessories.py"}
MQTT_FLOOR |= {"tests/engine/test_accessories_mosquitto.py"}  # same broker fixture, engine crud in-process
# `hue_bridge_ui effects ack-failed` POSTs Hue Bridge UI's OWN /api/write on its configured listener (loopback
# or unix socket) while the server holds the journals, never a bridge; asserted below.
SELF_CLIENTS = {"hue_bridge_ui/stream/service.py": "ack_via_server"}
# exemptions that mutate without HTTP : host-side request files into the engine's state dir
NON_HTTP_EXEMPTIONS = {"hue_bridge_ui/engine/cli.py"}


def _is_queue(recv: ast.expr) -> bool:
    """`queue.put(...)` is not HTTP. Receivers named like a queue/sink are skipped; anything
    else with a .put/.post/.delete/.patch call is treated as a mutating request (fail closed)."""
    name = ast.unparse(recv).rsplit(".", 1)[-1].lower()
    return name in {"q", "queue", "sink", "evq", "events"} or name.endswith(("_q", "queue"))


def _route_decorators(tree: ast.AST) -> set[int]:
    """ids of `@app.post(...)` / `@router.put(...)` decorator calls: they SERVE a verb, never send it."""
    out = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for d in node.decorator_list:
                if isinstance(d, ast.Call) and isinstance(d.func, ast.Attribute) and \
                        isinstance(d.func.value, ast.Name) and d.func.value.id in {"app", "router"}:
                    out.add(id(d))
    return out


def _mutating_sites(src: str, helpers: frozenset[str] = frozenset()) -> list[int]:
    tree = ast.parse(src)
    routes = _route_decorators(tree)
    lines = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and ast.unparse(node.func) in helpers:
            continue
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in MUTATING \
                and not _is_queue(node.func.value) and id(node) not in routes:
            lines.append(node.lineno)
        # any call handed a mutating verb literal (`c.request("PUT", u)`, `_http("POST", u)`,
        # `self._req("DELETE", p)`): fail closed, whatever the helper is called
        if isinstance(node, ast.Call):
            for a in [*node.args, *(k.value for k in node.keywords)]:
                if isinstance(a, ast.Constant) and a.value in VERB_STRINGS:
                    lines.append(node.lineno)
        if isinstance(node, ast.keyword) and node.arg == "method" and \
                isinstance(node.value, ast.Constant) and node.value.value in VERB_STRINGS:
            lines.append(node.value.lineno)
    return sorted(set(lines))


def _scan() -> dict[str, list[int]]:
    out = {}
    for p in sorted(REPO.rglob("*.py")):
        rel = p.relative_to(REPO).as_posix()
        if rel.startswith((".venv/", ".git/", "tests/fixtures/")) or "/__pycache__/" in rel:
            continue
        if rel.startswith("hue_bridge_ui/writer/") or rel in SERVERS or rel in APP_CLIENTS or rel in FRONTDOOR_CLIENTS \
                or rel in EFFECTS_UI_CLIENTS or rel in GAMUT_GATE_CLIENTS or rel in ENGINE_CLIENTS \
                or rel in MQTT_FLOOR or rel in SELF_CLIENTS:
            continue
        sites = _mutating_sites(p.read_text(encoding="utf-8"), frozenset(HELPER_CALLS.get(rel, set())))
        if sites:
            out[rel] = sites
    return out


def test_exemption_list_is_exactly_the_named_files() -> None:
    assert MUTATOR_EXEMPTIONS == frozenset({"scripts/mint_identity.py", "tests/harness/liveness.py",
                                            "tests/harness/recording_proxy.py", "tests/harness/canary.py",
                                            "hue_bridge_ui/engine/cli.py", "hue_bridge_ui/setup.py"})


def test_only_exempt_files_send_mutating_requests() -> None:
    found = _scan()
    present = {e for e in MUTATOR_EXEMPTIONS if (REPO / e).exists()}
    assert set(found) == present - NON_HTTP_EXEMPTIONS, found
    # every exemption exists (none is a dead entry); the private scripts only in the private tree (the public cut
    # never ships them: tools/public_cut/never.txt)
    private_tree = (REPO / "tools" / "public_cut" / "ship.txt").is_file()
    assert present == (MUTATOR_EXEMPTIONS if private_tree else MUTATOR_EXEMPTIONS - PRIVATE_SCRIPT_EXEMPTIONS)
    assert "tests/harness/liveness.py" in found  # the harness really is detected (scanner sees it)


def test_scanner_catches_a_planted_mutator() -> None:
    planted = "import httpx\nhttpx.Client().put('https://x/api/k/lights/1/state', json={})\n"
    assert _mutating_sites(planted) == [2]
    assert _mutating_sites("p.canary.delete(cid)\nhttpx.Client().delete(url)\n",
                           frozenset({"p.canary.delete"})) == [2]
    assert _mutating_sites("c.request('POST', u)\n") == [1]
    assert _mutating_sites("urllib.request.Request(u, method='DELETE')\n") == [1]
    assert _mutating_sites("c.get(u)\nc.stream('GET', u)\nsink.put(x)\nself.evq.put(x)\n") == []
    # a FastAPI route decorator serves POST; it is not a request. The same call NOT as a decorator is caught.
    assert _mutating_sites("@app.post('/api/write/x')\nasync def f(): ...\n") == []
    assert _mutating_sites("app.post('https://bridge/api/k/lights/1/state')\n") == [1]
    assert _mutating_sites("@client.post('/x')\ndef f(): ...\n") == [1]
    assert _mutating_sites("st, b = _http('PUT', url, body)\n") == [1]
    assert _mutating_sites("self._req('POST', '/api', b)\n") == [1]


def test_harness_writes_only_the_test_light_state() -> None:
    src = (REPO / "tests/harness/liveness.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    puts = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
            and n.func.attr == "put" and not _is_queue(n.func.value)]
    assert len(puts) == 1
    assert "self._url('/state')" in ast.unparse(puts[0])
    assert 'f"{self._base}/api/{self.__key}/lights/{self.light_id}{sub}"' in src


def _puts_and_friends(rel: str) -> list[str]:
    tree = ast.parse((REPO / rel).read_text(encoding="utf-8"))
    return [ast.unparse(n) for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
            and n.func.attr in MUTATING and not _is_queue(n.func.value)]


def test_frontdoor_gate_posts_only_to_hue_bridge_ui_and_reads_the_bridge() -> None:
    """Its one POST is Hue Bridge UI's own write API through `_Front` (Caddy); the bridge connection is GET only."""
    (rel,) = FRONTDOOR_CLIENTS
    tree = ast.parse((REPO / rel).read_text(encoding="utf-8"))
    fns = {n.name: n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)}
    reqs = {name: [ast.unparse(c) for c in ast.walk(fn) if isinstance(c, ast.Call)
                   and isinstance(c.func, ast.Attribute) and c.func.attr == "request"] for name, fn in fns.items()}
    posts = [(name, c) for name, cs in reqs.items() for c in cs if "'POST'" in c]
    assert [n for n, _ in posts] == ["front_write"] and "f'/api/write/light/" in posts[0][1]
    assert "c = _Front()" in ast.unparse(fns["front_write"])
    assert all("'GET'" in c for c in reqs["bridge_light"]) and reqs["bridge_light"]


def test_gamut_gate_writes_hue_bridge_ui_and_one_canary_put_on_light_state() -> None:
    """Every mutating call is either `front(...)` (Hue Bridge UI /api/write through `_Front`) or the single
    canary-key PUT in `foreign_put` to `/lights/{g.LIGHT}/state`; no other bridge write exists."""
    (rel,) = GAMUT_GATE_CLIENTS
    src = (REPO / rel).read_text(encoding="utf-8")
    tree = ast.parse(src)
    fns = {n.name: n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)}
    sites = {ln for ln in _mutating_sites(src)}
    owner = {ln: name for name, fn in fns.items() for ln in sites
             if fn.lineno <= ln <= (fn.end_lineno or fn.lineno)}
    assert set(owner) == sites, sites - set(owner)  # no module-level mutator
    assert set(owner.values()) <= {"front", "write_colour", "undo", "restore", "foreign_put"}, owner
    front_calls = [ast.unparse(c) for c in ast.walk(tree) if isinstance(c, ast.Call)
                   and isinstance(c.func, ast.Name) and c.func.id == "front"]
    assert front_calls and all("/api/write/" in c for c in front_calls), front_calls
    assert "c = g._Front()" in ast.unparse(fns["front"])
    fp = ast.unparse(fns["foreign_put"])
    puts = [ast.unparse(c) for c in ast.walk(fns["foreign_put"]) if isinstance(c, ast.Call)
            and isinstance(c.func, ast.Attribute) and c.func.attr == "request"]
    assert len(puts) == 1 and "'PUT'" in puts[0] and "f'/api/{k}/lights/{g.LIGHT}/state'" in puts[0], puts
    assert "k = CANARY_KEY.read_text().strip()" in fp
    assert "canary.key" in src


def test_self_clients_post_only_to_hue_bridge_ui_write_on_its_own_listener() -> None:
    """Every mutating site of a SELF_CLIENTS file is inside its one named function, whose only POST is
    `/api/write/...` and whose connection is built from `settings.listen` (Hue Bridge UI itself), never a bridge."""
    for rel, fn_name in SELF_CLIENTS.items():
        src = (REPO / rel).read_text(encoding="utf-8")
        tree = ast.parse(src)
        (fn,) = [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == fn_name]
        sites = _mutating_sites(src)
        assert sites and all(fn.lineno <= ln <= (fn.end_lineno or fn.lineno) for ln in sites), (rel, sites)
        posts = [ast.unparse(c) for c in ast.walk(fn) if isinstance(c, ast.Call)
                 and any(isinstance(a, ast.Constant) and a.value in VERB_STRINGS for a in c.args)]
        assert posts and all(c.startswith("call('POST', f'/api/write/") for c in posts), posts
        body = ast.unparse(fn)
        assert "ln = settings.listen" in body and "/api/" + "{" not in body and "lights/" not in body


def test_proxy_only_forwards_the_incoming_method_and_path() -> None:
    calls = _puts_and_friends("tests/harness/recording_proxy.py")
    assert sorted(c.split("(")[0] for c in calls) == ["self._up.delete", "self._up.post", "self._up.put"]
    for c in calls:  # each forwards the request URL it was given, never a path of its own
        assert "(url," in c.replace(" ", ""), c


def test_canary_planter_mutates_only_what_it_created() -> None:
    src = (REPO / "tests/harness/canary.py").read_text(encoding="utf-8")
    assert "self._mine(cls, rid)" in src.split("def mutate")[1].split("def ")[0]
    assert "self._mine(cls, rid)" in src.split("def delete")[1].split("def ")[0]
    assert "canary" in src and "hue_bridge_ui#canary" in src


def test_mutating_session_is_writer_only() -> None:
    """The mutating session class lives in writer/ and refuses construction from anywhere else."""
    import hue_bridge_ui.writer.session as s
    assert s.__file__.endswith("hue_bridge_ui/writer/session.py")
    for p in sorted(REPO.rglob("*.py")):
        rel = p.relative_to(REPO).as_posix()
        if rel.startswith((".venv/", "tests/fixtures/")) or rel.startswith("hue_bridge_ui/writer/"):
            continue
        text = p.read_text(encoding="utf-8")
        assert "MutatingSession(" not in text or rel in {"tests/writer/test_negatives.py",
                                                         "tests/test_exemptions.py"}, rel


def test_app_clients_post_only_to_hue_bridge_ui_write_routes() -> None:
    for rel in APP_CLIENTS:
        tree = ast.parse((REPO / rel).read_text(encoding="utf-8"))
        posts = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                 and n.func.attr in MUTATING]
        assert posts, rel
        text = (REPO / rel).read_text(encoding="utf-8")
        assert "TestClient(app" in text or "from tests.web.test_programmer import _pc, _web" in text, rel
        for n in posts:
            assert isinstance(n.func, ast.Attribute)
            assert ast.unparse(n.func.value) == "c" and ast.unparse(n.args[0]) == "url", ast.unparse(n)
        assert 'url = f"/api/write/' in (REPO / rel).read_text(encoding="utf-8")


def test_effects_ui_clients_never_send_bridge_mutations() -> None:
    expected = {
        "tests/stream/test_effects_web_runtime.py": [
            "'/api/write/effects/run'", "f'/api/write/effects/{oid}/stop'"],
        "tests/harness/effects_ui_driver.py": ["'/__ui/observe'", "'/__ui/observe'"],
    }
    assert EFFECTS_UI_CLIENTS == set(expected)
    for rel, paths in expected.items():
        src = (REPO / rel).read_text(encoding="utf-8")
        tree = ast.parse(src)
        calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                 and n.func.attr in MUTATING]
        assert {n.lineno for n in calls} == set(_mutating_sites(src)), rel
        assert sorted(ast.unparse(n.args[0]) for n in calls) == sorted(paths), rel
        assert all(ast.unparse(n.func) == "client.post" for n in calls), rel
        if rel.startswith("tests/stream/"):
            assert "with TestClient(build_app(rt)," in src
        else:
            assert 'httpx.Client(verify=False, base_url=f"https://127.0.0.1:{local}"' in src
            assert 'f"127.0.0.1:{local}:127.0.0.1:{port}"' in src


def test_engine_clients_never_open_a_socket() -> None:
    """The engine tests' verbs reach the engine in-process; none imports an HTTP client."""
    for rel in ENGINE_CLIENTS:
        tree = ast.parse((REPO / rel).read_text(encoding="utf-8"))
        mods = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names} | \
            {n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
        assert not mods & {"httpx", "requests", "urllib.request", "http.client", "socket"}, (rel, mods)


def test_engine_cli_is_host_side_only() -> None:
    """`hue_bridge_ui/engine/cli.py` mutates only through request files in the engine's state dir: no HTTP verb, no
    network module, no Hue key path."""
    src = (REPO / "hue_bridge_ui/engine/cli.py").read_text(encoding="utf-8")
    assert _mutating_sites(src) == []
    tree = ast.parse(src)
    mods = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names} | \
        {n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
    assert not mods & {"httpx", "requests", "socket", "urllib.request", "hue_bridge_ui.bridge", "hue_bridge_ui.writer"}, mods
    assert 'state / "requests"' in src


def test_mqtt_floor_imports_no_http_client() -> None:
    for rel in MQTT_FLOOR:
        tree = ast.parse((REPO / rel).read_text(encoding="utf-8"))
        mods = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names} | \
            {n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
        assert not mods & {"httpx", "requests", "urllib.request", "http.client", "hue_bridge_ui.bridge", "hue_bridge_ui.writer"}, mods
