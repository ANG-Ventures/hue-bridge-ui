"""Rule trigger sampling: the dwell sampler samples each installed sequence rule's lasttriggered/timestriggered on EVERY poll, over the same
read-only TLS reader the live probe uses (fake bridge here), so a non-endpoint read comes with which rule fired when."""
from __future__ import annotations

from typing import Any

from hue_bridge_ui.core.address import Class
from hue_bridge_ui.model.effects import effect_from_json
from hue_bridge_ui.backend.hue_v1_rules.sequence import compile_sequence
from tests.compiler.seqtools import stage, switch
from tests.compiler.test_install import R, r  # noqa: F401
from tests.compiler.test_sequence_rule_replay import SPEC


class _Probe:
    """`observe` reads light 23; the fixture light is 8. Each light read advances the virtual bridge clock 1 s."""

    def __init__(self, rig: R, reader: Any, extra: dict[int, list[str]] | None = None, step: float = 1.0) -> None:
        self.rig, self.reader, self.polls, self.extra, self.step = rig, reader, 0, extra or {}, step

    def light(self, lid: str) -> dict[str, Any]:
        assert lid == "23"
        if self.step:
            self.rig.rb.advance(self.step)
        for rid in self.extra.get(self.polls, []):  # inject fires of a rule inside this poll gap
            self.rig.rb._run(rid, self.rig.rb.dump["rules"][rid])
        self.polls += 1
        return dict(self.rig.rb.dump["lights"]["8"]["state"])


def _installed(r: R) -> tuple[Any, str, list[str], Any]:
    from tests.harness.recording_proxy import make_reader
    reader = make_reader("127.0.0.1", r.w.bridge_id, r.keyfile, ca=r.pki.ca, port=r.port)
    plan = compile_sequence("r34h", "R34H", effect_from_json(SPEC), r.be.view(r.w.bridge_id))  # type: ignore[arg-type]
    receipt = r.be.install(plan)
    helper = stage(receipt)
    rules = [o.addr.id for o in receipt.ops if o.addr.cls is Class.rules]
    return reader, helper, rules, receipt


def test_sampler_samples_every_sequence_rule_trigger_per_poll(r: R) -> None:
    from tests.e2e.test_effects_bridge import observe, rule_fires, sequence_rules
    reader, helper, rules, receipt = _installed(r)
    try:
        p = _Probe(r, reader)
        assert sequence_rules(p, helper) == tuple(sorted(rules, key=int))  # type: ignore[arg-type]
        switch(r.rb.ext_set, receipt, True)
        triggers: list[dict[str, Any]] = []
        samples = observe(p, 4.0, sequence_rules(p, helper), triggers)  # type: ignore[arg-type]
        assert len(triggers) == len(samples) >= 10  # one row per light poll
        assert all(set(row) == {"t", *rules} for row in triggers)
        fires = rule_fires(triggers)
        # virtual 1 s per poll, 3 s dwell: r1, r2, r3 and the chained r0 each fire, once each per cycle
        assert {f["rule"] for f in fires} == set(rules)
        assert all(f["delta"] == 1 for f in fires), fires
        assert all(f["lasttriggered"] != "none" for f in fires)
    finally:
        switch(r.rb.ext_set, receipt, False)
        r.be.uninstall(receipt)


def test_sampler_rule_trigger_sampling_exposes_a_double_fire(r: R) -> None:
    from tests.e2e.test_effects_bridge import observe, rule_fires, sequence_rules
    reader, helper, rules, receipt = _installed(r)
    try:
        switch(r.rb.ext_set, receipt, True)
        # clock frozen: the only fires are the injected ones; rules[1] = r1 (the 180 stage) fires twice in one gap
        p = _Probe(r, reader, extra={2: [rules[1], rules[1]]}, step=0.0)
        triggers: list[dict[str, Any]] = []
        observe(p, 2.0, sequence_rules(p, helper), triggers)  # type: ignore[arg-type]
        assert len(triggers) >= 4
        assert {f["rule"] for f in rule_fires(triggers)} == {rules[1]}
        fires = [f for f in rule_fires(triggers) if f["rule"] == rules[1]]
        assert sum(f["delta"] for f in fires) == 2 and max(f["delta"] for f in fires) == 2, fires
    finally:
        switch(r.rb.ext_set, receipt, False)
        r.be.uninstall(receipt)


def test_sampler_without_rules_samples_light_only() -> None:
    from tests.e2e.test_effects_bridge import observe

    class P:
        reader = None

        def light(self, lid: str) -> dict[str, Any]:
            return {"bri": 60}

    assert {b for _, b in observe(P(), 0.5)} == {60}  # type: ignore[arg-type]
