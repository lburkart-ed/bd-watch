"""Shared data contracts that flow between pipeline steps.

These are the interfaces between teammates. Keep them stable; if you need to change
one, flag it so the owners of neighbouring steps can adapt.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, ClassVar, Optional, TypeVar


class TriggerType(str, Enum):
    PRESS_ARTICLE = "press_article"
    NEW_APPOINTMENT = "new_appointment"
    DORMANT_RELATIONSHIP = "dormant_relationship"
    FUNDING_ROUND = "funding_round"
    NEW_REGULATION = "new_regulation"
    EVENT = "event"


class Salience(str, Enum):
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


class Relationship(str, Enum):
    COLD = "cold"
    WARM = "warm"
    DORMANT = "dormant"
    EXISTING_CLIENT = "existing_client"


class Confidence(str, Enum):
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


class Seniority(str, Enum):
    """Level of the person named in a signal — filterable, unlike the free-text title."""

    C_LEVEL = "c_level"
    VP = "vp"
    DIRECTOR = "director"
    MANAGER = "manager"
    OTHER = "other"


class SizeHint(str, Enum):
    """Best-effort company size guessed from the article (not reliable from a headline)."""

    LARGE = "large"
    MID = "mid"
    SMALL = "small"
    UNKNOWN = "unknown"


# --- Step 01 raw output (file / JSONL format) -------------------------------- #
@dataclass
class RawSignal:
    """Raw signal produced by a scraper, written to signals_output.jsonl.

    LEGACY — mixes scraped facts with regex guesses. Superseded by ``ScrapedItem``
    (facts) + ``EnrichedSignal`` (LLM verdict); ``rss.py``, ``press.py`` and
    ``mergermarket.py`` still produce it until workstream 2 migrates them.
    """

    company: str
    sector: str           # canonical from targeting_matrix: "food" | "retail" | … | "unknown"
    geography: str        # "france" | "noram" | "north_east_asia" | … | "unknown"
    contact_function: str # "supply_chain" | "marketing" | … | "unknown"
    trigger: str          # short description of the signal
    source: str           # "MergerMarket" | "Les Echos" | …
    date: str             # ISO yyyy-mm-dd
    url: str = ""         # source URL (optional)


# --- Step 01 → 02 ----------------------------------------------------------- #
@dataclass
class Trigger:
    """A detected reason to reach out (from CRM / news / press)."""

    type: TriggerType
    summary: str
    source_url: str
    date: str  # ISO yyyy-mm-dd
    company: str
    # The three matrix axes. Default to "unknown" because not every producer knows
    # them: the news path (step 01) fills them in, while the CRM/activation path
    # (feeders.py) has no sector/geo/function on a deal row and never goes through
    # the matrix. "unknown" is a first-class value here — step 02 scores it 0.0.
    sector: str = "unknown"           # "food" | "retail" | … | "unknown"
    geography: str = "unknown"        # "france" | "noram" | … | "unknown"
    contact_function: str = "unknown" # "marketing" | "it" | … | "unknown"
    salience: Salience = Salience.MEDIUM
    # Person named in the signal (e.g. the appointee). Lets step 03 resolve this
    # person directly instead of searching for a plausible contact.
    person_name: Optional[str] = None
    person_title: Optional[str] = None


# --- Step 01 staged contracts: A. collect → B1 triage → B2 enrich → C. qualify #
#
# Each stage writes a JSON file of these records, so any stage can be re-run,
# inspected or replaced without re-fetching. Facts (ScrapedItem) and inferences
# (TriageVerdict, EnrichedSignal) are kept apart and joined on ``item_id``.

_R = TypeVar("_R", bound="_Record")


class _Record:
    """Mixin: JSON-friendly ``to_dict`` / ``from_dict`` for the staged contracts.

    Subclasses list their enum-typed fields in ``_enum_fields`` so values are
    written as plain strings and rebuilt (and validated) on load.
    """

    _enum_fields: ClassVar[dict[str, type[Enum]]] = {}

    def to_dict(self) -> dict[str, Any]:
        """Serialize the record to a JSON-compatible dict.

        Returns:
            A dict with one key per dataclass field; enum members are replaced
            by their string value.
        """
        data = asdict(self)  # type: ignore[call-overload]
        for name in self._enum_fields:
            if isinstance(data.get(name), Enum):
                data[name] = data[name].value
        return data

    @classmethod
    def from_dict(cls: type[_R], data: dict[str, Any]) -> _R:
        """Rebuild a record from a dict produced by ``to_dict`` (or a JSON file).

        Unknown keys are ignored so older readers survive newer files.

        Args:
            data: Mapping of field name to value.

        Returns:
            An instance of the calling class.

        Raises:
            ValueError: An enum field holds a value outside its allowed set.
            TypeError: A required field is missing.
        """
        known = {f.name for f in fields(cls)}  # type: ignore[arg-type]
        kwargs = {k: v for k, v in data.items() if k in known}
        for name, enum_cls in cls._enum_fields.items():
            if kwargs.get(name) is not None:
                kwargs[name] = enum_cls(kwargs[name])
        return cls(**kwargs)


_NON_WORD = re.compile(r"[^\w\s]")
_SPACES = re.compile(r"\s+")


def _normalize_title(title: str) -> str:
    """Normalize a title for stable hashing.

    Args:
        title: Raw article title.

    Returns:
        The title lower-cased, without accents or punctuation, with whitespace
        collapsed to single spaces.
    """
    no_accents = unicodedata.normalize("NFKD", title).encode("ascii", "ignore").decode()
    no_punct = _NON_WORD.sub(" ", no_accents.lower())
    return _SPACES.sub(" ", no_punct).strip()


def make_item_id(title: str, provider: str) -> str:
    """Compute the stable identifier of a scraped item.

    The same article from the same provider always gets the same id across runs
    (basis for the future "already seen" store), whatever its case, accents,
    punctuation or spacing.

    Args:
        title: Article title.
        provider: Source family, e.g. ``"ladn"`` or ``"google_news"``.

    Returns:
        A 12-character hexadecimal SHA-1 prefix.
    """
    key = f"{provider}|{_normalize_title(title)}"
    return hashlib.sha1(key.encode("utf-8")).hexdigest()[:12]


def _struct_time_to_iso(published_parsed: Any) -> Optional[str]:
    """Convert a feedparser ``published_parsed`` value to an ISO 8601 UTC string.

    Args:
        published_parsed: A ``time.struct_time`` (or 6+ item tuple), or None.

    Returns:
        The ISO datetime string, or None when the value is missing or invalid.
    """
    if not published_parsed:
        return None
    try:
        return datetime(*published_parsed[:6], tzinfo=timezone.utc).isoformat()
    except (TypeError, ValueError):
        return None


@dataclass
class ScrapedItem(_Record):
    """A. Collect output — what was fetched, facts only, nothing inferred."""

    item_id: str          # stable id, see make_item_id
    provider: str         # "ladn" | "google_news" | "actusnews" | …
    source: str           # human-readable feed name, e.g. "LADN - Nominations"
    title: str
    description: str      # cleaned excerpt
    content: str          # full article text, "" when the source has none
    url: str
    published: Optional[str]  # ISO 8601 from the feed, None if undated
    author: str = ""

    @classmethod
    def from_entry(cls, entry: dict[str, Any], provider: str) -> "ScrapedItem":
        """Build an item from a feed entry dict.

        Accepts the entry shape produced by ``rss._fetch_feed`` and
        ``ladn._to_entry``; keys absent from simpler sources (``content``,
        ``author``) fall back to empty strings.

        Args:
            entry: Feed entry with at least ``title`` and ``url``.
            provider: Source family recorded on the item and used in its id.

        Returns:
            The corresponding ``ScrapedItem``.
        """
        title = entry.get("title", "")
        return cls(
            item_id=make_item_id(title, provider),
            provider=provider,
            source=entry.get("source", provider),
            title=title,
            description=entry.get("description", ""),
            content=entry.get("content", ""),
            url=entry.get("url", ""),
            published=_struct_time_to_iso(entry.get("published_parsed")),
            author=entry.get("author", ""),
        )


@dataclass
class TriageVerdict(_Record):
    """B1. Triage output — keep or drop, with the reason (drops stay auditable)."""

    item_id: str
    keep: bool
    reason: str


@dataclass
class EnrichedSignal(_Record):
    """B2. Enrichment output — the model's structured verdict on one item.

    ``sector``, ``geography`` and ``contact_function`` must be canonical values
    of targeting_matrix.json (e.g. ``"food"``, not ``"agroalimentaire"``) or
    ``"unknown"``; that check belongs to the characterization step.
    """

    item_id: str                    # joins back to the ScrapedItem
    is_opportunity: bool
    verdict_reason: str
    company: str                    # "unknown" when not found
    company_confidence: Confidence
    sector: str                     # matrix axis 1
    geography: str                  # matrix axis 2
    contact_function: str           # matrix axis 3: function the signal concerns
    trigger_type: TriggerType
    person_name: Optional[str] = None
    person_title: Optional[str] = None      # free-text job title
    seniority: Optional[Seniority] = None   # filterable level
    size_hint: SizeHint = SizeHint.UNKNOWN
    provenance: str = ""            # e.g. "claude-haiku-5-5 / enrich-v1"

    _enum_fields: ClassVar[dict[str, type[Enum]]] = {
        "company_confidence": Confidence,
        "trigger_type": TriggerType,
        "seniority": Seniority,
        "size_hint": SizeHint,
    }

    def to_trigger(self, item: ScrapedItem) -> Trigger:
        """Convert to the ``Trigger`` consumed by step 02, unchanged.

        Args:
            item: The ``ScrapedItem`` this signal was derived from; supplies the
                title, URL and date.

        Returns:
            A ``Trigger`` carrying the matrix axes, the company and the person.

        Raises:
            ValueError: ``item`` is not the item this signal refers to.
        """
        if item.item_id != self.item_id:
            raise ValueError(f"item_id mismatch: signal {self.item_id!r} vs item {item.item_id!r}")
        return Trigger(
            type=self.trigger_type,
            summary=item.title,
            source_url=item.url,
            date=(item.published or "")[:10],
            company=self.company,
            sector=self.sector,
            geography=self.geography,
            contact_function=self.contact_function,
            person_name=self.person_name,
            person_title=self.person_title,
        )


def save_records(records: list[_Record], path: Path) -> None:
    """Write a list of staged records to a JSON file.

    Args:
        records: ``ScrapedItem`` / ``TriageVerdict`` / ``EnrichedSignal`` instances.
        path: Destination file; parent directories are created if missing.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = [r.to_dict() for r in records]
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def load_records(cls: type[_R], path: Path) -> list[_R]:
    """Read a JSON file written by ``save_records``.

    Args:
        cls: Record class to rebuild, e.g. ``ScrapedItem``.
        path: JSON file containing a list of records.

    Returns:
        The records, in file order.

    Raises:
        ValueError: An enum field holds an unknown value.
    """
    data = json.loads(path.read_text(encoding="utf-8"))
    return [cls.from_dict(d) for d in data]


# --- Step 02 → 03 ----------------------------------------------------------- #
@dataclass
class QualifiedTrigger:
    """A trigger that passed scoring and is worth acting on."""

    trigger: Trigger
    score: float  # 0..1
    reason: str  # why it's worth acting on


# --- Step 03 → 04 ----------------------------------------------------------- #
@dataclass
class ContactProfile:
    """The right person to contact and what we know about them."""

    full_name: str
    title: str
    company: str
    seniority: str  # C-level | VP | Director | Manager
    language: str  # "fr" | "en"
    relationship: Relationship
    linkedin_url: Optional[str] = None
    last_interaction: Optional[str] = None
    known_priorities: list[str] = field(default_factory=list)


@dataclass
class EmertonAssets:
    """Credentials / proof points / sender info used to draft (from the assets base)."""

    relevant_offer: str
    proof_points: list[str]
    sender_name: str
    sender_title: str
    sender_email: str
    credentials_url: Optional[str] = None


@dataclass
class StyleReference:
    """Past messages + tone used to calibrate the draft."""

    tone: str = "professional, direct, warm, no salesy jargon"
    past_messages: list[str] = field(default_factory=list)


@dataclass
class DraftRequest:
    """Everything step 04 needs to draft a message.

    ``contact`` carries the shared deal context (company, role, relationship, language).
    ``recipients`` lists the individual people on the deal: the email is one shared
    message greeting all of them, while LinkedIn is sent 1-to-1, one message per name.
    Defaults to the single contact when not set explicitly.
    """

    trigger: Trigger
    contact: ContactProfile
    assets: EmertonAssets
    style: StyleReference = field(default_factory=StyleReference)
    recipients: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        if not self.recipients:
            self.recipients = [self.contact.full_name]


# --- Step 04 → 05 ----------------------------------------------------------- #
@dataclass
class Email:
    subject: str
    body: str
    cta: str


@dataclass
class LinkedInDraft:
    """A 1-to-1 LinkedIn message for a single recipient."""

    recipient: str
    message: str


@dataclass
class OutreachDraft:
    """The drafted outputs plus review metadata.

    One shared ``email`` addressed to all recipients; ``linkedin`` holds one message
    per recipient (LinkedIn is strictly 1-to-1).
    """

    email: Email
    linkedin: list[LinkedInDraft]
    rationale: str
    confidence: str  # high | medium | low
    flags: list[str] = field(default_factory=list)


# --- Step 05 ---------------------------------------------------------------- #
@dataclass
class ReviewedOutreach:
    """Final decision after guardrails."""

    draft: OutreachDraft
    decision: str  # "auto_send" | "human_review" | "discard"
    notes: str = ""
