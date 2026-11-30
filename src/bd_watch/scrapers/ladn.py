"""LADN nominations provider — curated French executive appointments.

Source: https://data.ladn.eu/category/blog/nominations/feed/ (WordPress RSS,
10 entries per page, paginated with ``?paged=N``, history back to 2023).

Unlike ``rss._fetch_feed`` (title + truncated summary only), this provider keeps
everything the feed carries — notably ``content``, the **full article**
(predecessor, bio, strategic context). Cheap triage can ignore it; enrichment and
drafting need it. Entries keep the standard keys (title, description, url,
published_parsed, source) so they flow through ``rss.fetch_nominations`` unchanged.

Public API:
    fetch_ladn_entries(lookback_hours, max_pages): paginate the feed → list[dict].

Diagnostic CLI (see what was scraped and what the current pipeline makes of it):
    uv run python -m bd_watch.scrapers.ladn --lookback-days 14
"""

from __future__ import annotations

import argparse
import csv
import html
import json
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

try:
    import feedparser  # type: ignore
except ImportError:
    feedparser = None  # type: ignore

from ..schemas import ScrapedItem, save_records
from .rss import _DELAY_SECONDS, _USER_AGENT, _build_characterizer, _parse_date, load_config

LADN_FEED_URL = "https://data.ladn.eu/category/blog/nominations/feed/?paged={page}"
SOURCE_NAME = "LADN - Nominations"
PROVIDER = "ladn"

_DEFAULT_OUT_DIR = Path(__file__).parents[3] / "data" / "signals"

# WordPress / LADN boilerplate removed from summary and content
_TAG = re.compile(r"<[^>]+>")
_RELATED_POST = re.compile(r"\[related-post[^\]]*\]")
_FIRST_APPEARED = re.compile(r"L[’']article\s.*?est apparu en premier sur.*$", re.DOTALL)
_ELLIPSIS = re.compile(r"\[(?:…|\.\.\.)\]")
_SPACES = re.compile(r"\s+")

_CSV_COLUMNS = [
    "published", "author", "title", "url", "summary", "content",
    "gate_ok", "company", "sector", "geography", "contact_function",
]


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------

def _clean(raw: str) -> str:
    """Convert LADN HTML to plain text and strip WordPress boilerplate.

    Removes HTML tags, ``[related-post id="…"]`` shortcodes and the trailing
    "L'article … est apparu en premier sur L'ADN Data" footer, then collapses
    whitespace.

    Args:
        raw: HTML fragment from the feed (``summary`` or ``content``). May be empty.

    Returns:
        Clean plain text, or an empty string when ``raw`` is empty.
    """
    text = html.unescape(_TAG.sub(" ", raw or ""))
    text = _RELATED_POST.sub(" ", text)
    text = _FIRST_APPEARED.sub("", text)
    text = _ELLIPSIS.sub("…", text)
    return _SPACES.sub(" ", text).strip()


def _to_entry(item) -> dict:
    """Map one feedparser item to a pipeline entry, keeping all useful fields.

    Args:
        item: A ``feedparser`` entry (dict-like) from the LADN feed.

    Returns:
        A dict with the standard entry keys used by ``rss.fetch_nominations``
        (``title``, ``description``, ``url``, ``published_parsed``, ``source``)
        plus the extra keys ``content`` (full article, clean text), ``author``
        and ``guid``.
    """
    content = " ".join(block.get("value", "") for block in item.get("content") or [])
    return {
        "title": html.unescape(item.get("title", "")).strip(),
        "description": _clean(item.get("summary", "")),
        "url": item.get("link", ""),
        "published_parsed": item.get("published_parsed"),
        "source": SOURCE_NAME,
        "content": _clean(content),
        "author": item.get("author", ""),
        "guid": item.get("id", ""),
    }


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def fetch_ladn_entries(lookback_hours: int, max_pages: int = 20) -> list[dict]:
    """Paginate the LADN feed newest-first and return entries within the lookback.

    Pagination stops at the first of: an empty page (end of feed or HTTP error),
    a page whose oldest entry is older than the lookback, or ``max_pages``.
    Hitting ``max_pages`` prints a warning, since the window may be incomplete.
    Entries without a date are kept.

    Args:
        lookback_hours: How far back to keep entries, in hours from now.
        max_pages: Safety cap on the number of pages fetched (10 entries each).

    Returns:
        Entries as built by ``_to_entry``, newest first. Empty list when
        feedparser is missing or the first page fails.
    """
    if feedparser is None:
        print("[ladn] ERROR: feedparser not installed. Run: uv sync", file=sys.stderr)
        return []

    cutoff = datetime.now(timezone.utc) - timedelta(hours=lookback_hours)
    entries: list[dict] = []

    for page in range(1, max_pages + 1):
        if page > 1:
            time.sleep(_DELAY_SECONDS)
        try:
            feed = feedparser.parse(LADN_FEED_URL.format(page=page), agent=_USER_AGENT)
        except Exception as exc:  # network / parse failure: keep what we already have
            print(f"[ladn] ERROR page {page}: {exc}", file=sys.stderr)
            break
        if not feed.entries:
            break

        reached_cutoff = False
        for item in feed.entries:
            entry = _to_entry(item)
            published = _parse_date(entry["published_parsed"])
            if published is not None and published < cutoff:
                reached_cutoff = True
                continue
            entries.append(entry)

        if reached_cutoff:
            break
    else:
        print(
            f"[ladn] WARN reached max_pages={max_pages} before the lookback edge; "
            "older entries were not fetched",
            file=sys.stderr,
        )

    return entries


# ---------------------------------------------------------------------------
# Diagnostic CLI
# ---------------------------------------------------------------------------

def diagnose(entries: list[dict], config: dict) -> list[dict]:
    """Pair each raw LADN entry with what the current regex pipeline makes of it.

    Uses the same characterization as ``rss.fetch_nominations`` (shared via
    ``rss._build_characterizer``), so the diagnostic cannot drift from production.

    Args:
        entries: Entries returned by ``fetch_ladn_entries``.
        config: Parsed ``targeting_config.yaml`` (see ``rss.load_config``).

    Returns:
        One flat dict per entry, with the keys listed in ``_CSV_COLUMNS``:
        the scraped fields (published, author, title, url, summary, content) and
        the pipeline verdict (gate_ok, company, sector, geography, contact_function).
    """
    characterize = _build_characterizer(config)
    rows = []
    for entry in entries:
        verdict = characterize(entry)
        published = _parse_date(entry.get("published_parsed"))
        rows.append({
            "published": published.isoformat() if published else "",
            "author": entry.get("author", ""),
            "title": entry["title"],
            "url": entry["url"],
            "summary": entry["description"],
            "content": entry.get("content", ""),
            "gate_ok": verdict["gate_ok"],
            "company": verdict["company"],
            "sector": verdict["sector"],
            "geography": verdict["geography"],
            "contact_function": verdict["contact_function"],
        })
    return rows


def write_outputs(rows: list[dict], items: list[ScrapedItem], out_dir: Path) -> tuple[Path, Path, Path]:
    """Write the diagnostic (JSON + CSV) and the staged items, named with today's UTC date.

    The CSV is UTF-8 with BOM so Excel opens accents correctly. The items file
    is the input of the characterization step (workstream 3): it can be
    re-characterized any number of times without re-fetching.

    Args:
        rows: Rows produced by ``diagnose``.
        items: ``ScrapedItem`` records built from the same entries.
        out_dir: Destination directory, created if missing.

    Returns:
        ``(json_path, csv_path, items_path)`` of the files written.
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = out_dir / f"ladn_{datetime.now(timezone.utc).date().isoformat()}"
    json_path, csv_path = stem.with_suffix(".json"), stem.with_suffix(".csv")
    items_path = stem.with_suffix(".items.json")

    json_path.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
    with csv_path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=_CSV_COLUMNS)
        writer.writeheader()
        writer.writerows(rows)
    save_records(items, items_path)
    return json_path, csv_path, items_path


def summarize(rows: list[dict]) -> str:
    """Build the human-readable funnel summary printed at the end of the CLI.

    Args:
        rows: Rows produced by ``diagnose``.

    Returns:
        A multi-line string: entry count, full-article coverage, how many pass the
        regex gate, and how many end with an unknown company or sector.
    """
    n = len(rows)
    gate = sum(r["gate_ok"] for r in rows)
    with_content = sum(bool(r["content"]) for r in rows)
    no_company = sum(r["company"] == "unknown" for r in rows)
    no_sector = sum(r["sector"] == "unknown" for r in rows)
    return (
        f"[ladn] {n} entrées (article complet présent : {with_content}/{n})\n"
        f"  gate regex OK      : {gate}/{n}\n"
        f"  company = unknown  : {no_company}/{n}\n"
        f"  sector  = unknown  : {no_sector}/{n}  <- écartées au step 02"
    )


def main(argv: list[str] | None = None) -> None:
    """Run the diagnostic: fetch LADN, characterize, write outputs, print a summary.

    Writes ``ladn_<date>.json`` / ``.csv`` (raw entry + current regex verdict)
    and ``ladn_<date>.items.json`` (``ScrapedItem`` records for workstream 3).

    Args:
        argv: Command-line arguments (defaults to ``sys.argv[1:]``). Options:
            ``--lookback-days`` (default 60), ``--max-pages`` (default 20),
            ``--out`` (default ``data/signals/``, gitignored).
    """
    parser = argparse.ArgumentParser(
        description="LADN — see what was scraped and what the current pipeline makes of it",
    )
    parser.add_argument("--lookback-days", type=int, default=60)
    parser.add_argument("--max-pages", type=int, default=20)
    parser.add_argument("--out", type=Path, default=_DEFAULT_OUT_DIR)
    args = parser.parse_args(argv)

    entries = fetch_ladn_entries(args.lookback_days * 24, args.max_pages)
    rows = diagnose(entries, load_config())
    items = [ScrapedItem.from_entry(e, PROVIDER) for e in entries]
    json_path, csv_path, items_path = write_outputs(rows, items, args.out)

    print(
        f"\n{summarize(rows)}\n  -> {csv_path}\n  -> {json_path}\n  -> {items_path}  (ScrapedItem)",
        file=sys.stderr,
    )


if __name__ == "__main__":
    main()
