"""The public tree carries no private references: work-tracker ids, spec and decision codes, review ids, people,
host paths, password-manager paths, fleet host names, other `.ace` hosts or private LAN addresses.

What is scanned is what the public cut ships. In the public tree that is every file; in the private repository it is
the paths `tools/public_cut/ship.txt` selects (plus the overlay). Both trees leave out `NOT_SCANNED` below. A hit is
reported as file, line and rule name, never the matched text. The cut runs this file as its `clean` gate.
"""

from __future__ import annotations

import hashlib
import importlib.util
import os
import re
import subprocess
from pathlib import Path
from types import ModuleType

import pytest

REPO = Path(__file__).resolve().parents[2]
CUT = REPO / "tools" / "public_cut"
SELF = Path(__file__).resolve().relative_to(REPO).as_posix()
PRIVATE = (CUT / "ship.txt").is_file()

# Shipped paths this lint does not read, in both trees. tests/fixtures/ holds generated bridge dumps of an invented
# house (captured shapes, then every value re-keyed): bridge-written text such as rule names reads like a code here
# (`D3`, `B2`), and editing a dump by hand would break what it was generated from. The cut's deny gate still scans
# every shipped fixture byte for private values, and the private repository's house check (tests/private/) proves
# no fixture holds a real house value.
NOT_SCANNED: tuple[str, ...] = ("tests/fixtures/",)

# (name, regex): forms, not values. No `.ace` host is allowed (the product's old name was one). The two
# addresses 192.168.0.20 and .50 are the documentation examples the README and compose.example.yaml use for "your bridge"
# and "this machine".
RULES: tuple[tuple[str, re.Pattern[str]], ...] = tuple((n, re.compile(p)) for n, p in (
    ("card-id", r"\bt_[0-9a-f]{8}\b"),
    ("spec-name", r"\b(?:PRD|CORE)\b"),
    ("decision-code", r"\b(?:[ER]-)?D-?(?:[A-Z]{1,2}-?)?\d{1,2}[a-z]?\b"),
    # (not the bridge's own v1 time syntax: a recurrence `R03/PT..` or `R1/PT..`, a random window `A00:00:30`)
    ("item-code", r"\b(?!R\d{1,2}/P|A\d\d:\d\d)(?:[ICRQEAPUS]|B-?)\d{1,2}[a-z]?\b"),
    ("section-sign", r"§"),
    ("review-bot", r"\bPrism\b"),
    ("discord-id", r"(?<![\w.:/-])\d{17,20}(?![\w.:/-])"),
    ("host-path", r"(?<![\w.])/(?:home|Users|Volumes)/\w"),
    ("private-doc", r"\bdocs/(?:evidence|specs|reviews|spikes|b1)\b"),
    ("ace-host", r"\b[a-z0-9][a-z0-9-]*(?:\.[a-z0-9-]+)*\.ace\b(?![\w-])"),
    ("lan-address", r"\b192\.168\.(?!0\.(?:20|50)\b)"),
    ("tailnet-address", r"\b100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3}\b"),
    # a device named by the last part of its LAN address ("measured on .NNN", "# .NNN's ...")
    ("address-suffix", r"(?<=[A-Za-z] )\.\d{2,3}\b(?!\.\d)|(?<=\()\.\d{2,3}(?= \d)|(?<=# )\.\d{2,3}\b(?!\.\d)"),
    # a live or probe run named by its hex id
    # ("run <hex>", "Live <hex>:", "<hex> rep N", "(<hex>, ...)"; not a uuid part, not a code identifier)
    ("run-id", r"\b(?i:run\s+(?:id\s+)?|live\s+)(?=[0-9a-f]*[a-f])(?=[0-9a-f]*\d)[0-9a-f]{6,12}\b"
               r"|(?<![-\w])(?=[0-9a-f]*[a-f])(?=[0-9a-f]*\d)[0-9a-f]{8}(?![-\w])"
               r"(?=:|,|\)|\s+(?:\w+\s+){0,3}rep\s+\d)"),
    # a review round of the private history ("pre-rN", "before rN", "at rN")
    ("round-mark", r"\bpre-r\d+\b|\b(?:before|since|after|at|until|from)\s+r\d{1,3}\b"
                   r"|\br\d{1,3}(?:\s+\d[a-z]\b|\s+(?:runs?|live|ruling)\b)|(?<=# )r\d{1,3}:"
                   r"|\bpredates\s+r\d+\b"),
    # a private pull request or issue ("repo#N", "on #N")
    ("private-pr", r"\b[a-z][a-z0-9_.-]*#\d+\b|\b(?:on|in|PR|see)\s+#\d+\b|(?<=\()#\d{1,4}(?=[,)])"
                   r"|\b[Rr]uling\s+(?:#\d+|r-?\w+|hue\d+)|(?<![\w&])#\d{1,4}\s+round\s+\d"),
    # a review finding key standing alone (12 hex, letters and digits; 12 digits; `f-` + 16 hex; not part of a
    # longer id)
    ("review-key", r"(?<![-\w/.:\"'])(?=[0-9a-f]*[a-f])(?=[0-9a-f]*\d)[0-9a-f]{12}(?![-\w\"'])"
                   r"|(?<![-\w/.:])\d{12}(?![-\w])|\bf-[0-9a-f]{16}\b"),
    # spec labels: release criteria (RC-n), spec tests (Tn; not a v1 time `Thh:mm`, not a shell variable `$Tn`/`Tn=`),
    # phases ("Phase 2", "Phase 4.0", "Phase 3b", "phase 3a"; not a numeric "phase 0.625" or "per-phase 15 s"),
    # four-letter review labels ("XXXX-9"; not a standard such as SHA-256 or TEST-NET-2)
    ("spec-label", r"\bRC-\d+\b|(?<![$\w])T\d{1,2}\b(?![:=])|\bPhase\s*\d{1,2}(?:\.\d)?[A-Za-z]?\b(?!\.\d)"
                   r"|(?:\b|(?<=\\n))phase\s*\d{1,2}[A-Za-z]\b|(?<![\w-])[A-Z]{4}-\d{1,2}\b(?![-\w])"),
    # a private probe suite or live run cited by name ("pN-probes", "pNx live")
    ("probe-suite", r"\bp\d+[a-z]?-probes?\b|\bp\d+[a-z]?[\s-]live\b"),
    # the operator's machine fleet and its ledgers
    ("fleet", r"\b[Ff]leet\b"),
    # "prod" for the owner's deployment ("Prod reaches ...", "prod 2026-11-07: ...", "starved prod", "(prod: ..."); not
    # a code name `prod` (`prod.close()`, `prod = ...`, `f(prod, x)`, `f(prod: Type, ...)`) and not "production"
    ("prod-deployment", r"\bProd\b(?!\s*[.(\[=])|\bprod\s+\d{4}-\d\d-\d\d"
                        r"|\(prod:(?!\s*[A-Za-z_][\w.]*(?:\[[^\]]*\])?\s*[,)=|])"
                        r"|\b(?:the|in|on|from|at|starved|hit)\s+prod\b(?![.(\[=\w])"),
    # a pointer to a private pull request's text ("see PR body", "per the pull request description")
    ("pr-pointer", r"\b(?:see|per|cf\.?)\s+(?:the\s+)?(?:PR|pull[- ]request)(?:'s)?\s+(?:body|description|text)\b"
                   r"|\((?:the\s+)?PR\s+(?:body|description)\)"),
))

# Private words are matched by hash (sha256, first 16 hex), so this file, which ships, does not carry them:
# people (case as written, and two lowercase handles), fleet hosts, services and tools (lowercase, a hyphenated
# name is one word), one two-word host name, and one secret-store URL scheme. The private repository
# checks these against tools/public_cut/deny.txt (tests/private/test_public_clean_hashes.py).
# The same people in lower case (`person-lower`) are found everywhere but under PEOPLE_LOWER_SKIP: the tests use two
# of them, in lower case, as the fixture house's principal names, while product code, packaging and docs name no one.
_WORD = re.compile(r"[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*")
_SCHEME = re.compile(r"\b([A-Za-z0-9]+)://")
# a capitalised word that is not, on its own, a whole quoted value (`"class": "X"` is skipped; `"X leg PASS"` is not)
_CAPWORD = re.compile(r"\b[A-Z][a-z]+\b")


def _whole_quoted(line: str, m: re.Match[str]) -> bool:
    before, after = line[m.start() - 1:m.start()], line[m.end():m.end() + 1]
    return before in ("'", '"') and before == after
PRIVATE_WORDS: dict[str, frozenset[str]] = {
    "person": frozenset({"4f0063d4dca40aa3", "5cd51939cf68c432", "a467da82da540f56", "d7439c4d3981a069",
                         "db74c940d447e877"}),
    "person-handle": frozenset({"191df0c1b2d5167d", "412adfd326275da7"}),
    "person-lower": frozenset({"2a0b6287a0e65cff", "4135aa9dc1b842a6", "67731ff58137eb39", "7f0b629cbb9d794b",
                               "8d3aa1a6f227d714"}),
    "fleet-host": frozenset({"12f14327d1ded1ee", "2d89b732b01a00a2", "3a7c75f7a6b6dcd0", "4c836eae95310df3",
                             "7b5a41ad0e09f2ff", "8cfde6efdfc4ed5a", "97b465ebf3b51667", "9ec2483d9115e4a5",
                             "b0e58f721b4f295a", "d58fc8daf00e9bc3", "fa471afca9ecf5b7"}),
    "fleet-host-2w": frozenset({"9f893fcc020070b1"}),
    "secret-store": frozenset({"037aeaeaf4bbf26d"}),
    # the owner's machine named as a host: one capitalised word, case as written, unless it is a whole quoted value
    # on its own (a Hue room class of the same word); the ordinary lowercase word does not hit
    "machine-name": frozenset({"0aa91af2ec4c1fd7"}),
}


# shipped paths where a lower-case person name is a principal fixture, not a reference (see `person-lower`)
PEOPLE_LOWER_SKIP: tuple[str, ...] = ("tests/",)


def word_hash(word: str) -> str:
    return hashlib.sha256(word.encode()).hexdigest()[:16]


def _private_words(line: str, words: dict[str, frozenset[str]], lower_people: bool = False) -> list[str]:
    toks = _WORD.findall(line)
    found = set()
    for t in toks:
        if word_hash(t) in words["person"]:
            found.add("person")
        if lower_people and word_hash(t) in words.get("person-lower", ()):
            found.add("person")
        low = word_hash(t.lower())
        if low in words["person-handle"]:
            found.add("person")
        if low in words["fleet-host"]:
            found.add("fleet-host")
    for a, b in zip(toks, toks[1:]):
        if word_hash(f"{a} {b}".lower()) in words["fleet-host-2w"]:
            found.add("fleet-host")
    if any(word_hash(m.lower()) in words["secret-store"] for m in _SCHEME.findall(line)):
        found.add("secret-store")
    if any(word_hash(m.group()) in words.get("machine-name", ()) and not _whole_quoted(line, m)
           for m in _CAPWORD.finditer(line)):
        found.add("machine-name")
    return sorted(found)


# What a checkout, an install and a test run leave in the tree, never shipped: version control, tool caches (pytest,
# hypothesis, mypy, ruff, import-linter, which the contract tests run in the tree; bytecode), a contributor's venv, and the install's `*.egg-info`; at the root only, the
# `build/` and `dist/` a wheel or sdist build writes. The lint must pass in a tree the full suite has just run in.
_JUNK_DIRS = {".git", "__pycache__", ".mypy_cache", ".pytest_cache", ".ruff_cache", ".hypothesis",
              ".import_linter_cache", ".venv", "venv", "node_modules"}
_JUNK_ROOT_DIRS = {"build", "dist"}


def _walk(root: Path) -> list[str]:
    """Root-relative paths of every file under `root`, junk directories left out."""
    out = []
    for d, dirs, files in os.walk(root):
        top = Path(d) == root
        dirs[:] = sorted(x for x in dirs if x not in _JUNK_DIRS and not x.endswith(".egg-info")
                         and not (top and x in _JUNK_ROOT_DIRS))
        out += [(Path(d) / f).relative_to(root).as_posix() for f in files]
    return out


def scan_text(text: str, words: dict[str, frozenset[str]] = PRIVATE_WORDS, *,
              lower_people: bool = False) -> list[tuple[int, str]]:
    """(line, rule name) for every rule that matches a line; `lower_people` also finds people named in lower case."""
    out = []
    for n, line in enumerate(text.splitlines(), 1):
        out += [(n, name) for name, rx in RULES if rx.search(line)]
        out += [(n, name) for name in _private_words(line, words, lower_people)]
    return out


def _cut_lib() -> ModuleType:
    spec = importlib.util.spec_from_file_location("_public_cut_lib", CUT / "cut_lib.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def shipped() -> list[str]:
    """Repository-relative paths of the files the public tree holds (private repo: the ship.txt selection)."""
    if PRIVATE:
        lib = _cut_lib()
        rules = lib.read_rules(CUT / "ship.txt")
        tracked = subprocess.run(["git", "ls-files", "-z"], cwd=REPO, check=True, capture_output=True,
                                 text=True).stdout.split("\0")
        out = [p for p in tracked if p and (REPO / p).is_file() and lib.matches(rules, p)[0]]
        out += [(CUT / "overlay" / p).relative_to(REPO).as_posix() for p in lib.walk(CUT / "overlay")]
        return sorted(p for p in out if not p.startswith(NOT_SCANNED))
    return sorted(p for p in _walk(REPO) if not p.startswith(NOT_SCANNED))


def hits(paths: list[str], root: Path = REPO) -> list[str]:
    """`file:line: rule` for every hit; line 0 = the path itself (a directory named after an address)."""
    found = []
    for rel in paths:
        if root == REPO and rel == SELF:
            continue
        # every path segment is scanned on its own (a rule anchored on `/` cannot see a whole directory name),
        # and a segment that carries a value is printed as *** (the cut's log is public)
        segs = [(seg, {name for _, name in scan_text(seg)}) for seg in rel.split("/")]
        path_rules = sorted({name for _, names in segs for name in names} | {name for _, name in scan_text(rel)})
        shown = "/".join("***" if names else seg for seg, names in segs)
        found += [f"{shown}:0: {name}" for name in path_rules]
        try:
            text = (root / rel).read_bytes().decode("utf-8")
        except UnicodeDecodeError:
            continue  # binary: the cut's binaries gate decides what may ship
        found += [f"{shown}:{n}: {name}"
                  for n, name in scan_text(text, lower_people=not rel.startswith(PEOPLE_LOWER_SKIP))]
    return found


def test_the_shipped_files_carry_no_private_reference() -> None:
    paths = shipped()
    assert len(paths) > 100, paths  # the selection really found the tree
    found = hits(paths)
    assert not found, f"{len(found)} private references (file:line: rule):\n" + "\n".join(found[:300])


# Planted values that the cut's deny gate also refuses are assembled from parts, so this shipped file holds none.
@pytest.mark.parametrize("planted,rule", [
    ("# fixed in t_" + "0123abcd", "card-id"),
    ("see the PRD", "spec-name"),
    ("as D14 says", "decision-code"),
    ("E-D32 flag", "decision-code"),
    ("divergence (D-B13)", "decision-code"),
    ("semantics (D-DL1..4)", "decision-code"),
    ("(audit I4)", "item-code"),
    ("the physical-input rule (U" + "4)", "item-code"),
    ("as in A7", "item-code"),
    ("cached (P2)", "item-code"),
    ("(B1: two generations of one label stay distinct)", "item-code"),
    ("status PUT only (B-1c)", "item-code"),
    ("the S2 event model", "item-code"),
    ("spec §4.5", "section-sign"),
    ("(Prism 0123456789ab)", "review-bot"),
    ("msg 123456789012345678", "discord-id"),
    ("/home/someone/x", "host-path"),
    ("/Users/someone/x", "host-path"),
    ("see docs/evidence/run-1/README.md", "private-doc"),
    ("https://wiki.ace/x", "ace-host"),
    ("served as www.hue" + ".ace", "ace-host"),
    ("bridge 192." + "168.7.20", "lan-address"),
    ("peer 100." + "112.1.2", "tailnet-address"),
    ("(measured on .77, 2026-01-02)", "address-suffix"),
    ("the .42 exception", "address-suffix"),
    ("# .77's dead foreign rules", "address-suffix"),
    ("refuses (.77 01-02)", "address-suffix"),
    ("a live run 0a1b2c3d", "run-id"),
    ("live 0a1b2c3d stop-restore rep 2", "run-id"),
    ("Live 0a1b2c3d: the bridge dropped the stream", "run-id"),
    ("in 0a1b2c3d sigterm running rep 2.", "run-id"),
    ("# (0a1b2c3d rep 1: 180 held)", "run-id"),
    ("Measured in run 1 (0a1b2c3d, 2026-01-02)", "run-id"),
    ("a pre-r99 family", "round-mark"),
    ("ops journaled before r99", "round-mark"),
    ("# r99 3b: reaped", "round-mark"),
    ("Measured earlier: r5 runs left the light on", "round-mark"),
    ("(the r3 live cycle drill)", "round-mark"),
    ("an intent predates r3", "round-mark"),
    ("stops the others (somerepo#12)", "private-pr"),
    ("Prism r1 on #22", "private-pr"),
    ("the hardening (#24, #26) merged", "private-pr"),
    ("Ruling #12 item 4: restored", "private-pr"),
    ("(ruling r-review A/B)", "private-pr"),
    ("#12 round 9 invariants (red first)", "private-pr"),
    ("a dangling entry (0a1b2c3d4e5f, 9f8e7d6c5b4a)", "review-key"),
    ('"""' + "123456789012: the store commits it too", "review-key"),
    ("# ledger (f-0a1b2c3d4e5f6789)", "review-key"),
    ("keyed (RC-9)", "spec-label"),
    ("differential test (T7)", "spec-label"),
    ("written in Phase 9Z", "spec-label"),
    ("shipped in Phase 3b", "spec-label"),
    ("the Phase 4.0 probes", "spec-label"),
    ("(Phase 2)", "spec-label"),
    ("phase 3a goldens", "spec-label"),
    (r'print("\nphase 3a teardown left")', "spec-label"),
    ("This shipped in Phase 3b.", "spec-label"),
    ("written for the Phase 4.0.", "spec-label"),
    ("effects run refused (DEVO-" + "9)", "spec-label"),
    ("(measured: p9-probes x1_oneshot)", "probe-suite"),
    ("measured, p9b live", "probe-suite"),
    ("the fleet-ports ledger", "fleet"),
    ("Prod reaches each bridge through a relay", "prod-deployment"),
    ("a full re-read per minute (prod 2026-11-07: ~1 reconnect/min)", "prod-deployment"),
    ("the condition that starved prod: with the old stream", "prod-deployment"),
    ("seen in prod last week", "prod-deployment"),
    ("down the light list (prod:", "prod-deployment"),
    ("scenes (prod: a room's eight scenes)", "prod-deployment"),
    ("Measured (GET-only probes, see PR body): one hi", "pr-pointer"),
    ("and is excluded (see the PR description).", "pr-pointer"),
    ("per the pull request description", "pr-pointer"),
    ("the reasons (PR body)", "pr-pointer"),
])
def test_each_rule_catches_its_planted_form(planted: str, rule: str) -> None:
    assert (1, rule) in scan_text(planted), scan_text(planted)


_SYNTHETIC = {"person": frozenset({word_hash("Zorblax")}), "person-handle": frozenset({word_hash("qwyx")}),
              "fleet-host": frozenset({word_hash("zz-box")}), "fleet-host-2w": frozenset({word_hash("vexo zorb")}),
              "secret-store": frozenset({word_hash("vlt")}), "machine-name": frozenset({word_hash("Qorvex")})}


@pytest.mark.parametrize("planted,rule", [
    ("ask Zorblax", "person"), ("Zorblax's room", "person"), ("by QWYX", "person"), ("ssh ZZ-BOX", "fleet-host"),
    ("on the Vexo Zorb", "fleet-host"), ("vlt://vault/item", "secret-store"), ("the Qorvex leg's receipt", "machine-name"),
    ("a Qorvex-only file", "machine-name"), ("print('the Qorvex leg PASS')", "machine-name"),
    ('print("Qorvex effects UI browser leg PASS")', "machine-name"), ("'Qorvex-only'", "machine-name"),
])
def test_hashed_private_words_are_found(planted: str, rule: str) -> None:
    assert (1, rule) in scan_text(planted, _SYNTHETIC), scan_text(planted, _SYNTHETIC)


def test_a_lower_case_person_is_found_outside_the_tests_only(tmp_path: Path) -> None:
    """A person named in lower case (built from parts here) is a hit in product code and not in a test, where the
    lower-case names are the fixture house's principals; the capitalised form is a hit in both."""
    low, cap = "apo" + "llo", "Apo" + "llo"
    for rel in ("hue_bridge_ui/a.py", "tests/a.py"):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(f"x = 1  # the caller ({low})\n")
    assert hits(["hue_bridge_ui/a.py", "tests/a.py"], tmp_path) == ["hue_bridge_ui/a.py:1: person"]
    (tmp_path / "tests" / "a.py").write_text(f"x = 1  # the caller ({cap})\n")
    assert hits(["tests/a.py"], tmp_path) == ["tests/a.py:1: person"]
    assert scan_text(f"the {low} principal") == [] and scan_text(f"the {low} principal", lower_people=True)


@pytest.mark.parametrize("clean", ["zorblax in lower case", "zz-boxes", "vexo", "vlt is a word", 'a "class": "Qorvex" value',
                                   "'class': 'Qorvex'", "a qorvex in lower case", "qorvex_report(x)", "Qorvexes"])
def test_hashed_words_match_whole_words_only(clean: str) -> None:
    assert scan_text(clean, _SYNTHETIC) == [], scan_text(clean, _SYNTHETIC)


def test_the_machine_name_hash_is_live() -> None:
    """The shipped hash, not only the synthetic one: the word (built from parts here) hits as a host name and does
    not hit as a quoted room class value or in lower case."""
    w = "Stu" + "dio"
    assert (1, "machine-name") in scan_text(f"the {w} leg's receipt")
    assert (1, "machine-name") in scan_text(f'print("{w} effects UI browser leg PASS")')
    assert scan_text(f'"class": "{w}"') == [] and scan_text(f"a recording {w.lower()}") == []


@pytest.mark.parametrize("clean", [
    "served as ui.example or www.ui.example", "the README example 192.168.0.50 and 192.168.0.20", "a 3D view",
    "uuid 0123456789abcdef0123", "space.acer", "self.ace_mode", "a C# class", "# noqa: E743",
    "the owner", "the ace principal", "1.78.0", "192.0.2.201", "docs/runbooks/x.md",
    "sha256 e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
    "base = mix(c, night, .88)", "filter:brightness(.82)", "round(.18 + x)", "a 0.25 s step", "T12:00:00/T13:00:00",
    "`$ref:r2` < `$ref:r10`", "the `$ref` symbol (`m0`, `r3`)", "a run of 12 lights", "F2 and F4 end disabled",
    "color: #123456", "test_p4_probes.py", "a measured result", "suite p4_probes", "hue_bridge_ui p4 probe x", "R03/PT00:01:00",
    "R1/PT00:01:00", "W127/T07:00:00A00:00:30",
    'b"ClientHello#2"', "color:#1a1a1a", "hue_bridge_ui#canary", "var(--x, #000)", "a live feed", "live decade",
    "uuid 3a3b90c0-0000-4000-8000-000000000001",
    "`key:1a2b3c4d`", "hash = 1a2b3c4d", "a 0123abcd value", "id 0a1b2c3d-4e5f-6a7b-8c9d-0e1f2a3b4c5d",
    "path /x/0a1b2c3d4e5f/y", "rid 0a1b2c3d4e5f6a7b8c9d",
    "banned = {\"0123456789ab\"}", "assert not diverges  # r2 then r10: 30",
    "SHA-256 and AES-128", "RFC 5737 TEST-NET-2", "an EUI-64 id", "the per-phase 15 s timeout", "is phase 0.625",
    'T1="$CJ::test_x"', 'run cycle "" "" "" "$T12"', "budget = 2_000_000", "ts 1700000000000",
    "prod.close()", "def command(prod: SequenceProduct, action: str)", "f(prod: list[int])", "prod = SequenceProduct(p, d)", 'command(prod, "op")', "def prod(pid: int)",
    "prod[0]", "HUE_BRIDGE_UI_PROD_HEALTH_URL", "the production transport", "seen in production, 2026-10-27", "a product",
    "needs a justification in the PR body", "see the README", "const pr = x",
])
def test_ordinary_text_passes(clean: str) -> None:
    assert scan_text(clean) == [], scan_text(clean)


def test_one_planted_card_id_turns_a_clean_tree_red(tmp_path: Path) -> None:
    """The gate itself: a clean tree passes, the same tree with one card id fails, and the report names file,
    line and rule but not the value."""
    card = "t_" + "0badcafe"
    (tmp_path / "hue_bridge_ui").mkdir()
    (tmp_path / "hue_bridge_ui" / "a.py").write_text("x = 1  # plain comment\n")
    (tmp_path / "logo.bin").write_bytes(b"\xff\xfe\x00 " + card.encode())  # not text: not read
    assert hits(["hue_bridge_ui/a.py", "logo.bin"], tmp_path) == []
    (tmp_path / "hue_bridge_ui" / "a.py").write_text(f"x = 1\ny = 2  # done in {card}\n")
    found = hits(["hue_bridge_ui/a.py", "logo.bin"], tmp_path)
    assert found == ["hue_bridge_ui/a.py:2: card-id"] and card not in "\n".join(found)


def test_a_path_that_holds_a_value_is_printed_with_that_segment_cut(tmp_path: Path) -> None:
    addr = "192." + "168.7.20"
    rel = f"hue_bridge_ui/{addr}/example.py"
    (tmp_path / "hue_bridge_ui" / addr).mkdir(parents=True)
    (tmp_path / rel).write_text("x = 1  # done in t_" + "0badcafe\n")
    found = hits([rel], tmp_path)
    assert found == ["hue_bridge_ui/***/example.py:0: lan-address", "hue_bridge_ui/***/example.py:1: card-id"], found
    assert addr not in "\n".join(found)


def test_a_directory_named_after_an_id_is_found_and_cut_from_every_hit(tmp_path: Path) -> None:
    did = "1234567890" + "12345678"
    rel = f"hue_bridge_ui/{did}/example.py"
    (tmp_path / "hue_bridge_ui" / did).mkdir(parents=True)
    (tmp_path / rel).write_text("# t_" + "0badcafe\n")
    found = hits([rel], tmp_path)
    assert found == ["hue_bridge_ui/***/example.py:0: discord-id", "hue_bridge_ui/***/example.py:1: card-id"], found
    assert did not in "\n".join(found)


# Written out, not read from _JUNK_DIRS: dropping a name from the set must turn its case red.
@pytest.mark.parametrize("junk", [".git", "__pycache__", ".mypy_cache", ".pytest_cache", ".ruff_cache", ".hypothesis",
                                  ".import_linter_cache", ".venv", "venv", "node_modules", "hue_bridge_ui.egg-info", "/build",
                                  "/dist"])
def test_what_a_run_leaves_in_the_tree_is_not_scanned(tmp_path: Path, junk: str) -> None:
    """A card id planted inside each cache, venv and build directory a run writes is not a hit (any depth; `/x`
    means at the root only), and the same id in a shipped file next to it still is."""
    card = "t_" + "0badcafe"
    where = [tmp_path / junk[1:]] if junk.startswith("/") else [tmp_path / junk, tmp_path / "tests" / "sub" / junk]
    for d in where:
        d.mkdir(parents=True)
        (d / "x.txt").write_text(f"done in {card}\n")
    assert hits(_walk(tmp_path), tmp_path) == []
    (tmp_path / "tests" / "sub").mkdir(parents=True, exist_ok=True)
    (tmp_path / "tests" / "sub" / "a.py").write_text(f"# done in {card}\n")
    assert hits(_walk(tmp_path), tmp_path) == ["tests/sub/a.py:1: card-id"]


def test_build_and_dist_below_the_root_are_scanned(tmp_path: Path) -> None:
    for name in ("build", "dist"):
        (tmp_path / "hue_bridge_ui" / name).mkdir(parents=True)
        (tmp_path / "hue_bridge_ui" / name / "a.py").write_text("# done in t_" + "0badcafe\n")
    assert hits(_walk(tmp_path), tmp_path) == ["hue_bridge_ui/build/a.py:1: card-id", "hue_bridge_ui/dist/a.py:1: card-id"]
