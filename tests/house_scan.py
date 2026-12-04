"""Scanner for values of a real house in a source tree.

Public half of the no-house-values guard: it holds NO value of any real house. The private half
(`tools/check_house_values.py`, never shipped) derives the real values from the private history and calls `scan`.
`tests/test_house_scan.py` checks this scanner with synthetic values only.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Iterable
from pathlib import Path

ROOTS = ("tests", "hue_bridge_ui")
TEXT = {".py", ".json", ".md", ".txt", ".html", ".js", ".css", ".yaml", ".yml", ".toml", ".sh", ".cfg", ".ini", ".svg"}
_HEX = re.compile(r"[0-9A-Fa-f]{16,}")
_HEX6 = re.compile(r"(?<![0-9A-Za-z])[0-9A-Fa-f]{6}(?![0-9A-Za-z])")
_MAC = re.compile(r"(?<![0-9A-Fa-f:])[0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){5}(?::[0-9A-Fa-f]{2}){0,2}(?![0-9A-Fa-f:])")
_IP = re.compile(r"(?<![\d.])\d{1,3}(?:\.\d{1,3}){3}(?![\d])")
_POSSESSIVE = re.compile(r"(?<![\w.])([A-Za-z]+)(?:'|\u2019|\\u2019|&#39;|&#x27;|\\')[sS](?![A-Za-z])")  # NAME'S too


def candidates(text: str) -> set[str]:
    """Every token shape a house value can take in `text`, lower-cased: a 16-hex id (also inside a longer hex run),
    a 6-hex suffix, a MAC / EUI-64, an IPv4, a possessive normalised to `name's` (any apostrophe spelling)."""
    out: set[str] = set()
    for run in _HEX.findall(text):
        out.update(run[i:i + 16] for i in range(len(run) - 15))
    out.update(_HEX6.findall(text))
    out.update(_MAC.findall(text))
    out.update(_IP.findall(text))
    out.update(f"{name}'s" for name in _POSSESSIVE.findall(text))
    return {t.lower() for t in out}


def _norm_phrase(text: str) -> str:
    return re.sub(r"\s+", " ", text.lower())


_SHAPES = (re.compile(r"[0-9a-f]{16}"), re.compile(r"[0-9a-f]{6}"), _MAC, _IP, re.compile(r"[a-z]+'s"))


def _has_shape(value: str) -> bool:
    return any(p.fullmatch(value) for p in _SHAPES)


def found_in(text: str, banned: Collection[str]) -> set[str]:
    """The banned values in `text`, any case. A value of a shape `candidates` extracts is matched against those
    tokens; every other value (a phrase, `name#client`, a 12-hex serial...) as a literal whole token, whitespace
    runs folded. `banned` must be lower-case."""
    toks = candidates(text) & set(banned)
    literals = [b for b in banned if not _has_shape(b)]
    if literals:
        low = _norm_phrase(text)
        toks.update(b for b in literals if re.search(rf"(?<![0-9a-z]){re.escape(b)}(?![0-9a-z])", low))
    return toks


def files(root: Path, roots: Iterable[str] = ROOTS) -> Iterable[tuple[str, Path]]:
    for top in roots:
        for f in sorted((root / top).rglob("*")):
            rel = f.relative_to(root).as_posix()
            if f.is_file() and f.suffix in TEXT and "__pycache__" not in rel:
                yield rel, f


def scan(root: Path, banned: Collection[str], *, skip: Collection[str] = (), roots: Iterable[str] = ROOTS
         ) -> dict[str, int]:
    """{repo-relative file: number of distinct banned values in it}; `skip` files are not read."""
    banned = {b.lower() for b in banned}
    hits: dict[str, int] = {}
    for rel, f in files(root, roots):
        if rel in skip:
            continue
        n = len(found_in(f.read_text(encoding="utf-8", errors="replace"), banned))
        if n:
            hits[rel] = n
    return hits
