"""Offline tests for the staged step-01 contracts (schemas.py, workstream 1).

ScrapedItem (A. collect) → TriageVerdict (B1) → EnrichedSignal (B2) → Trigger (C).
"""

from __future__ import annotations

from pathlib import Path

import feedparser
import pytest

from bd_watch.schemas import (
    Confidence,
    EnrichedSignal,
    ScrapedItem,
    Seniority,
    SizeHint,
    TriageVerdict,
    Trigger,
    TriggerType,
    load_records,
    make_item_id,
    save_records,
)
from bd_watch.scrapers import ladn
from bd_watch.steps.step02_qualify import qualify

_LADN_PAGE1 = Path(__file__).parent / "fixtures" / "feeds" / "ladn_page1.xml"


@pytest.fixture
def ladn_item() -> ScrapedItem:
    """Build a ScrapedItem from the first entry of the captured LADN page 1.

    Returns:
        The ``ScrapedItem`` for "Nicolas Godet nommé directeur général France de Saint-Gobain".
    """
    feed = feedparser.parse(str(_LADN_PAGE1))
    return ScrapedItem.from_entry(ladn._to_entry(feed.entries[0]), ladn.PROVIDER)


def _signal(item_id: str, **overrides) -> EnrichedSignal:
    """Build a valid EnrichedSignal with sensible defaults.

    Args:
        item_id: Id of the ScrapedItem the signal refers to.
        **overrides: Field values replacing the defaults.

    Returns:
        An ``EnrichedSignal`` (food / france / marketing appointment by default).
    """
    values = dict(
        item_id=item_id,
        is_opportunity=True,
        verdict_reason="New CMO at a large food group",
        company="Danone",
        company_confidence=Confidence.HIGH,
        sector="food",
        geography="france",
        contact_function="marketing",
        trigger_type=TriggerType.NEW_APPOINTMENT,
        person_name="Jane Doe",
        person_title="Directrice marketing France",
        seniority=Seniority.C_LEVEL,
        size_hint=SizeHint.LARGE,
        provenance="test",
    )
    values.update(overrides)
    return EnrichedSignal(**values)


# --- make_item_id ------------------------------------------------------------ #

def test_item_id_is_stable_and_normalized():
    """Case, accents, punctuation and spacing do not change the id."""
    a = make_item_id("Émilie Rouganne prend les commandes de dentsu France", "ladn")
    b = make_item_id("  emilie ROUGANNE prend les commandes de dentsu, France! ", "ladn")
    assert a == b
    assert len(a) == 12


def test_item_id_differs_by_provider():
    """The same title from two providers yields two ids (cross-source dedup is workstream 2)."""
    title = "Nicolas Godet nommé directeur général France de Saint-Gobain"
    assert make_item_id(title, "ladn") != make_item_id(title, "google_news")


# --- ScrapedItem.from_entry -------------------------------------------------- #

def test_from_entry_on_real_ladn_entry(ladn_item):
    """A LADN entry keeps the full article, an ISO date and its provider."""
    assert ladn_item.provider == "ladn"
    assert ladn_item.source == "LADN - Nominations"
    assert ladn_item.item_id == make_item_id(ladn_item.title, "ladn")
    assert len(ladn_item.content) > len(ladn_item.description) > 0
    assert ladn_item.published and ladn_item.published.startswith("2026-11-03")
    assert ladn_item.url.startswith("https://data.ladn.eu/")


def test_from_entry_minimal_entry_uses_defaults():
    """An entry without content/author/date (e.g. Google News) still converts."""
    item = ScrapedItem.from_entry({"title": "X nommé DG de Y", "url": "https://x"}, "google_news")
    assert item.content == ""
    assert item.author == ""
    assert item.published is None
    assert item.source == "google_news"


# --- serialization ----------------------------------------------------------- #

def test_round_trip_all_records(ladn_item, tmp_path):
    """to_dict/from_dict and save/load_records preserve every record exactly."""
    verdict = TriageVerdict(item_id=ladn_item.item_id, keep=True, reason="DG appointment")
    signal = _signal(ladn_item.item_id)

    for record in (ladn_item, verdict, signal):
        assert type(record).from_dict(record.to_dict()) == record

    path = tmp_path / "signals.json"
    save_records([signal], path)
    assert load_records(EnrichedSignal, path) == [signal]
    assert '"seniority": "c_level"' in path.read_text(encoding="utf-8")  # enums stored as plain strings


def test_from_dict_rejects_unknown_enum_value(ladn_item):
    """An out-of-set enum value fails loudly instead of slipping through."""
    data = _signal(ladn_item.item_id).to_dict()
    data["seniority"] = "intern"
    with pytest.raises(ValueError):
        EnrichedSignal.from_dict(data)


def test_from_dict_ignores_unknown_keys(ladn_item):
    """Extra keys from a newer file are ignored."""
    data = ladn_item.to_dict() | {"future_field": 1}
    assert ScrapedItem.from_dict(data) == ladn_item


# --- EnrichedSignal → Trigger → step 02 -------------------------------------- #

def test_to_trigger_maps_every_field(ladn_item):
    """The Trigger carries the item facts plus the signal's axes, company and person."""
    trigger = _signal(ladn_item.item_id).to_trigger(ladn_item)

    assert trigger.type is TriggerType.NEW_APPOINTMENT
    assert trigger.summary == ladn_item.title
    assert trigger.source_url == ladn_item.url
    assert trigger.date == "2026-11-03"
    assert (trigger.company, trigger.sector, trigger.geography, trigger.contact_function) == (
        "Danone", "food", "france", "marketing",
    )
    assert (trigger.person_name, trigger.person_title) == ("Jane Doe", "Directrice marketing France")


def test_to_trigger_refuses_wrong_item(ladn_item):
    """Joining a signal to the wrong item is an error, not a silent mix-up."""
    with pytest.raises(ValueError):
        _signal("not-the-same-id").to_trigger(ladn_item)


def test_step02_accepts_converted_trigger(ladn_item, monkeypatch):
    """A food/france/marketing signal qualifies through the real step 02, unchanged."""
    monkeypatch.setenv("TARGETING_MATRIX", "default")
    trigger = _signal(ladn_item.item_id).to_trigger(ladn_item)

    qualified = qualify([trigger])

    assert len(qualified) == 1
    assert qualified[0].score == 1.0


def test_trigger_without_person_fields_still_works():
    """Existing producers (feeders.py, step 01) build Trigger without the new fields."""
    trigger = Trigger(
        type=TriggerType.PRESS_ARTICLE, summary="s", source_url="u", date="2026-11-30", company="c",
    )
    assert trigger.person_name is None
    assert trigger.person_title is None
