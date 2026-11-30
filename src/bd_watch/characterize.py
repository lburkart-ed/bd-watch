"""Workstream 3 — LLM characterization of scraped items (step 01, stage B).

    ScrapedItem ──B1 triage──▶ TriageVerdict ──B2 enrich (kept only)──▶ EnrichedSignal ──to_trigger──▶ step 02

- B1 triage: cheap keep/drop on title + excerpt, with a reason (drops stay auditable).
- B2 enrich: structured extraction from the full article.

The LLM describes, Python judges: allowed values for the three matrix axes are
injected from targeting_matrix.json into both the prompt and the JSON schema, so
the model cannot return a value step 02 cannot score. Priorities stay in the matrix.

Prompts live in ``src/bd_watch/prompts/`` (one file per stage, reviewable as a diff).

CLI — before/after comparison on a LADN items file:
    uv run python -m bd_watch.characterize data/signals/ladn_<date>.items.json
        [--backend anthropic|mock] [--explain] [--audit-drops] [--threshold 0.5]
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Optional, Protocol

from .config import settings
from .schemas import (
    Confidence,
    EnrichedSignal,
    ScrapedItem,
    Seniority,
    SizeHint,
    TriageVerdict,
    Trigger,
    TriggerType,
    load_records,
    save_records,
)
from .steps.step02_qualify import _load_matrix, qualify

PROMPTS_DIR = Path(__file__).parent / "prompts"
PROMPT_VERSIONS = {"triage": "triage-v1", "enrich": "enrich-v4"}
BATCH_SIZES = {"triage": 25, "enrich": 10}
RESULT_KEYS = {"triage": "results", "enrich": "signals"}
MAX_TOKENS = 16000

# Matrix axis name → EnrichedSignal field
_AXES = {"sector": "sectoriel", "geography": "geographique", "contact_function": "fonctionnel"}
# "other" = clear value absent from the matrix; "unknown" = undeterminable. Both score 0.0.
_EXTRA_VALUES = ["other", "unknown"]

# USD per million tokens (input, output) — used only for the cost line of the summary.
_PRICING = {"claude-haiku-5-5": (0.10, 0.50), "claude-sonnet-5-5": (2.00, 10.00), "claude-opus-5-5": (4.00, 20.00)}

# Models that support server-side refusal fallbacks: on a safety refusal the API
# re-runs the request on a fallback model it picks, instead of failing the batch.
# Claude Haiku 5.5 has no server-side fallback.
_FALLBACK_BETA = "server-side-fallback-2026-07-01"
_FALLBACK_MODELS = {"claude-sonnet-5-5", "claude-opus-5-5"}


class CharacterizationError(RuntimeError):
    """Raised when a model response cannot be turned into valid records."""


# ---------------------------------------------------------------------------
# Matrix → allowed values, prompts, schemas
# ---------------------------------------------------------------------------

def allowed_values(matrix: dict) -> dict[str, list[str]]:
    """List the canonical values the model may return on each matrix axis.

    Args:
        matrix: The ``matrix`` object of targeting_matrix.json (see
            ``step02_qualify._load_matrix``).

    Returns:
        ``{"sector": [...], "geography": [...], "contact_function": [...]}``, each
        list holding the canonical values of P1, P2 and P3 in order, followed by
        ``"other"`` and ``"unknown"``.
    """
    allowed: dict[str, list[str]] = {}
    for field_name, axis in _AXES.items():
        values: list[str] = []
        for level in ("P1", "P2", "P3"):
            for entry in matrix.get(axis, {}).get(level, []):
                if entry["canonical"] not in values:
                    values.append(entry["canonical"])
        allowed[field_name] = values + _EXTRA_VALUES
    return allowed


def sector_guide(matrix: dict) -> str:
    """Describe each sector value with its matrix synonyms, for the enrich prompt.

    The model's sector definitions come from targeting_matrix.json, never from
    hand-written text: when the matrix changes, the prompt follows.

    Args:
        matrix: The ``matrix`` object of targeting_matrix.json.

    Returns:
        One Markdown bullet per canonical sector, e.g.
        ``"    - `food` : agroalimentaire, fmcg, …"``.
    """
    lines = []
    for level in ("P1", "P2", "P3"):
        for entry in matrix.get(_AXES["sector"], {}).get(level, []):
            synonyms = [s for s in entry.get("synonyms", []) if s != entry["canonical"]]
            lines.append(f"    - `{entry['canonical']}` : {', '.join(synonyms)}")
    return "\n".join(lines)


def render_prompt(stage: str, allowed: dict[str, list[str]], guide: str = "") -> str:
    """Load a stage prompt and inject the allowed axis values and sector definitions.

    Uses plain string replacement (not ``str.format``) because the prompts
    contain literal JSON examples with braces.

    Args:
        stage: ``"triage"`` or ``"enrich"``.
        allowed: Output of ``allowed_values``.
        guide: Output of ``sector_guide``; replaces ``{sector_guide}``.

    Returns:
        The system prompt, ready to send.
    """
    text = (PROMPTS_DIR / f"{stage}.md").read_text(encoding="utf-8")
    text = text.replace("{sector_guide}", guide)
    for marker, axis in (("allowed_sectors", "sector"), ("allowed_geographies", "geography"),
                         ("allowed_functions", "contact_function")):
        text = text.replace("{" + marker + "}", ", ".join(f"`{v}`" for v in allowed[axis]))
    return text


def _enum(values: Iterable[str]) -> dict[str, Any]:
    """Build a string-enum JSON schema fragment.

    Args:
        values: Allowed string values.

    Returns:
        ``{"type": "string", "enum": [...]}``.
    """
    return {"type": "string", "enum": list(values)}


def _nullable(schema: dict[str, Any]) -> dict[str, Any]:
    """Allow ``null`` in addition to the given schema.

    Args:
        schema: JSON schema fragment.

    Returns:
        An ``anyOf`` fragment accepting the schema or ``null``.
    """
    return {"anyOf": [schema, {"type": "null"}]}


def _wrap(key: str, properties: dict[str, Any]) -> dict[str, Any]:
    """Wrap per-item properties into the ``{key: [item, ...]}`` response schema.

    Args:
        key: Top-level array key (``"results"`` or ``"signals"``).
        properties: JSON schema properties of one item; all are required.

    Returns:
        The full response schema, closed with ``additionalProperties: false``.
    """
    item = {"type": "object", "properties": properties,
            "required": list(properties), "additionalProperties": False}
    return {"type": "object", "properties": {key: {"type": "array", "items": item}},
            "required": [key], "additionalProperties": False}


def triage_schema() -> dict[str, Any]:
    """JSON schema of the B1 triage response.

    Returns:
        Schema for ``{"results": [{"item_id", "keep", "reason"}, ...]}``.
    """
    return _wrap(RESULT_KEYS["triage"], {
        "item_id": {"type": "string"},
        "keep": {"type": "boolean"},
        "reason": {"type": "string"},
    })


def enrich_schema(allowed: dict[str, list[str]]) -> dict[str, Any]:
    """JSON schema of the B2 enrichment response.

    Axis fields are enums built from the matrix, so non-canonical values such as
    ``"agroalimentaire"`` are impossible by construction.

    Args:
        allowed: Output of ``allowed_values``.

    Returns:
        Schema for ``{"signals": [EnrichedSignal fields except provenance, ...]}``.
    """
    return _wrap(RESULT_KEYS["enrich"], {
        "item_id": {"type": "string"},
        "is_opportunity": {"type": "boolean"},
        "verdict_reason": {"type": "string"},
        "company": {"type": "string"},
        "company_confidence": _enum(c.value for c in Confidence),
        "sector": _enum(allowed["sector"]),
        "geography": _enum(allowed["geography"]),
        "contact_function": _enum(allowed["contact_function"]),
        "trigger_type": _enum(t.value for t in TriggerType if t is not TriggerType.DORMANT_RELATIONSHIP),
        "person_name": _nullable({"type": "string"}),
        "person_title": _nullable({"type": "string"}),
        "seniority": _nullable(_enum(s.value for s in Seniority)),
        "size_hint": _enum(s.value for s in SizeHint),
    })


def _item_payload(stage: str, item: ScrapedItem) -> dict[str, Any]:
    """Select what the model sees of an item at each stage.

    Args:
        stage: ``"triage"`` (title + excerpt only, keeps it cheap) or ``"enrich"``
            (adds the full article, source and date).
        item: The scraped item.

    Returns:
        A JSON-serializable dict.
    """
    payload: dict[str, Any] = {"item_id": item.item_id, "title": item.title, "description": item.description}
    if stage == "enrich":
        payload |= {"content": item.content, "source": item.source, "published": item.published}
    return payload


# ---------------------------------------------------------------------------
# Backends
# ---------------------------------------------------------------------------

class Backend(Protocol):
    """Anything that turns one batch of items into raw result dicts."""

    def run_batch(self, stage: str, system: str, items: list[ScrapedItem],
                  schema: dict[str, Any]) -> list[dict[str, Any]]:
        """Run one model call.

        Args:
            stage: ``"triage"`` or ``"enrich"``.
            system: Rendered system prompt.
            items: Items of the batch.
            schema: JSON schema the response must follow.

        Returns:
            One raw dict per item (not yet validated).
        """
        ...


@dataclass
class AnthropicBackend:
    """Calls the Anthropic Messages API with structured outputs.

    Attributes:
        client: An ``anthropic.Anthropic`` client; built from ``ANTHROPIC_API_KEY``
            when omitted.
        models: Model per stage; defaults to the settings (Haiku 5.5).
        usage: Cumulative ``{"input": n, "output": n}`` tokens per model.
    """

    client: Any = None
    models: dict[str, str] = field(default_factory=lambda: {
        "triage": settings.triage_model, "enrich": settings.enrich_model})
    usage: dict[str, dict[str, int]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        """Build the default client lazily so the mock path never imports the SDK."""
        if self.client is None:
            import anthropic  # noqa: PLC0415

            self.client = anthropic.Anthropic(api_key=settings.anthropic_api_key or None)

    def run_batch(self, stage: str, system: str, items: list[ScrapedItem],
                  schema: dict[str, Any]) -> list[dict[str, Any]]:
        """Send one batch and parse the structured JSON response.

        Args:
            stage: ``"triage"`` or ``"enrich"``.
            system: Rendered system prompt.
            items: Items of the batch.
            schema: JSON schema enforced through ``output_config.format``.

        Returns:
            The list under the stage's result key.

        Models in ``_FALLBACK_MODELS`` are called with server-side refusal
        fallbacks, so a safety refusal is retried on another model by the API;
        the call only fails if the whole fallback chain refuses.

        Raises:
            CharacterizationError: The API failed, the model (or its whole
                fallback chain) refused, the output was truncated, or the
                response is not valid JSON.
        """
        import anthropic  # noqa: PLC0415

        model = self.models[stage]
        payload = json.dumps([_item_payload(stage, i) for i in items], ensure_ascii=False)
        request = dict(
            model=model,
            max_tokens=MAX_TOKENS,
            system=system,
            output_config={"effort": "low", "format": {"type": "json_schema", "schema": schema}},
            messages=[{"role": "user", "content": f"Voici {len(items)} fiches :\n{payload}"}],
        )
        try:
            if model in _FALLBACK_MODELS:
                response = self.client.beta.messages.create(
                    **request, betas=[_FALLBACK_BETA], fallbacks="default")
            else:
                response = self.client.messages.create(**request)
        except anthropic.RateLimitError as exc:
            raise CharacterizationError(f"{stage}: rate limited by the API — retry later") from exc
        except anthropic.APIStatusError as exc:
            raise CharacterizationError(f"{stage}: API error {exc.status_code}: {exc.message}") from exc
        except anthropic.APIConnectionError as exc:
            raise CharacterizationError(f"{stage}: cannot reach the API ({exc})") from exc

        if response.stop_reason in ("refusal", "max_tokens"):
            raise CharacterizationError(
                f"{stage}: model stopped with stop_reason={response.stop_reason!r} on a batch of {len(items)}"
            )
        counts = self.usage.setdefault(model, {"input": 0, "output": 0})
        counts["input"] += response.usage.input_tokens
        counts["output"] += response.usage.output_tokens

        text = next((b.text for b in response.content if b.type == "text"), "")
        try:
            return json.loads(text)[RESULT_KEYS[stage]]
        except (json.JSONDecodeError, KeyError) as exc:
            raise CharacterizationError(f"{stage}: unparseable model output: {text[:200]!r}") from exc

    def cost_usd(self) -> Optional[float]:
        """Estimate the cost of all calls made so far.

        Returns:
            Cost in USD, or None if a model has no known price.
        """
        total = 0.0
        for model, counts in self.usage.items():
            if model not in _PRICING:
                return None
            price_in, price_out = _PRICING[model]
            total += (counts["input"] * price_in + counts["output"] * price_out) / 1_000_000
        return total


class MockBackend:
    """Deterministic offline backend for tests: keeps titles mentioning a nomination."""

    def run_batch(self, stage: str, system: str, items: list[ScrapedItem],
                  schema: dict[str, Any]) -> list[dict[str, Any]]:
        """Return canned results, one per item.

        Args:
            stage: ``"triage"`` or ``"enrich"``.
            system: Ignored.
            items: Items of the batch.
            schema: Ignored.

        Returns:
            Triage: ``keep`` true when the title contains "nomm" or "rejoint".
            Enrich: an opportunity with every axis ``"unknown"``.
        """
        if stage == "triage":
            return [{"item_id": i.item_id,
                     "keep": any(w in i.title.lower() for w in ("nomm", "rejoint")),
                     "reason": "mock"} for i in items]
        return [{"item_id": i.item_id, "is_opportunity": True, "verdict_reason": "mock",
                 "company": "unknown", "company_confidence": "low", "sector": "unknown",
                 "geography": "unknown", "contact_function": "unknown",
                 "trigger_type": "new_appointment", "person_name": None, "person_title": None,
                 "seniority": None, "size_hint": "unknown"} for i in items]


# ---------------------------------------------------------------------------
# Stages
# ---------------------------------------------------------------------------

def _batches(items: list[ScrapedItem], size: int) -> Iterable[list[ScrapedItem]]:
    """Split items into consecutive batches.

    Args:
        items: Items to split.
        size: Maximum batch size.

    Yields:
        Lists of at most ``size`` items.
    """
    for start in range(0, len(items), size):
        yield items[start:start + size]


def _check_ids(stage: str, batch: list[ScrapedItem], results: list[dict[str, Any]]) -> None:
    """Ensure every item of the batch came back exactly once, and nothing else.

    Args:
        stage: Stage name, for the error message.
        batch: Items sent.
        results: Raw results received.

    Raises:
        CharacterizationError: An id is missing, duplicated or unknown.
    """
    sent = [i.item_id for i in batch]
    got = [r.get("item_id") for r in results]
    missing = set(sent) - set(got)
    unknown = set(got) - set(sent)
    duplicated = {i for i in got if got.count(i) > 1}
    if missing or unknown or duplicated:
        raise CharacterizationError(
            f"{stage}: item_id mismatch — missing={sorted(missing)} "
            f"unknown={sorted(map(str, unknown))} duplicated={sorted(duplicated)}"
        )


def validate_signal(signal: EnrichedSignal, allowed: dict[str, list[str]]) -> None:
    """Reject a signal whose axis values are not canonical matrix values.

    Structured outputs already enforce this for the API backend; the check guards
    every other producer (mock, future backends, hand-edited files).

    Args:
        signal: Signal to check.
        allowed: Output of ``allowed_values``.

    Raises:
        CharacterizationError: An axis holds a value outside ``allowed``.
    """
    for axis, values in allowed.items():
        value = getattr(signal, axis)
        if value not in values:
            raise CharacterizationError(f"{signal.item_id}: {axis}={value!r} is not an allowed value")


def triage(items: list[ScrapedItem], backend: Backend, allowed: dict[str, list[str]]) -> list[TriageVerdict]:
    """B1 — decide keep/drop for every item, in batches.

    Args:
        items: Items to triage.
        backend: Model backend.
        allowed: Output of ``allowed_values`` (used to render the prompt).

    Returns:
        One ``TriageVerdict`` per item, in input order.

    Raises:
        CharacterizationError: A batch failed or returned inconsistent ids.
        ValueError: A result holds an invalid field value.
    """
    system = render_prompt("triage", allowed)
    by_id: dict[str, TriageVerdict] = {}
    for batch in _batches(items, BATCH_SIZES["triage"]):
        results = backend.run_batch("triage", system, batch, triage_schema())
        _check_ids("triage", batch, results)
        for r in results:
            by_id[r["item_id"]] = TriageVerdict.from_dict(r)
    return [by_id[i.item_id] for i in items]


def enrich(items: list[ScrapedItem], backend: Backend, allowed: dict[str, list[str]],
           provenance: str = "", guide: str = "") -> list[EnrichedSignal]:
    """B2 — extract structured fields from the full article of every item, in batches.

    Args:
        items: Items to enrich (normally the ones kept by triage).
        backend: Model backend.
        allowed: Output of ``allowed_values``.
        provenance: Recorded on each signal, e.g. ``"claude-haiku-5-5 / enrich-v2"``.
        guide: Sector definitions from ``sector_guide``, injected in the prompt.

    Returns:
        One ``EnrichedSignal`` per item, in input order.

    Raises:
        CharacterizationError: A batch failed, returned inconsistent ids, or an
            axis value outside the matrix.
        ValueError: An enum field holds an invalid value.
    """
    system = render_prompt("enrich", allowed, guide)
    schema = enrich_schema(allowed)
    by_id: dict[str, EnrichedSignal] = {}
    for batch in _batches(items, BATCH_SIZES["enrich"]):
        results = backend.run_batch("enrich", system, batch, schema)
        _check_ids("enrich", batch, results)
        for r in results:
            signal = EnrichedSignal.from_dict({**r, "provenance": provenance})
            validate_signal(signal, allowed)
            by_id[signal.item_id] = signal
    return [by_id[i.item_id] for i in items]


# ---------------------------------------------------------------------------
# Before / after comparison
# ---------------------------------------------------------------------------

_PRIORITY = {1.0: "P1", 0.6: "P2", 0.3: "P3"}


def _score(trigger: Trigger) -> tuple[float, str]:
    """Score a trigger with the real step 02 (no threshold).

    Args:
        trigger: Trigger to score.

    Returns:
        ``(score, priority)`` where priority is P1/P2/P3 or ``"-"`` for 0.0.
    """
    score = qualify([trigger], threshold=0.0)[0].score
    return score, _PRIORITY.get(round(score, 1), "-")


def _regex_row(item: ScrapedItem, characterize_regex) -> dict[str, Any]:
    """Apply the production regex characterization to an item, then score it.

    Args:
        item: Scraped item.
        characterize_regex: Closure from ``rss._build_characterizer``.

    Returns:
        ``before_*`` columns of the comparison CSV.
    """
    c = characterize_regex({"title": item.title, "description": item.description})
    score, prio = _score(Trigger(
        type=TriggerType.NEW_APPOINTMENT, summary=item.title, source_url=item.url,
        date=(item.published or "")[:10], company=c["company"], sector=c["sector"],
        geography=c["geography"], contact_function=c["contact_function"],
    ))
    qualified = c["gate_ok"] and score > 0
    return {"before_gate_ok": c["gate_ok"], "before_company": c["company"], "before_sector": c["sector"],
            "before_score": score if c["gate_ok"] else 0.0, "before_priority": prio if qualified else "-"}


def compare(items: list[ScrapedItem], verdicts: list[TriageVerdict], signals: dict[str, EnrichedSignal],
            threshold: float) -> list[dict[str, Any]]:
    """Build one comparison row per item: regex pipeline vs LLM pipeline.

    Args:
        items: All items.
        verdicts: Triage verdicts, same order as ``items``.
        signals: Enriched signals by ``item_id`` (kept items, plus drops when audited).
        threshold: Step 02 qualification threshold.

    Returns:
        Rows for the comparison CSV, including ``after_qualified`` (kept, opportunity
        and score ≥ threshold) and ``audit_would_qualify`` (dropped but would have).
    """
    from .scrapers.rss import _build_characterizer, load_config  # noqa: PLC0415

    characterize_regex = _build_characterizer(load_config())
    rows = []
    for item, verdict in zip(items, verdicts):
        row: dict[str, Any] = {"title": item.title, "url": item.url, **_regex_row(item, characterize_regex),
                               "after_keep": verdict.keep, "after_triage_reason": verdict.reason}
        signal = signals.get(item.item_id)
        if signal is not None:
            score, prio = _score(signal.to_trigger(item))
            passes = signal.is_opportunity and score >= threshold
            row |= {"after_is_opportunity": signal.is_opportunity, "after_reason": signal.verdict_reason,
                    "after_company": signal.company, "after_sector": signal.sector,
                    "after_geography": signal.geography, "after_function": signal.contact_function,
                    "after_person": signal.person_name or "", "after_title": signal.person_title or "",
                    "after_seniority": signal.seniority.value if signal.seniority else "",
                    "after_size": signal.size_hint.value, "after_score": score, "after_priority": prio,
                    "after_qualified": verdict.keep and passes,
                    "audit_would_qualify": (not verdict.keep) and passes}
        rows.append(row)
    return rows


_CSV_COLUMNS = [
    "title", "url", "before_gate_ok", "before_company", "before_sector", "before_score", "before_priority",
    "after_keep", "after_triage_reason", "after_is_opportunity", "after_reason", "after_company",
    "after_sector", "after_geography", "after_function", "after_person", "after_title", "after_seniority",
    "after_size", "after_score", "after_priority", "after_qualified", "audit_would_qualify",
]


def summarize(rows: list[dict[str, Any]], threshold: float, audited: bool, cost: Optional[float]) -> str:
    """Render the before/after funnel printed at the end of the CLI.

    Args:
        rows: Output of ``compare``.
        threshold: Step 02 threshold used.
        audited: Whether dropped items were also enriched (``--audit-drops``).
        cost: API cost in USD, or None (mock or unknown price).

    Returns:
        A multi-line summary.
    """
    n = len(rows)
    gate = sum(bool(r["before_gate_ok"]) for r in rows)
    before_known = sum(bool(r["before_gate_ok"]) and r["before_sector"] != "unknown" for r in rows)
    before_q = sum(bool(r["before_gate_ok"]) and r["before_score"] >= threshold for r in rows)
    kept = sum(bool(r["after_keep"]) for r in rows)
    opp = sum(bool(r["after_keep"]) and bool(r.get("after_is_opportunity")) for r in rows)
    after_q = sum(bool(r.get("after_qualified")) for r in rows)
    lines = [
        f"[characterize] {n} fiches — seuil step 02 = {threshold}",
        f"  regex : {n} → gate {gate} → secteur connu {before_known} → qualifiés {before_q}",
        f"  LLM   : {n} → gardés {kept} → opportunités {opp} → qualifiés {after_q}",
    ]
    if audited:
        missed = sum(bool(r.get("audit_would_qualify")) for r in rows)
        lines.append(f"  rappel : {n - kept} rejetées par le tri, dont {missed} auraient été qualifiées")
    if cost is not None:
        lines.append(f"  coût API : ~{cost:.4f} $")
    return "\n".join(lines)


def main(argv: Optional[list[str]] = None) -> None:
    """Run B1 + B2 on an items file and write the before/after comparison.

    Writes next to the input: ``<stem>.triage.json``, ``<stem>.signals.json`` and
    ``<stem>.compare.csv`` (UTF-8 with BOM for Excel), then prints the funnel.

    Args:
        argv: Command-line arguments (defaults to ``sys.argv[1:]``). Positional
            ``items`` path; options ``--backend`` (anthropic | mock, default
            anthropic), ``--explain`` (print rendered prompts, no call),
            ``--audit-drops`` (also enrich dropped items to measure recall),
            ``--threshold`` (step 02 threshold, default 0.5).
    """
    parser = argparse.ArgumentParser(description="LLM characterization — before/after comparison")
    parser.add_argument("items", type=Path, help="ScrapedItem JSON file (e.g. data/signals/ladn_<date>.items.json)")
    parser.add_argument("--backend", choices=["anthropic", "mock"], default="anthropic")
    parser.add_argument("--explain", action="store_true")
    parser.add_argument("--audit-drops", action="store_true")
    parser.add_argument("--threshold", type=float, default=0.5)
    args = parser.parse_args(argv)

    matrix = _load_matrix()
    allowed, guide = allowed_values(matrix), sector_guide(matrix)
    if args.explain:
        for stage in ("triage", "enrich"):
            print(f"===== {stage} ({PROMPT_VERSIONS[stage]}) =====\n{render_prompt(stage, allowed, guide)}\n")
        return

    items = load_records(ScrapedItem, args.items)
    backend: Backend = AnthropicBackend() if args.backend == "anthropic" else MockBackend()
    model = settings.enrich_model if args.backend == "anthropic" else "mock"

    verdicts = triage(items, backend, allowed)
    keep = {v.item_id for v in verdicts if v.keep}
    to_enrich = items if args.audit_drops else [i for i in items if i.item_id in keep]
    signals = enrich(to_enrich, backend, allowed, provenance=f"{model} / {PROMPT_VERSIONS['enrich']}",
                     guide=guide)

    stem = args.items.with_name(args.items.name.removesuffix(".items.json"))
    save_records(verdicts, stem.with_suffix(".triage.json"))
    save_records(signals, stem.with_suffix(".signals.json"))
    rows = compare(items, verdicts, {s.item_id: s for s in signals}, args.threshold)
    csv_path = stem.with_suffix(".compare.csv")
    with csv_path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=_CSV_COLUMNS)
        writer.writeheader()
        writer.writerows(rows)

    cost = backend.cost_usd() if isinstance(backend, AnthropicBackend) else None
    print(f"\n{summarize(rows, args.threshold, args.audit_drops, cost)}\n  -> {csv_path}", file=sys.stderr)


if __name__ == "__main__":
    main()
