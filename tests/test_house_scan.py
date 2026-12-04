"""The no-house-values scanner sees every shape a value can take. Synthetic values only: the real ones
are checked by the private tools/check_house_values.py (tests/private/test_house_values.py), never in this file."""

from __future__ import annotations

from pathlib import Path

from tests.house_scan import candidates, found_in, scan

# a made-up house: id, its 6-hex suffix, a device MAC, an EUI-64, an IPv4, a person, a phrase
BANNED = {"0a1b2cfffe3d4e5f", "3d4e5f", "00:11:22:33:44:55", "00:17:88:01:aa:bb:cc:dd", "198.51.100.42", "quinn's",
          "glow worm"}


def test_candidates_extract_every_shape() -> None:
    got = candidates("x 0A1B2CFFFE3D4E5F z 3D4E5F 00:11:22:33:44:55 00:17:88:01:AA:BB:CC:DD 198.51.100.42 Quinn\u2019s")
    assert got >= BANNED - {"glow worm"}
    assert "0a1b2cfffe3d4e5f" in candidates("prefix-ff0A1B2CFFFE3D4E5F00")  # inside a longer hex run
    for apostrophe in ("'", "\u2019", "\\u2019", "&#39;", "&#x27;", "\\'"):
        assert "quinn's" in candidates(f"Quinn{apostrophe}s lamp"), apostrophe
    assert not [t for t in candidates("hue_bridge_ui's own keys") if t.endswith("'s")]  # the product name is not a person


def test_an_upper_case_possessive_is_a_possessive() -> None:
    """`QUINN'S` is found like `Quinn's` (any apostrophe spelling)."""
    for apostrophe in ("'", "\u2019", "\\u2019", "&#39;", "&#x27;", "\\'"):
        assert found_in(f"QUINN{apostrophe}S LAMP", BANNED) == {"quinn's"}, apostrophe


def test_phrases_match_whole_words_any_case() -> None:
    assert found_in("the GLOW  Worm lamp", BANNED) == {"glow worm"}
    assert found_in("glowworm, glow wormhole", BANNED) == set()


def test_other_literal_shapes_match_as_whole_tokens() -> None:
    banned = {"build#helper", "0123456789ab", "kiln"}
    assert found_in("x Build#Helper 0123456789AB the KILN", banned) == banned
    assert found_in("rebuild#helpers 0123456789abc kilns", banned) == set()


def test_scan_finds_a_planted_value_and_skips(tmp_path: Path) -> None:
    for d in ("tests", "hue_bridge_ui"):
        (tmp_path / d).mkdir()
    (tmp_path / "tests" / "clean.py").write_text('B = "EC5EEDFFFEAF55DC"  # the invented house\n')
    assert scan(tmp_path, BANNED) == {}
    (tmp_path / "tests" / "t.py").write_text('B = "0A1B2CFFFE3D4E5F"\nH = "198.51.100.42"\n')
    (tmp_path / "hue_bridge_ui" / "m.md").write_text("Quinn's Glow Worm\n")
    (tmp_path / "hue_bridge_ui" / "skip.py").write_text('B = "0a1b2cfffe3d4e5f"\n')
    (tmp_path / "hue_bridge_ui" / "x.bin").write_text('B = "0a1b2cfffe3d4e5f"\n')  # not a text suffix
    assert scan(tmp_path, BANNED, skip={"hue_bridge_ui/skip.py"}) == {"tests/t.py": 2, "hue_bridge_ui/m.md": 2}
