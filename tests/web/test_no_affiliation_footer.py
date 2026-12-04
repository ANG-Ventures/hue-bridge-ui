"""The not-affiliated notice lives in README/NOTICE only, never on an app page (Sam, 2026-12-02)."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.web.test_web import Served, serve_offline

PAGES = ["/", "/devices", "/switches", "/scenes", "/effects", "/capacity", "/room/middle/82"]


@pytest.fixture
def served(tmp_path: Path) -> Iterator[Served]:
    yield from serve_offline(tmp_path, poison=False)


@pytest.mark.parametrize("path", PAGES)
def test_app_pages_carry_no_affiliation_notice(served: Served, path: str) -> None:
    r = served.get(path)
    assert r.status_code == 200
    assert "Not affiliated" not in r.text
    assert "/NOTICE" not in r.text


def test_notice_stays_in_the_public_docs() -> None:
    root = Path(__file__).resolve().parents[2]
    public = root / "public" if (root / "public").is_dir() else root  # the public cut moves public/* to its root
    for doc in ("NOTICE", "README.md"):
        assert "It is not affiliated with" in (public / doc).read_text()
