"""The demo house reads as a house: every room, zone, light and scene name in tests/fixtures/house-a
(the README's "Try it without a bridge" demo) is made of dictionary words, numbers and the allowlisted tokens below.

A letter-scrambled word ("Fgiezus", "Tuizo Reds") on a stranger's first screen reads as broken. The private re-skin
(tools/reskin_fixtures.py, READABLE) maps each one to an ordinary word; this gate keeps a new one from shipping.
App-generated id prefixes on scene names ("3CF77185-4AA0-4190-BB3-Animation") are not words and are skipped.
"""

from __future__ import annotations

import json
import re

from tests._fixtures import FIXTURES

# Ordinary English words, lower case. A name word passes when its lower-case form is here.
DICTIONARY = frozenset("""
    above and animation back backroom backyard bar barn bathroom blossoms bookshelf brass bright bubble cabin cat
    celebration closet color concentrate couch countertop deep desk dimmed door doorway down dresser ember energize
    entrance entryway exterior fairy fan fern fireworks fixture floodlight floodlights floor fountain fridge front
    fuchsia garage gate globe glow gold guest hall hallway hexagons house hushed kitchen lamp laundry left library
    light lights living lodge lucky machine mid middle mirror mix moons motion new nightlight normal north nova ocean
    old orb outside overhead paper patio pendant pendants pink plug purples rainbow read reading red reds relax rest
    restore ribbon right room sand scene sculpture sensor sensors shelf shower signs sink sorbet spotlight storage
    stove table therapy toilet up upper violet wall zen
""".split())
# Tokens that are not dictionary words, exact case, each on purpose:
ALLOWLIST = frozenset({
    "Hue",  # the product line ("Hue color lamp 1")
    "XL", "FY",  # abbreviations: the extra-large fitting size, front yard ("FY XL Fern 1")
    "R",  # the "[R]" marker an app puts on its restore scenes
    "Frontyard",  # a room name written as one word, like Backyard
    "Sam", "Jody", "Kai",  # the invented people ("Sam's Room")
})

_APP_ID = re.compile(r"^[0-9A-F]{8}(?:-[0-9A-F]{1,12})+-")  # an app's id, cut short, in front of a scene name
_POSSESSIVE = re.compile(r"['\u2019]s\b")
_TOKEN = re.compile(r"[A-Za-z]+|[0-9]+")


def names() -> list[tuple[str, str]]:
    """(where, name) for every room, zone, light and scene name of the demo house, v1 and v2."""
    out = []
    for d in sorted(p for p in FIXTURES.iterdir() if p.is_dir()):
        v1 = json.loads((d / "v1_full.json").read_text(encoding="utf-8"))
        out += [(f"{d.name} v1 light {k}", v["name"]) for k, v in v1["lights"].items()]
        out += [(f"{d.name} v1 group {k}", v["name"]) for k, v in v1["groups"].items()
                if v.get("type") in ("Room", "Zone")]
        out += [(f"{d.name} v1 scene {k}", v["name"]) for k, v in v1["scenes"].items()]
        for r in json.loads((d / "v2_all.json").read_text(encoding="utf-8"))["data"]:
            if r["type"] in ("room", "zone", "light", "scene"):
                out.append((f"{d.name} v2 {r['type']} {r['id']}", r["metadata"]["name"]))
    return out


def unreadable(name: str) -> list[str]:
    """The tokens of `name` that are neither a number, a dictionary word nor allowlisted."""
    text = _POSSESSIVE.sub("", _APP_ID.sub("", name))
    return [t for t in _TOKEN.findall(text)
            if not t.isdigit() and t.lower() not in DICTIONARY and t not in ALLOWLIST]


def test_every_demo_name_is_made_of_words() -> None:
    got = names()
    assert len(got) > 1000  # four bridges' worth: the walk found the house
    bad = sorted({(name, tuple(unreadable(name))) for _, name in got if unreadable(name)})
    assert not bad, f"{len(bad)} demo name(s) with a word that is not a dictionary word or allowlisted: {bad[:20]}"


def test_the_gate_sees_a_scrambled_word() -> None:
    """Not vacuous: the names that started this ("Fgiezus back left", "Tuizo Reds") fail; their readable forms pass."""
    assert unreadable("Fgiezus back left") == ["Fgiezus"]
    assert unreadable("Tuizo Reds") == ["Tuizo"]
    assert unreadable("Sam\u2019s Vuze Lamp") == ["Vuze"]
    assert unreadable("Library back left") == unreadable("Ember Reds") == unreadable("Sam's Desk Lamp") == []
    assert unreadable("3CF77185-4AA0-4190-BB3-Animation") == []


def test_every_listed_word_is_used() -> None:
    """The lists hold only what the house uses, so a word cannot be parked here ahead of a name that needs it."""
    used = {t for _, n in names() for t in _TOKEN.findall(_POSSESSIVE.sub("", _APP_ID.sub("", n)))}
    assert sorted(DICTIONARY - {t.lower() for t in used}) == []
    assert sorted(ALLOWLIST - used) == []
