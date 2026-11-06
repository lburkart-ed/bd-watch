"""Offline tests for the LADN provider (scrapers/ladn.py).

The feed is served from real pages captured on 2026-11-06 in tests/fixtures/feeds/:
    page 1: 10 entries, 2026-11-03 → 2026-10-22
    page 2: 10 entries, 2026-10-21 → 2026-10-08
Any page > 2 is served empty (end of feed). No network access.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import feedparser
import pytest

from bd_watch.scrapers import ladn, rss

_FIXTURES = Path(__file__).parent / "fixtures" / "feeds"
_REAL_PARSE = feedparser.parse


def _hours_since(year: int, month: int, day: int) -> int:
    """Convert a fixed calendar date into a lookback window ending now.

    Args:
        year: Year of the cutoff date.
        month: Month of the cutoff date.
        day: Day of the cutoff date (midnight UTC).

    Returns:
        Number of whole hours between that date and now, so the fixtures keep
        the same cutoff whatever day the tests run.
    """
    delta = datetime.now(timezone.utc) - datetime(year, month, day, tzinfo=timezone.utc)
    return int(delta.total_seconds() // 3600)


@pytest.fixture
def served_pages(monkeypatch) -> list[int]:
    """Serve the LADN fixtures instead of the live feed and record pages requested.

    Args:
        monkeypatch: pytest's monkeypatch fixture.

    Returns:
        The list of page numbers requested, filled as the test runs.
    """
    requested: list[int] = []

    def fake_parse(url: str, agent: str | None = None):
        page = int(url.rsplit("paged=", 1)[1])
        requested.append(page)
        fixture = _FIXTURES / f"ladn_page{page}.xml"
        return _REAL_PARSE(str(fixture)) if fixture.exists() else _REAL_PARSE("")

    monkeypatch.setattr(ladn.feedparser, "parse", fake_parse)
    monkeypatch.setattr(ladn, "_DELAY_SECONDS", 0)
    return requested


def test_entries_have_standard_and_extra_keys(served_pages):
    """Entries keep the shape rss.fetch_nominations expects, plus the full article."""
    entries = ladn.fetch_ladn_entries(_hours_since(2026, 11, 1), max_pages=5)

    assert entries, "page 1 has entries newer than 2026-11-01"
    for entry in entries:
        assert entry["source"] == "LADN - Nominations"
        assert entry["url"].startswith("https://data.ladn.eu/")
        assert entry["published_parsed"] is not None
        for key in ("title", "description", "content", "author", "guid"):
            assert key in entry


def test_full_article_is_kept_and_cleaned(served_pages):
    """`content` holds the whole article, longer than the summary, without boilerplate."""
    entries = ladn.fetch_ladn_entries(_hours_since(2026, 11, 1), max_pages=5)
    first = entries[0]

    assert len(first["content"]) > len(first["description"])
    for text in (first["content"], first["description"]):
        assert "<" not in text
        assert "related-post" not in text
        assert "apparu en premier" not in text


def test_stops_on_page_crossing_the_lookback(served_pages):
    """A cutoff inside page 1 fetches only page 1 and drops the older entries."""
    entries = ladn.fetch_ladn_entries(_hours_since(2026, 10, 28), max_pages=5)

    assert served_pages == [1]
    assert len(entries) == 6  # 03/11 ×3, 02/11 ×2, 29/10


def test_continues_to_next_page_when_needed(served_pages):
    """A cutoff inside page 2 fetches both pages."""
    entries = ladn.fetch_ladn_entries(_hours_since(2026, 10, 14), max_pages=5)

    assert served_pages == [1, 2]
    assert len(entries) == 16  # page 1 (10) + page 2 down to 15/10 (6)


def test_stops_on_empty_page(served_pages):
    """With a very long lookback, pagination ends on the first empty page."""
    entries = ladn.fetch_ladn_entries(_hours_since(2020, 1, 1), max_pages=10)

    assert served_pages == [1, 2, 3]
    assert len(entries) == 20


def test_max_pages_is_respected_and_warns(served_pages, capsys):
    """The page cap stops pagination and warns that the window may be incomplete."""
    entries = ladn.fetch_ladn_entries(_hours_since(2020, 1, 1), max_pages=1)

    assert served_pages == [1]
    assert len(entries) == 10
    assert "max_pages=1" in capsys.readouterr().err


@pytest.mark.parametrize("enabled", [True, False])
def test_fetch_all_includes_ladn_only_when_enabled(monkeypatch, enabled):
    """`rss._fetch_all` adds LADN entries if and only if `ladn.enabled` is true."""
    calls: list[tuple[int, int]] = []

    def fake_fetch(lookback_hours: int, max_pages: int) -> list[dict]:
        calls.append((lookback_hours, max_pages))
        return [{"title": "X nommé DG de Y", "source": ladn.SOURCE_NAME}]

    monkeypatch.setattr(ladn, "fetch_ladn_entries", fake_fetch)
    config = {"ladn": {"enabled": enabled, "max_pages": 7}}  # no other source → no network

    entries = rss._fetch_all(config, lookback_hours=48)

    if enabled:
        assert calls == [(48, 7)]
        assert [e["source"] for e in entries] == [ladn.SOURCE_NAME]
    else:
        assert calls == []
        assert entries == []


def test_diagnose_pairs_raw_entry_with_pipeline_verdict(served_pages):
    """Each diagnostic row carries the scraped fields and the regex pipeline verdict."""
    entries = ladn.fetch_ladn_entries(_hours_since(2026, 11, 1), max_pages=5)
    rows = ladn.diagnose(entries, rss.load_config())

    assert len(rows) == len(entries)
    assert set(rows[0]) == set(ladn._CSV_COLUMNS)
    assert rows[0]["content"] == entries[0]["content"]
    assert isinstance(rows[0]["gate_ok"], bool)
