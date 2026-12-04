"""The recording proxy applies the writer's ID_POISONED identity waiver (seen in a live run): the
bridge handed a fresh install an id that foreign rules still name, the writer DELETEd it at once (correct), and the
proxy logged that DELETE `reverse_ref_rules/9` (unexplained). One predicate (`writer.poison_waived`) serves both.
The waiver is identity-scoped: a resource this run did not create, or a referrer not recorded before the create,
or one replaced under the same id, is still refused."""

from __future__ import annotations

import pytest

from hue_bridge_ui.backend import CompileError, Reason
from hue_bridge_ui.core.address import Address, Class, Resource, canonical
from tests._fixtures import DEV_BRIDGE
from hue_bridge_ui.writer.writer import referrer_identity
from tests.compiler.test_install import R, _cycle, _plan, _sw, r  # noqa: F401  (r is the fixture)
from tests.web.test_poisoned_referrer_journal import _dead_foreign


def _next(r: R, cls: str) -> str:
    return str(max((int(i) for i in r.rb.dump[cls] if str(i).isdigit()), default=0) + 1)


def test_install_handed_a_poisoned_id_deletes_it_as_id_poisoned_with_nothing_unexplained(r: R) -> None:  # noqa: F811
    sw = _sw(r)
    nxt = _next(r, "sensors")  # the id the bridge hands the install's first create (fake allocates max+1)
    rid = _next(r, "rules")
    r.rb.dump["rules"][rid] = _dead_foreign(nxt)
    before = dict(r.rb.dump["rules"][rid])
    with pytest.raises(CompileError) as e:
        r.be.install(_plan(r, _cycle(sw)))
    assert e.value.reason is Reason.ID_POISONED, e.value
    assert nxt not in r.rb.dump["sensors"] and r.ours_on_bridge() == []
    assert r.rb.dump["rules"][rid] == before
    dels = [ln for ln in r.px.lines if ln.method == "DELETE" and ln.addr == f"/sensors/{nxt}"]
    assert len(dels) == 1 and dels[0].permitted and dels[0].reason == "id_poisoned", dels
    assert '"reason": "id_poisoned"' in r.px.log_path.read_text()  # journaled as such
    assert r.px.unexplained() == [], r.px.unexplained()


def test_the_proxy_waiver_is_identity_scoped(r: R) -> None:  # noqa: F811
    sw = _sw(r)
    r.be.install(_plan(r, _cycle(sw)))
    mem = next(i for i, b in r.rb.dump["sensors"].items()
               if b.get("type") == "CLIPGenericStatus" and (DEV_BRIDGE, Class.sensors, i) in r.px.index.by)
    addr = Address(Class.sensors, mem)
    assert (DEV_BRIDGE, Class.sensors, mem) not in r.px.index.poisoned  # nothing named it before our create

    # (a) we created it, but the foreign referrer appeared AFTER the create: not waived
    rid = _next(r, "rules")
    r.rb.dump["rules"][rid] = _dead_foreign(mem)
    ok, why = r.px.permit_delete(addr)
    assert not ok and why == f"reverse_ref_rules/{rid}", why

    # (b) recorded at create time, but the rule under that id was replaced since: not waived
    rec = {canonical(Address(Class.rules, rid)): referrer_identity(Resource(Class.rules, rid,
                                                                            _dead_foreign(mem, "earlier rule")))}
    r.px.index.poisoned[(DEV_BRIDGE, Class.sensors, mem)] = rec
    ok, why = r.px.permit_delete(addr)
    assert not ok and why == f"reverse_ref_rules/{rid}", why

    # (c) the same rule as recorded: waived (the shape of the live run-2 DELETE)
    r.px.index.poisoned[(DEV_BRIDGE, Class.sensors, mem)] = {
        canonical(Address(Class.rules, rid)): referrer_identity(r.px._view()[(Class.rules, rid)])}
    assert r.px.permit_delete(addr) == (True, "id_poisoned")

    # (d) a resource this run did NOT create, named by a foreign rule, with a waiver map planted for it: refused
    foreign = r.rb.add_sensor({"name": "other app flag", "type": "CLIPGenericStatus", "uniqueid": "o-1",
                               "modelid": "x", "swversion": "1", "manufacturername": "x", "state": {"status": 0}})
    frid = _next(r, "rules")
    r.rb.dump["rules"][frid] = _dead_foreign(foreign)
    r.px.index.poisoned[(DEV_BRIDGE, Class.sensors, foreign)] = {
        canonical(Address(Class.rules, frid)): referrer_identity(r.px._view()[(Class.rules, frid)])}
    ok, why = r.px.permit_delete(Address(Class.sensors, foreign))
    assert not ok and why != "id_poisoned", why


def test_a_reused_id_does_not_inherit_the_previous_allocations_waiver(r: R) -> None:  # noqa: F811
    """Sensor N is created while foreign rule F names it (poisoned); N is deleted outside the
    proxy and F retargeted; the bridge hands N to a new create (no referrer now); F's original body comes back. The
    new allocation's DELETE must not be waived by the old allocation's map."""
    from hue_bridge_ui.core.receipts import OpKind
    from hue_bridge_ui.writer.writer import Op, Plan

    def mem(u: str) -> dict:
        return {"name": "m", "type": "CLIPGenericStatus", "modelid": "HUE_BRIDGE_UI", "swversion": "1.0",
                "uniqueid": u, "manufacturername": "hue_bridge_ui", "state": {"status": 0}}

    nxt = _next(r, "sensors")
    rid = _next(r, "rules")
    r.rb.dump["rules"][rid] = _dead_foreign(nxt)
    original = dict(r.rb.dump["rules"][rid])
    r.w.execute(Plan(DEV_BRIDGE, "a", (Op(OpKind.create, Address(Class.sensors, "$ref:m"), mem("pw-a")),)),
                principal="ace")
    assert nxt in r.rb.dump["sensors"] and (DEV_BRIDGE, Class.sensors, nxt) in r.px.index.poisoned
    del r.rb.dump["sensors"][nxt]  # deleted outside the proxy
    r.rb.dump["rules"][rid] = _dead_foreign("1")  # F retargeted elsewhere
    r.w.execute(Plan(DEV_BRIDGE, "b", (Op(OpKind.create, Address(Class.sensors, "$ref:m"), mem("pw-b")),)),
                principal="ace")
    assert nxt in r.rb.dump["sensors"], "the bridge must reuse the id"
    r.rb.dump["rules"][rid] = original  # F names it again, AFTER the new create
    ok, why = r.px.permit_delete(Address(Class.sensors, nxt))
    assert not ok and why == f"reverse_ref_rules/{rid}", why
