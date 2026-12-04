"""The import preview is READ-ONLY.

1. Static: nothing under hue_bridge_ui/sim or hue_bridge_ui/importer imports the writer, the control layer or the web layer,
   or names `BridgeWriter`. Execution lives separately in importer/flow.py and requires an import binding.
2. Dynamic: the whole preview (read -> discover every cluster -> propose each, simulator diff included) against
   the Middle baseline served over TLS by a writable fake records 0 mutating requests.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from hue_bridge_ui.backend import BridgeView
from hue_bridge_ui.bridge.client import ReadOnlyBridgeClient
from hue_bridge_ui.core.address import Address, Class, Resource
from hue_bridge_ui.core.receipts import OpKind
from hue_bridge_ui.importer.cluster import ImportCapacity, clusters, propose
from hue_bridge_ui.importer.decompile import ImportUnsupported
from tests._fixtures import DEV_BRIDGE
from hue_bridge_ui.writer.writer import Op
from tests._fixtures import REPO
from tests.conftest import raw_dump
from tests.fakebridge import PKI, FakeBridge, serve, synthetic_key

_PREVIEW = ("hue_bridge_ui/sim",)
_PREVIEW_FILES = ("hue_bridge_ui/importer/__init__.py", "hue_bridge_ui/importer/cluster.py", "hue_bridge_ui/importer/decompile.py",
                  "hue_bridge_ui/importer/ratchet.py")
_FORBIDDEN = ("hue_bridge_ui.writer", "hue_bridge_ui.control", "hue_bridge_ui.web", "hue_bridge_ui.engine")


def _sources() -> list[Path]:
    out = [p for d in _PREVIEW for p in sorted((REPO / d).rglob("*.py"))] + [REPO / p for p in _PREVIEW_FILES]
    assert out, "no preview sources found"
    return out


@pytest.mark.parametrize("path", _sources(), ids=lambda p: str(p.relative_to(REPO)))
def test_no_write_path_in_the_preview(path: Path) -> None:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        mods: list[str] = []
        if isinstance(node, ast.Import):
            mods = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom) and node.module:
            mods = [node.module]
        for m in mods:
            assert not m.startswith(_FORBIDDEN), f"{path.name} imports {m}"
        if isinstance(node, ast.Name | ast.Attribute):
            name = node.id if isinstance(node, ast.Name) else node.attr
            assert name != "BridgeWriter", f"{path.name}:{node.lineno} names BridgeWriter"


def test_writer_adopt_requires_import_binding() -> None:
    with pytest.raises(TypeError, match="import_id is required"):
        Op(OpKind.adopt, Address(Class.rules, "5"), {"status": "disabled"}, expect_tag=None)


def test_preview_sends_zero_mutating_requests(tmp_path: Path, pki_dir: PKI) -> None:
    ours, foreign = synthetic_key(), synthetic_key()
    dump, _ = raw_dump("192.0.2.201", ours, foreign)
    fb = FakeBridge(dump, ours, writable=True)  # writable: a stray PUT/POST/DELETE would land, not 405
    kf = tmp_path / "web.key"
    kf.write_text(ours + "\n")
    with serve(fb, pki_dir.leaf_cert, pki_dir.leaf_key) as port:
        c = ReadOnlyBridgeClient("127.0.0.1", DEV_BRIDGE, kf, ca_path=pki_dir.ca, port=port)
        try:
            full = c.full()
            caps = c.capabilities()
        finally:
            c.close()
    res = {(cls, str(i)): Resource(cls, str(i), b) for cls in (Class.lights, Class.groups, Class.scenes, Class.rules,
                                                                Class.schedules, Class.sensors, Class.resourcelinks)
           for i, b in (full.get(cls.value) or {}).items()}
    res[(Class.config, "")] = Resource(Class.config, "", dict(full["config"]))
    view = BridgeView(DEV_BRIDGE, res, caps, frozenset({"key:web"}))
    found = clusters(view)
    outcomes: dict[str, str] = {}
    for cl in found:
        try:
            p = propose(view, cl, reserve=0)  # default owner set: iConnectHue#iPhone
            outcomes[cl.name] = f"diffed={p.diffed} {len(cl.rules)}->{len(p.plan.rules)}"
        except (ImportUnsupported, ImportCapacity) as e:
            outcomes[cl.name] = f"refused: {e}"
    assert len(found) == 4, outcomes
    assert all(v.startswith("refused:") for v in outcomes.values()), outcomes
    # Also exercise success rather than merely proving every live baseline refuses.
    from tests.importer.test_importer import _tiny, _rule, _ON
    closed = _tiny({"1": _rule(_ON)}, ["/rules/1", "/sensors/10"])
    assert propose(closed, clusters(closed)[0], reserve=0).diffed
    mutating = [cl for cl in fb.calls if cl[0] != "GET"]
    assert mutating == [] and fb.writes == [] and fb.v2_writes == [], mutating

