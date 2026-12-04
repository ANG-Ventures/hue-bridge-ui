"""Golden runner for the compiler: offline on `RuleBridge`,
live on the dev bridge (`--mode acceptance`). One code path for both tiers:

    install (BridgeWriter, through the recording proxy live) -> fire via the CLIP stand-in ->
    read back -> compare with the golden's `expect` -> uninstall (revert) -> restore light 8

A golden file (`goldens/NN_name.json`):

    name, shape, mirrors           one line each (the handback's golden list)
    standins: {sym: type | {type, modelid}}   CLIP sensors the harness plants as the button/sensor
                                    (`modelid` makes it stand in for one device model: the Hue Tap)
                                    (canary key live: foreign to Hue Bridge UI, never a real switch)
    scenes: {sym: lightstate}       scenes of OURS created for the run (light 8), reverted after
    light: {...}                    light 8 state set before the fire (DirectControl)
    source: Automation JSON         `$sw` / `$scene:a` / `$T(+600)` / `$DAY(+0)` placeholders
    fire: [ {set: sym, state}, {wait: s}, {light: {...}} ]
    expect: {light: {k: v | {gt|lt: n}}, virtual: {name: v}, sensor_on: {name: bool}}
    compiled: {sensors: [...], rules: [...]}   frozen compiler output (placeholders restored)

Placeholders resolve against the bridge clock: offline the sim clock (Sat 2026-10-31 12:00),
live the bridge's `config.localtime` read right before the compile.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

from hue_bridge_ui.backend import CompiledPlan
from hue_bridge_ui.backend.hue_v1_rules import HueV1RulesBackend
from hue_bridge_ui.core.address import REF_PREFIX, Address, Class
from hue_bridge_ui.core.receipts import OpKind, OpOutcome, Receipt
from hue_bridge_ui.model.automation import from_json
from hue_bridge_ui.writer.writer import BridgeWriter, Op, Plan, drift_signature, light_signature, restore_state

GOLDENS = Path(__file__).parent / "goldens"
# session results shared by conftest hooks and the test files (one module object; see tests/e2e/rig.py)
RESULTS: dict[str, Any] = {}
LIGHT, GROUP = "8", "82"
GOLDEN_COUNT = 31  # the live session verdict requires every one of them to run and pass
_DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_T = re.compile(r"\$T\(([+-]\d+)\)")
_DAY = re.compile(r"\$DAY\(([+-]\d+)\)")
_DATE = re.compile(r"\$DATE\(([+-]\d+)\)")  # bridge-local YYYY-MM-DDTHH:MM:SS (a clock trigger's `On`)
_SCHED_TOKEN = re.compile(r"/api/key:sched@[0-9a-f]{8}/")


def load_goldens(root: Path = GOLDENS) -> list[dict[str, Any]]:
    """`root`: the v0.1 set (31) by default; the v0.2 clock goldens 32-38 live in `tests/schedules/goldens/`."""
    out = []
    for p in sorted(root.glob("*.json")):
        g = json.loads(p.read_text(encoding="utf-8"))
        g["_file"] = p.name
        out.append(g)
    return out


def bridge_now(localtime: str) -> datetime:
    return datetime.strptime(localtime, "%Y-%m-%dT%H:%M:%S")


def resolve(obj: Any, ids: Mapping[str, str], now: datetime) -> Any:
    """Substitute `$sym` stand-in ids, `$scene:x` scene ids, `$T(±s)` clock and `$DAY(±n)`."""
    text = json.dumps(obj)
    text = _T.sub(lambda m: (now + timedelta(seconds=int(m.group(1)))).strftime("%H:%M:%S"), text)
    text = _DAY.sub(lambda m: _DAYS[(now.weekday() + int(m.group(1))) % 7], text)
    text = _DATE.sub(lambda m: (now + timedelta(seconds=int(m.group(1)))).strftime("%Y-%m-%dT%H:%M:%S"), text)
    for k in sorted(ids, key=len, reverse=True):
        text = text.replace(f'"${k}"', json.dumps(ids[k]))
    return json.loads(text)


def unresolve_plan(plan: CompiledPlan, ids: Mapping[str, str]) -> dict[str, Any]:
    """Compiled output with stand-in/scene ids put back to their `$sym` placeholders."""
    rev = {v: k for k, v in ids.items()}

    def fix(o: Any) -> Any:
        if isinstance(o, str):
            m = re.match(r"^/(sensors|scenes)/([^/]+)(/.*)?$", o)
            if m and m.group(2) in rev:
                return f"/{m.group(1)}/${rev[m.group(2)]}{m.group(3) or ''}"
            return o
        if isinstance(o, list):
            return [fix(x) for x in o]
        if isinstance(o, dict):
            return {k: (f"${rev[v]}" if k == "scene" and v in rev else fix(v)) for k, v in o.items()}
        return o

    sensors = [{"sym": o.addr.id.removeprefix(REF_PREFIX), **{k: v for k, v in o.body.items() if k != "uniqueid"}}
               for o in plan.sensors]
    rules = [{"sym": o.addr.id.removeprefix(REF_PREFIX), "conditions": o.body["conditions"],
              "actions": o.body["actions"]} for o in plan.rules]
    frozen: dict[str, Any] = {"sensors": sensors, "rules": rules}
    if plan.schedules:  # v0.2 clock goldens only (the v0.1 blocks carry no key)
        frozen["schedules"] = [{"sym": o.addr.id.removeprefix(REF_PREFIX),
                                **json.loads(_SCHED_TOKEN.sub("/api/key:sched@<gen>/", json.dumps(dict(o.body))))}
                               for o in plan.schedules]
    out: dict[str, Any] = fix(frozen)
    return out


def _matches(want: Any, got: Any) -> bool:
    if isinstance(want, Mapping):
        if "gt" in want and not (isinstance(got, (int, float)) and got > want["gt"]):
            return False
        if "lt" in want and not (isinstance(got, (int, float)) and got < want["lt"]):
            return False
        return bool(set(want) <= {"gt", "lt"})
    if isinstance(want, list) and isinstance(got, list):
        return len(want) == len(got) and all(abs(float(a) - float(b)) <= 5e-4 for a, b in zip(want, got, strict=True))
    return bool(want == got)


class Stage(Protocol):
    """What the runner needs from a tier: plant stand-ins, fire them, read state, sleep."""

    bridge_id: str
    w: BridgeWriter

    def begin(self) -> None: ...

    def plant(self, sym: str, stype: str, modelid: str | None = None) -> str: ...

    def fire(self, sid: str, state: Mapping[str, Any]) -> None: ...

    def sleep(self, s: float) -> None: ...

    def now(self) -> datetime: ...

    def cleanup(self) -> list[str]: ...


@dataclass
class Result:
    golden: str
    ok: bool
    mismatches: list[str] = field(default_factory=list)
    install_s: float = 0.0
    fire_to_effect_s: float | None = None  # first fire -> expected state seen (includes scripted waits)
    # last stimulus -> expected state first read back, minus the golden's designed delay (`delay_s`:
    # a countdown, the 1 s hold threshold): the bridge's own reaction time
    last_fire_to_effect_s: float | None = None
    total_s: float = 0.0
    rules: int = 0
    sensors: int = 0
    receipt: str = ""
    uninstall_receipt: str = ""
    compiled_ok: bool = True
    error: str = ""
    # live only: every light-8 readback `{t, on, bri}` (t = s since the golden began),
    # each stimulus `{t, event}`, and the installed rules' `lasttriggered`/`timestriggered` at the end
    timeline: list[dict[str, Any]] = field(default_factory=list)

    def line(self) -> str:
        lat = "n/a" if self.last_fire_to_effect_s is None else f"{self.last_fire_to_effect_s:.2f}s"
        return (f"{'PASS' if self.ok else 'FAIL'} {self.golden:34} rules={self.rules:<2} sensors={self.sensors} "
                f"install={self.install_s:.2f}s effect={lat} "
                f"sequence={'n/a' if self.fire_to_effect_s is None else f'{self.fire_to_effect_s:.2f}s'} "
                f"total={self.total_s:.1f}s "
                f"{self.receipt}->{self.uninstall_receipt} {'; '.join(self.mismatches)}{self.error}")


def _light(w: BridgeWriter) -> dict[str, Any]:
    return dict(w.reader.get_class(f"lights/{LIGHT}")["state"])


def _set_light(w: BridgeWriter, state: Mapping[str, Any]) -> Receipt:
    # a stimulus: the installed program may react to it before the readback (golden 29 turns the
    # room on and its rule sets ct), so a lost_race here is the program working, not a failed write
    return w.execute(Plan(w.bridge_id, "golden:light", (Op(OpKind.modify, Address(Class.lights, LIGHT, ("state",)),
                                                          dict(state), expect_tag=None),)), principal="ace",
                     allow=frozenset({OpOutcome.lost_race}))


def _virtuals(w: BridgeWriter, receipt: Receipt, plan: CompiledPlan) -> dict[str, dict[str, Any]]:
    """`{sym: live sensor body}` for the plan's memory sensors."""
    out: dict[str, dict[str, Any]] = {}
    created = [o for o in receipt.ops if o.kind is OpKind.create and o.addr.cls is Class.sensors]
    for o, p in zip(created, plan.sensors, strict=True):
        out[p.addr.id.removeprefix(REF_PREFIX)] = dict(w.reader.get_class(f"sensors/{o.addr.id}"))
    return out


def check_expect(expect: Mapping[str, Any], light: Mapping[str, Any],
                 virt: Mapping[str, Mapping[str, Any]]) -> list[str]:
    bad: list[str] = []
    for k, v in (expect.get("light") or {}).items():
        if not _matches(v, light.get(k)):
            bad.append(f"light.{k}: want {v} got {light.get(k)}")
    for name, v in (expect.get("virtual") or {}).items():
        st = (virt.get(name) or {}).get("state") or {}
        got = st.get("flag", st.get("status"))
        if got != v:
            bad.append(f"@{name}: want {v} got {got}")
    for name, v in (expect.get("sensor_on") or {}).items():
        got = ((virt.get(name) or {}).get("config") or {}).get("on")
        if got != v:
            bad.append(f"@{name}.config.on: want {v} got {got}")
    return bad


def _effect_probe(expect: Mapping[str, Any]) -> Callable[[Mapping[str, Any]], bool] | None:
    want = expect.get("light") or {}
    if not want or expect.get("unchanged"):
        return None
    return lambda st: all(_matches(v, st.get(k)) for k, v in want.items())


# goldens whose window / weekday is resolved from the bridge clock: across midnight the window wraps and the day
# turns mid-run (seen live, 2026-11-01 00:03), so they do not start within this many minutes of it
CLOCK_GOLDENS = ("15_", "16_", "17_")
MIDNIGHT_GUARD_MIN = 15


def midnight_hazard(golden_file: str, now: datetime, minutes: int = MIDNIGHT_GUARD_MIN) -> str | None:
    """Why a clock golden must not start at bridge time `now`, or None."""
    if not golden_file.startswith(CLOCK_GOLDENS):
        return None
    since = now.hour * 60 + now.minute + now.second / 60
    if since < minutes or since > 24 * 60 - minutes:
        return (f"refused: {golden_file} resolves its window from the bridge clock, which reads "
                f"{now:%H:%M:%S}, within {minutes} min of midnight; rerun after 00:{minutes:02d}")
    return None


def run_golden(stage: Stage, backend: HueV1RulesBackend, g: Mapping[str, Any], *, live: bool,
               on_compiled: Callable[[CompiledPlan, dict[str, str]], None] | None = None,
               on_installed: Callable[[Receipt], None] | None = None) -> Result:
    """`on_installed(receipt)`: called right after the install, before the fire (the 4B bundle readback). An
    exception it raises fails the golden like any other; uninstall and cleanup still run."""
    w = stage.w
    t_start = time.monotonic()
    res = Result(g["_file"].removesuffix(".json"), False)
    hazard = midnight_hazard(g["_file"], stage.now())
    if hazard is not None:  # before stage.begin(): a refused golden writes nothing
        res.error = hazard
        return res
    ids: dict[str, str] = {}
    scene_receipts: list[Receipt] = []
    install: Receipt | None = None
    try:
        stage.begin()
        for sym, spec in (g.get("standins") or {}).items():
            if isinstance(spec, Mapping):
                ids[sym] = stage.plant(sym, str(spec["type"]), spec.get("modelid"))
            else:
                ids[sym] = stage.plant(sym, spec)
        for sym, ls in (g.get("scenes") or {}).items():
            r = w.execute(Plan(w.bridge_id, f"golden:scene:{sym}", (Op(OpKind.create, Address(Class.scenes, "$ref:s"), {
                "name": f"golden {sym}", "lights": [LIGHT], "type": "LightScene", "recycle": False,
                "lightstates": {LIGHT: ls}}),)), principal="ace")
            scene_receipts.append(r)
            ids[f"scene:{sym}"] = r.ops[0].addr.id
        if g.get("light"):
            _set_light(w, g["light"])
        view = backend.view(stage.bridge_id)
        now = bridge_now(view.localtime) if view.localtime else stage.now()
        src = from_json(resolve(g["source"], ids, now))
        plan = backend.compile(src, view)
        res.rules, res.sensors = len(plan.rules), len(plan.sensors)
        if on_compiled is not None:
            on_compiled(plan, ids)
        t0 = time.monotonic()
        install = backend.install(plan)
        res.install_s = time.monotonic() - t0
        res.receipt = install.receipt_id
        if on_installed is not None:
            on_installed(install)
        probe = _effect_probe(g.get("expect") or {})

        def look() -> dict[str, Any]:
            st = _light(w)
            if live:
                res.timeline.append({"t": round(time.monotonic() - t_start, 2), "on": st.get("on"),
                                     "bri": st.get("bri")})
            return st

        def mark(event: str) -> None:
            if live:
                res.timeline.append({"t": round(time.monotonic() - t_start, 2), "event": event})
        mark("installed")
        t_fire: float | None = None
        t_last: float | None = None
        t_hit: float | None = None

        def poll(seconds: float) -> None:
            """Sleep `seconds`, live: reading light 8 at ~10 Hz to time the effect (first match) and
            to record the readback timeline."""
            nonlocal t_hit
            end = time.monotonic() + seconds
            while True:
                if live:
                    st = look()
                    if probe is not None and t_hit is None and probe(st):
                        t_hit = time.monotonic()
                left = end - time.monotonic()
                if left <= 0:
                    return
                stage.sleep(min(0.1, left) if live else left)
                if not live:
                    return
        steps = resolve(g.get("fire") or [], ids, now)
        for k, step in enumerate(steps):
            last = not any("set" in x or "light" in x for x in steps[k + 1:])
            if "set" in step or "light" in step:
                t_hit = None  # only a match after the LAST stimulus counts
                if t_fire is None:
                    t_fire = time.monotonic()
                t_last = time.monotonic()
                mark(f"set {step['set']} {json.dumps(step['state'])}" if "set" in step else
                     f"light {json.dumps(step['light'])}")
                if "set" in step:
                    stage.fire(ids[str(step["set"])], step["state"])
                    # v1 `lastupdated` has 1 s resolution: one event per bridge second, unless a
                    # golden needs a quicker one (a press released before the 1 s hold threshold)
                    if not last:
                        stage.sleep(float(step.get("gap", 1.2)))
                else:
                    _set_light(w, step["light"])
            elif "wait" in step:
                poll(float(step["wait"]))
        settle = float((g.get("expect") or {}).get("settle", 3.0 if live else 0.0))
        deadline = time.monotonic() + settle
        light = look()
        while live and probe is not None and t_hit is None and time.monotonic() < deadline:
            if probe(light):
                t_hit = time.monotonic()
                break
            stage.sleep(0.1)
            light = look()
        if live and probe is None:
            stage.sleep(settle)
        light = look()
        if live:
            full = w.reader.full()
            res.timeline.append({"t": round(time.monotonic() - t_start, 2), "bridge_localtime":
                                 (full.get("config") or {}).get("localtime"), "rules": {
                o.addr.id: {k: (full.get("rules") or {}).get(o.addr.id, {}).get(k)
                            for k in ("lasttriggered", "timestriggered")}
                for o in install.ops if o.kind is OpKind.create and o.addr.cls is Class.rules}})
        if probe is not None and probe(light) and t_last is not None:
            hit = t_hit if t_hit is not None else time.monotonic()
            res.fire_to_effect_s = hit - (t_fire or t_last)
            res.last_fire_to_effect_s = hit - t_last - float((g.get("expect") or {}).get("delay_s", 0))
        res.mismatches = check_expect(g.get("expect") or {}, light, _virtuals(w, install, plan))
        res.ok = not res.mismatches
    except Exception as e:  # recorded; the golden fails, cleanup still runs
        res.error = f"{type(e).__name__}: {e}"
        res.ok = False
    finally:
        try:
            if install is not None:
                res.uninstall_receipt = backend.uninstall(install).receipt_id
            for r in reversed(scene_receipts):
                w.revert(r.receipt_id, principal="ace", force=True, confirm=f"force {r.receipt_id}")
        except Exception as e:
            res.error += f" | cleanup: {type(e).__name__}: {e}"
            res.ok = False
        errs = stage.cleanup()
        if errs:
            res.error += f" | standins: {errs}"
            res.ok = False
        res.total_s = time.monotonic() - t_start
    return res


def bundle_mismatch(w: BridgeWriter, receipt: Receipt) -> str | None:
    """The install's ONE resourcelink, read back from the bridge, links exactly the
    canonical address of every other resource the receipt created. None = exact; else what differs."""
    from hue_bridge_ui.core.address import canonical
    from hue_bridge_ui.core.bundle import bundle_problems
    made = [o for o in receipt.ops if o.kind is OpKind.create and o.outcome is OpOutcome.ok]
    links = [o for o in made if o.addr.cls is Class.resourcelinks]
    if len(links) != 1 or made[-1] is not links[0]:
        return f"want one bundle as the last create, receipt has {len(links)}"
    want = [canonical(o.addr.resource) for o in made if o is not links[0]]
    live = w.reader.get_class(f"resourcelinks/{links[0].addr.id}")
    if not isinstance(live, Mapping):
        return f"bundle /resourcelinks/{links[0].addr.id} not readable: {live!r}"
    bad = bundle_problems(live)
    if bad:
        return f"bundle shape: {bad}"
    return None if live.get("links") == want else f"bundle links {live.get('links')} != receipt set {want}"


def restore_light(w: BridgeWriter, pre: Mapping[str, Any]) -> bool:
    """Put light 8 back; True if a write was needed. Raises if the readback still differs."""
    if light_signature(_light(w)) != light_signature(pre):
        _set_light(w, restore_state(pre))
        # judged like revert pre-flight (the xy-mode derived ct moves on its own); a bulb may lag
        for _ in range(3):
            if drift_signature(_light(w)) == drift_signature(pre):
                return True
            time.sleep(0.5)
        raise RuntimeError(f"light {LIGHT} reads {drift_signature(_light(w))} after restore, want "
                           f"{drift_signature(pre)}")
    return False
