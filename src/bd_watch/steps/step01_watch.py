"""Step 01 — Watch.

Scan CRM, client news and the sector press; emit raw Triggers.

Owner: Benjamin
Inputs:  none (pulls from configured sources via config)
Outputs: list[Trigger]

Sources currently wired:
- Google News RSS (nominations) — always active, requires feedparser + pyyaml
- Press / M&A / data (Google News + actusnews) — always active, see scrapers/press.py
- MergerMarket (Playwright scraper) — disabled unless MERGERMARKET_ENABLED=true
  AND MERGERMARKET_URL are both set in .env
"""

from __future__ import annotations

from ..config import settings
from ..schemas import RawSignal, Salience, Trigger, TriggerType


# --------------------------------------------------------------------------- #
# RawSignal → Trigger conversion
# --------------------------------------------------------------------------- #

_APPOINTMENT_KEYWORDS = [
    "appoint", "appointed", "appointment", "named", "promoted",
    "joins as", "new ceo", "new cfo", "new cdo", "new coo", "new cso", "new chro",
    "nomination", "nommé", "prend la direction", "rejoint",
]
_FUNDING_KEYWORDS = [
    "funding", "raises", "series", "capital raise", "backed",
    "seed financing", "investment round", "levée de fonds",
]


def _infer_trigger_type(text: str) -> TriggerType:
    t = text.lower()
    if any(kw in t for kw in _APPOINTMENT_KEYWORDS):
        return TriggerType.NEW_APPOINTMENT
    if any(kw in t for kw in _FUNDING_KEYWORDS):
        return TriggerType.FUNDING_ROUND
    return TriggerType.PRESS_ARTICLE


def _raw_to_trigger(sig: RawSignal) -> Trigger:
    return Trigger(
        type=_infer_trigger_type(sig.trigger),
        summary=sig.trigger,
        source_url=sig.url,
        date=sig.date,
        company=sig.company,
        sector=sig.sector,
        geography=sig.geography,
        contact_function=sig.contact_function,
        salience=Salience.HIGH,
    )


# --------------------------------------------------------------------------- #
# Source collectors
# --------------------------------------------------------------------------- #

def _from_mergermarket() -> list[RawSignal]:
    if not settings.mergermarket_enabled or not settings.mergermarket_url:
        return []
    from ..scrapers.mergermarket import scrape  # noqa: PLC0415
    return scrape(
        settings.mergermarket_url,
        settings.chrome_profile_dir,
        filter_relevant=False,
        sector_override="food",
    )


def _from_rss() -> list[RawSignal]:
    from ..scrapers.rss import fetch_nominations, load_config  # noqa: PLC0415
    config = load_config()
    return fetch_nominations(config, lookback_hours=settings.rss_lookback_hours)


def _from_press() -> list[RawSignal]:
    from ..scrapers.press import fetch_press_signals  # noqa: PLC0415
    from ..scrapers.rss import load_config  # noqa: PLC0415
    return fetch_press_signals(load_config(), lookback_hours=settings.rss_lookback_hours)


# --------------------------------------------------------------------------- #
# Public API
# --------------------------------------------------------------------------- #

def detect_triggers() -> list[Trigger]:
    """Return candidate reasons to reach out from all configured sources.

    Returns an empty list when no source yields anything. We deliberately do NOT
    synthesise a placeholder signal: every SKILL.md in this repo promises "never
    invent a signal", and a fabricated trigger would flow all the way to a drafted
    message about a company that does not exist. An empty result is the honest
    answer — the caller reports "no signal found" and offers to widen the window.
    """
    signals: list[RawSignal] = []
    signals += _from_mergermarket()
    signals += _from_rss()
    signals += _from_press()

    return [_raw_to_trigger(s) for s in signals]
