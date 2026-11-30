"""Tests for the LLM characterization step (characterize.py, workstream 3).

Offline by default (mock / fake backends). The ``live`` test calls Haiku 5.5 for
real and only runs with ``uv run pytest -m live``.
"""

from __future__ import annotations

import csv
from pathlib import Path
from types import SimpleNamespace

import feedparser
import pytest

from bd_watch import characterize as ch
from bd_watch.schemas import ScrapedItem, make_item_id, save_records
from bd_watch.scrapers import ladn
from bd_watch.steps.step02_qualify import _load_matrix

_FIXTURES = Path(__file__).parent / "fixtures" / "feeds"


@pytest.fixture(autouse=True)
def _default_matrix(monkeypatch):
    """Pin the default targeting matrix so results do not depend on the shell env."""
    monkeypatch.setenv("TARGETING_MATRIX", "default")


@pytest.fixture
def allowed() -> dict[str, list[str]]:
    """Allowed axis values from the real targeting matrix.

    Returns:
        Output of ``characterize.allowed_values``.
    """
    return ch.allowed_values(_load_matrix())


@pytest.fixture
def items() -> list[ScrapedItem]:
    """The 20 real LADN items captured in the feed fixtures.

    Returns:
        ScrapedItems built from pages 1 and 2.
    """
    entries = []
    for page in (1, 2):
        entries += [ladn._to_entry(e) for e in feedparser.parse(str(_FIXTURES / f"ladn_page{page}.xml")).entries]
    return [ScrapedItem.from_entry(e, "ladn") for e in entries]


class _FakeBackend:
    """Backend returning mock results after applying a tweak, to test validation."""

    def __init__(self, tweak):
        """Store the tweak.

        Args:
            tweak: Function (stage, results) -> results applied to mock output.
        """
        self.tweak = tweak

    def run_batch(self, stage, system, items, schema):
        """Return tweaked mock results.

        Args:
            stage: Stage name.
            system: Ignored.
            items: Batch items.
            schema: Ignored.

        Returns:
            The tweaked results.
        """
        return self.tweak(stage, ch.MockBackend().run_batch(stage, system, items, schema))


# --- matrix → allowed values, prompts, schemas ------------------------------- #

def test_allowed_values_come_from_matrix(allowed):
    """Canonical values of each axis are listed, plus 'other' and 'unknown'."""
    assert "food" in allowed["sector"]
    assert "france" in allowed["geography"]
    assert "marketing" in allowed["contact_function"]
    for values in allowed.values():
        assert values[-2:] == ["other", "unknown"]
        assert "agroalimentaire" not in values  # synonyms never leak in


def test_enrich_schema_enforces_matrix_values(allowed):
    """Axis fields are closed enums matching the matrix; objects are closed."""
    schema = ch.enrich_schema(allowed)
    item = schema["properties"]["signals"]["items"]
    assert item["properties"]["sector"]["enum"] == allowed["sector"]
    assert item["properties"]["contact_function"]["enum"] == allowed["contact_function"]
    assert item["additionalProperties"] is False
    assert set(item["required"]) == set(item["properties"])
    assert "provenance" not in item["properties"]  # set by code, not by the model


@pytest.mark.parametrize("stage", ["triage", "enrich"])
def test_render_prompt_fills_every_marker(stage, allowed):
    """No placeholder survives rendering; the enrich prompt lists the matrix values."""
    text = ch.render_prompt(stage, allowed, ch.sector_guide(_load_matrix()))
    assert "{allowed_" not in text and "{sector_guide}" not in text
    if stage == "enrich":
        assert "`food`" in text and "`north_east_asia`" in text


def test_sector_guide_comes_from_matrix_synonyms():
    """Sector definitions are the matrix synonyms: agencies under tmt, ESN under consulting, tech apart."""
    guide = ch.sector_guide(_load_matrix())
    lines = {line.split("`")[1]: line for line in guide.splitlines()}
    assert "agroalimentaire" in lines["food"]
    assert "agence de publicité" in lines["tmt"] and "logiciel" not in lines["tmt"]
    assert "esn" in lines["consulting"]
    assert "logiciel" in lines["tech"]


# --- stages with the mock backend -------------------------------------------- #

def test_triage_and_enrich_return_one_record_per_item(items, allowed):
    """Every item gets exactly one verdict and one signal, in input order, across batches."""
    verdicts = ch.triage(items, ch.MockBackend(), allowed)
    signals = ch.enrich(items, ch.MockBackend(), allowed, provenance="mock / enrich-v1")

    assert [v.item_id for v in verdicts] == [i.item_id for i in items]
    assert [s.item_id for s in signals] == [i.item_id for i in items]
    assert all(s.provenance == "mock / enrich-v1" for s in signals)


def test_enrich_rejects_value_outside_matrix(items, allowed):
    """A non-canonical axis value (the 'agroalimentaire' bug) is refused."""
    def tweak(stage, results):
        results[0]["sector"] = "agroalimentaire"
        return results

    with pytest.raises(ch.CharacterizationError, match="agroalimentaire"):
        ch.enrich(items[:3], _FakeBackend(tweak), allowed)


@pytest.mark.parametrize("tweak", [
    lambda stage, r: r[1:],                 # an item is missing
    lambda stage, r: r + [r[0]],            # an item is duplicated
    lambda stage, r: r + [{**r[0], "item_id": "nope"}],  # an unknown id appears
])
def test_inconsistent_ids_are_refused(items, allowed, tweak):
    """Missing, duplicated or unknown ids fail loudly instead of misaligning records."""
    with pytest.raises(ch.CharacterizationError, match="item_id mismatch"):
        ch.triage(items[:3], _FakeBackend(tweak), allowed)


# --- Anthropic backend with a fake client ------------------------------------ #

def _fake_client(stop_reason: str, text: str):
    """Build a stand-in for ``anthropic.Anthropic`` returning one canned response.

    Args:
        stop_reason: Value of ``response.stop_reason``.
        text: Text of the single text block.

    Returns:
        An object exposing ``messages.create``.
    """
    response = SimpleNamespace(
        stop_reason=stop_reason,
        content=[SimpleNamespace(type="thinking", thinking=""), SimpleNamespace(type="text", text=text)],
        usage=SimpleNamespace(input_tokens=100, output_tokens=20),
    )
    calls: list[tuple[str, dict]] = []

    def endpoint(name: str):
        """Record which endpoint was called and with which arguments.

        Args:
            name: ``"messages"`` or ``"beta.messages"``.

        Returns:
            A ``create`` function returning the canned response.
        """
        def create(**kwargs):
            calls.append((name, kwargs))
            return response
        return SimpleNamespace(create=create)

    return SimpleNamespace(messages=endpoint("messages"),
                           beta=SimpleNamespace(messages=endpoint("beta.messages")), calls=calls)


def test_anthropic_backend_parses_text_block_after_thinking(items, allowed):
    """The JSON is read from the text block; thinking blocks are skipped; usage is counted."""
    item = items[0]
    text = f'{{"results": [{{"item_id": "{item.item_id}", "keep": true, "reason": "ok"}}]}}'
    backend = ch.AnthropicBackend(client=_fake_client("end_turn", text), models={"triage": "claude-haiku-5-5"})

    verdicts = ch.triage([item], backend, allowed)

    assert verdicts[0].keep is True
    assert backend.usage == {"claude-haiku-5-5": {"input": 100, "output": 20}}
    assert backend.cost_usd() == pytest.approx((100 * 0.10 + 20 * 0.50) / 1e6)


@pytest.mark.parametrize("model, endpoint", [
    ("claude-sonnet-5-5", "beta.messages"),  # server-side refusal fallback on
    ("claude-haiku-5-5", "messages"),        # Haiku 5.5 has no server-side fallback
])
def test_fallbacks_only_on_supported_models(items, allowed, model, endpoint):
    """Sonnet goes through the beta endpoint with fallbacks='default'; Haiku does not."""
    item = items[0]
    text = f'{{"results": [{{"item_id": "{item.item_id}", "keep": true, "reason": "ok"}}]}}'
    client = _fake_client("end_turn", text)

    ch.triage([item], ch.AnthropicBackend(client=client, models={"triage": model}), allowed)

    name, kwargs = client.calls[0]
    assert name == endpoint
    if endpoint == "beta.messages":
        assert kwargs["fallbacks"] == "default"
        assert kwargs["betas"] == ["server-side-fallback-2026-07-01"]
    else:
        assert "fallbacks" not in kwargs


@pytest.mark.parametrize("stop_reason", ["refusal", "max_tokens"])
def test_anthropic_backend_never_degrades_silently(items, allowed, stop_reason):
    """A refusal or a truncated output raises instead of producing empty records."""
    backend = ch.AnthropicBackend(client=_fake_client(stop_reason, ""), models={"triage": "claude-haiku-5-5"})
    with pytest.raises(ch.CharacterizationError, match=stop_reason):
        ch.triage(items[:2], backend, allowed)


# --- CLI end to end with the mock -------------------------------------------- #

def test_cli_writes_outputs_and_one_row_per_item(items, tmp_path, capsys):
    """The CLI writes triage, signals and a comparison CSV with one row per item."""
    items_path = tmp_path / "ladn_test.items.json"
    save_records(items, items_path)

    ch.main([str(items_path), "--backend", "mock", "--audit-drops"])

    for suffix in ("triage.json", "signals.json", "compare.csv"):
        assert (tmp_path / f"ladn_test.{suffix}").exists()
    with (tmp_path / "ladn_test.compare.csv").open(encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))
    assert len(rows) == len(items)
    err = capsys.readouterr().err
    assert "regex :" in err and "LLM   :" in err and "rappel :" in err


# --- live: real call to Haiku 5.5 -------------------------------------------- #

_LIVE_CASES = [
    ("Kelly Beaver accède à la direction générale d'Ipsos", True),
    ("Planet Based Foods Announces CFO Resignation", False),
    ("Arthur Bois nommé Analyste chez Meanings Infra", False),
    ("Yann Gaël Amghar nommé DG de l'Agence régionale de santé Bretagne", True),
    ("Laurent Turpault nommé directeur corporate affairs de Heineken France", True),
]


@pytest.mark.live
def test_live_triage_on_worked_cases(allowed):
    """Haiku 5.5 reproduces the expected keep/drop on the worked cases of the prompt."""
    cases = [ScrapedItem(item_id=make_item_id(t, "live"), provider="live", source="live", title=t,
                         description="", content="", url="", published=None) for t, _ in _LIVE_CASES]
    verdicts = ch.triage(cases, ch.AnthropicBackend(), allowed)
    got = {v.item_id: v.keep for v in verdicts}
    assert [got[c.item_id] for c in cases] == [keep for _, keep in _LIVE_CASES]
