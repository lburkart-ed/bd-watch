# Plan — Make Steps 01 (Watch) + 02 (Qualify) solid

> **Status:** approved 2026-09-02, implementation not started.
> Restored to the repo 2026-10-22 so the team (in particular Loïc, who last worked on this in June)
> has a single shared reference. Nothing here has been built yet.

## Context

`bd-watch` came out of a hackathon. Steps 01+02 run, but a live run on 2026-09-02 produced **11
"qualified" signals from 2996 fetched articles, of which ~4 were real opportunities and only 2 carried a
company name** the downstream steps could use. The failures are structural, not incidental:

- **Characterization depends on hand-written dictionaries.** `company_sector_map` has **447 entries**;
  any company outside it gets `sector=unknown` → scores 0.0 → dropped. The dict size caps the reachable
  prospect universe. `_KEYWORD_TO_FUNCTION` (26 entries) has the same problem.
- **Non-canonical output.** `_detect_dimension()` returns the *matched keyword*, not the canonical value
  (`agroalimentaire`, `boissons`, `français` instead of `food`, `france`), violating the signal contract
  that steps 03/04 consume.
- **No notion of "is this an opportunity."** A CFO *resignation*, a regional *public health agency*
  appointment and a *casino* takeover all passed.
- **The sector-bypass rewards extraction failure.** `score = 1.0 if sector==P1 else min(...)` means a
  food signal with `function=unknown` scores the **maximum**, so broken extraction sorts to the top.
- **The functional axis doesn't discriminate**: `fonctionnel` is `P1=10, P2=0, P3=0` — every known
  function scores 1.0. It is really a "did extraction succeed?" check.
- **No dedup across outlets** (same nomination twice), opaque Google News redirect URLs that step 03
  cannot scrape, no funnel instrumentation, and a 5-minute test suite that hits the live network.

**Outcome wanted:** steps 01+02 produce a clear, structured, reproducible weekly watchlist of **5–30
actionable signals**, ready to hand to step 03, on a repo that follows sane practices.

### Measured funnel (2026-09-02, real numbers — not estimates)

Measured on live feeds before writing this plan, because the cost of the LLM step depends entirely on it:

| Stage | Count | Note |
|---|---|---|
| Fetched (49 queries + 2 direct feeds, 60-day lookback) | **2996** | |
| After URL dedup | ~2700 | URL dedup removes only **~8%** |
| After content dedup (normalized title) | ~2650 | a further **~3%** — queries return genuinely different articles, not the same ones |
| After the regex gate | **~2400** | gate pass rate measured at **89.6%** |
| Qualified | 11 | of which ~4 real opportunities |

**The regex gate is tautological and must go.** The queries are already nomination-shaped
("nomination directeur France"), so asking "is this a nomination?" afterwards filters almost nothing.
There is no cheap pre-filter in the current design — a naive port would send ~2400 candidates to the LLM.

### How volume is actually controlled — in plain words

Three separate things, often confused. Fetching is **not** one of them:

- **Fetch time is fixed at ~7 minutes** no matter what we configure. It's 51 feeds fetched one at a time
  with a 1.2s politeness delay. Changing the lookback does *not* make fetching faster — the date filter
  is applied *after* each feed is downloaded.
- **Lookback** = how far back in time we keep articles. Today 60 days. It decides how many articles
  survive the date filter, so it only sets the size of the **first** run.
- **Seen store** = a small file (`data/signals/seen.json`) remembering which headlines we already
  characterized, by fingerprint. Next run skips them, so **we never pay the LLM twice for the same
  article**. Without it, every weekly run re-processes the entire 60-day window — which is what happens
  today.
- **Hard cap** = a safety brake. `--max-candidates N`: if a run collects 5000 candidates it **stops and
  tells you** rather than quietly sending them all to the LLM. Not a filter; a guard against a surprise
  bill or a blown context window.

**Consequence — 14 days would be wrong at the start.** Once the seen store exists, the lookback stops
mattering for cost: a 60-day window costs the same as a 14-day one, because the extra 46 days are
already known. So:

| Run | Lookback | Candidates to the LLM | Notes |
|---|---|---|---|
| **First run (backfill)** | **generous — 60–90 days**, plus LADN's 17 pages of history | ~2400–3000 | One-off. Seeds the seen store and gives a real corpus to judge quality and tune the threshold against. Use the API backend. |
| **Every run after** | keep it generous (60 days is fine) | **~300–600** | Only genuinely new articles. The generous window is just a safety margin so nothing is missed if a run fails. |

**Two-stage LLM cascade** handles what's left: stage 1 is cheap triage over all candidates with a
deliberately tiny output (`keep` + sector guess); stage 2 does full extraction only on survivors. Output
tokens dominate cost, so a minimal stage-1 output is what makes even the backfill affordable.

### Runtime — the LLM is not the bottleneck, fetching is

Measured on real feed entries: **56 tokens per candidate** (mean 198 chars of title + description).

| | Candidates | Input tokens | Triage requests (batch 50) | Enrich requests (batch 20) | LLM wall-clock |
|---|---|---|---|---|---|
| **Backfill** | ~2400 | ~135k | 48 | ~15 | ~3–6 min sequential, **<1 min at 5-way concurrency** |
| **Weekly** | ~500 | ~28k | 10 | ~3 | **well under a minute** |

Compare to the **fixed ~7 minutes of fetching**. The LLM step does not dominate a run at either scale —
the 51 sequential feed fetches do. Requirements: batch candidates per request, bound concurrency, and
report elapsed time per stage in the funnel report.

For the in-session backend, the weekly delta is ~28k tokens — an ordinary read. The 135k backfill is
feasible in-session but slow, so the API backend is the recommended path for that one-off run.

**Cost** (~2400-candidate backfill): Haiku triage ≈ **$0.20**, plus stage-2 on ~300 survivors ≈ **$0.15**
→ **under $0.40 for the whole 60-day cold start**; a weekly run is roughly a tenth of that.

### Recall — where signal could be lost, and where it is gained

Does this control cost us pertinent data? Net **no — recall goes up** — but there is one new risk that
must be measured rather than assumed.

**Gains (more signal than today):**

1. **Deleting the regex gate recovers ~10%** of fetched entries dropped today (measured 89.6% pass rate),
   including nominations phrased outside the 17 hardcoded patterns.
2. **LLM company extraction** replaces two regexes that fail ~45% of the time. Today `company=unknown`
   → the 447-entry dict lookup fails → `sector=unknown` → score 0.0 → **silently dropped**. Probably the
   largest current recall loss. *Honest caveat: we cannot size it yet — there is no instrumentation. The
   funnel report will reveal it on the first run.*
3. **LADN** adds ~4/week of near-100%-precision signal, plus 10 months of backfill.
4. **Canonical values** end losses where `agroalimentaire` failed to match `food`.

**No change:** lookback stays 60 days. The **seen store drops nothing** — it skips *re-characterizing*
what was already judged; the verdicts stay in the artifact. The **hard cap fails loudly**, never
truncates silently.

**The one new risk: stage-1 triage.** The only place a good signal could be dropped invisibly. Three
mitigations, all required:

- **Bias the triage prompt to recall**: "when in doubt, keep." A false keep costs a fraction of a cent in
  stage 2; a false drop is permanent and invisible. The asymmetry is ~1000:1, so the prompt must say so.
- **Never discard a drop.** Every rejected candidate is written to the artifact with its reason, so drops
  are auditable instead of vanishing.
- **Measure it (verification gate):** on the backfill, run stage 2 on a random sample of ~100 *dropped*
  candidates and count how many would have qualified. Above a few percent → the triage prompt is wrong
  and gets retuned before the pipeline is trusted. Turns "did we miss things?" into a number.

### Decisions taken (2026-09-02)

- Cross-sector, not food-only. Sector axis stays as a *priority weighting*; the company→sector dict dies.
- Characterization moves to an LLM. The "is this an opportunity" judgement lives in the **prompt**, not code.
- **Option B**: LLM characterizes → Python scores. The matrix stays the single, deterministic source of truth.
- Primary backend is **Claude-in-the-skill** (no API key, no per-seat cost) for the **weekly delta**; the
  one-off **backfill** goes through the API backend because ~135k tokens is a lot for one session.
  `ANTHROPIC_API_KEY` is empty but `DATABRICKS_*` are populated, so the API path works today.
- Keep all existing feeds; **add LADN**; stay easy to extend.
- Weekly + on-demand. Nomination yes / resignation no / public sector ok / no micro-caps / seniority judged.
- Consolidate the three overlapping CLIs into one.

---

## Target architecture

Three phases, three artifacts. Deterministic code and model judgement are strictly separated.

```
A. COLLECT  (Python, no LLM, deterministic)
   providers → entries → date filter → dedup → seen-store diff → candidates.json
   the seen-store diff is what keeps repeat runs cheap; there is no regex gate (it doesn't work)

B. CHARACTERIZE  (LLM, two-stage cascade, pluggable backend, shared prompt files)
   B1 triage  : candidates.json → keep/drop + sector guess     (cheap model, minimal output)
   B2 enrich  : survivors only  → full EnrichedSignal          (better model, rich output)
   → signals.json
     backend 1: Claude in the skill session   (default — no key, no per-seat cost)
     backend 2: Databricks / Anthropic API    (for cron; DATABRICKS_* are already populated)
     backend 3: mock                          (tests)

C. QUALIFY  (Python, no LLM, deterministic)
   signals.json → matrix scoring → qualified.json + funnel_report.json
```

Every arrow is a JSON file on disk, so any phase can be re-run, inspected, diffed, or replaced without
touching the others — and the cron path and the skill path produce **identical** step-C output.

---

## Workstream 1 — Contracts & structured output

**Files:** `src/bd_watch/schemas.py`

Split the single `RawSignal` (which today conflates "what we fetched" with "what we inferred") into two:

```python
@dataclass
class Candidate:        # phase A output — facts only, nothing inferred
    candidate_id: str   # stable hash: normalized(title) + provider
    title: str
    description: str
    url: str
    source: str         # feed / outlet name
    provider: str       # google_news | actusnews | ladn | ...
    published: str      # ISO date from the feed's real pubDate

@dataclass
class EnrichedSignal:   # phase B output — the model's structured verdict
    candidate_id: str           # echoed back, used to join to the Candidate
    is_opportunity: bool
    verdict_reason: str         # why kept / why rejected
    company: str
    company_confidence: str     # high | medium | low
    sector: str                 # canonical (from the matrix enum)
    geography: str              # canonical
    contact_function: str       # canonical
    trigger_type: str           # maps to TriggerType
    person_name: str | None     # NEW
    person_title: str | None    # NEW
    seniority: str | None       # C-level | VP | Director | Manager
    size_hint: str              # large | mid | small | unknown
```

`EnrichedSignal → Trigger` conversion then feeds the **existing** `step02_qualify.qualify()` unchanged.

**Why `person_name` matters for integration:** `identify_contact` already branches on
`SignalInput.context.named_person` — when set, it skips the Lusha search and resolves the named person
directly (`identify_contact/pipeline.py:58-73`). Today that field is always empty because step 01
discards the person named in the headline. Extracting it turns step 03 from "search for a plausible
person" into "resolve this person" — a large accuracy win for free. This is the single most valuable
integration change in the plan.

---

## Workstream 2 — Source layer

**Files:** new `src/bd_watch/scrapers/sources.py`; refactor `rss.py`, `press.py`;
`triggers_module/targeting_config.yaml`

1. **Unify the provider registry.** `rss.py` and `press.py` today run two parallel fetch loops with
   duplicated dedup / date / company logic. Extend the existing `_PRESS_PROVIDERS` pattern
   (`press.py:116`) into one registry covering nominations *and* press. Reuse `_fetch_feed`,
   `_parse_date`, `_is_recent`, `_strip_html` from `rss.py` as-is — they work.
2. **Add the LADN provider**, with pagination: `?paged=N` is honoured — **170 unique entries over 17+
   pages, back to Nov 2025, ~4.2/week**. Supports both a normal poll and a one-off backfill.
3. **Delete the regex gate** (`_build_nomination_regex`, `_build_role_regex`, `_is_press_signal`).
   Measured at 89.6% pass — it filters nothing because the queries already did that job, and it is what
   lets the resignation / public-agency / casino cases through. Keep only *structural* rejects: no title,
   no usable date, malformed entry. Relevance filtering moves entirely to stage B1.
4. **Dedup + seen store — the real volume control.** Content key = `normalized(title)` with the trailing
   outlet suffix stripped (`"… - Zepros Rest"`), so the same nomination from two outlets collapses.
   Persist `candidate_id → first_seen` in `data/signals/seen.json` (gitignored) so a weekly run only
   characterizes genuinely new candidates. Dedup alone is modest (~11%); the seen store is what turns a
   2996-candidate cold start into ~300–600/week steady state. Add `--lookback-days` (default **60**, i.e.
   unchanged — the seen store, not the window, controls cost) and `--max-candidates` (hard cap, fails
   loudly rather than truncating silently).
5. **Delete** `_extract_company`, `_extract_company_press`, `_detect_dimension`,
   `_lookup_company_sector`, and the 447-entry `company_sector_map`. The LLM replaces all of it.
6. Fix `_is_recent` keeping undated entries (`rss.py:178`) and stop stashing metadata as private attrs on
   the dataclass (`sig._matched_roles` etc.) — silently lost in the conversion today. They become real
   `Candidate` fields.

---

## Workstream 3 — Characterization (the LLM step)

**Files:** new `src/bd_watch/characterize.py`, new `src/bd_watch/prompts/triage_signal.md`,
new `src/bd_watch/prompts/characterize_signal.md`

**Two stages**, because the measured funnel gives no cheap deterministic pre-filter:

| Stage | Input | Output | Model | Why |
|---|---|---|---|---|
| **B1 triage** | all candidates (~2400 cold / ~400 weekly) | `candidate_id`, `keep`, `sector_guess`, one-line reason | cheap (Haiku) | Output is tiny, so cost stays input-bound. Kills the resignation / public-agency / micro-cap / junior-hire noise. |
| **B2 enrich** | survivors only (~300) | full `EnrichedSignal` | better (Sonnet/Opus) | Rich extraction (person, title, seniority, canonical axes) only where it pays. |

B1 and B2 are separate CLI steps writing separate artifacts, so a bad triage run can be inspected and
re-run without re-paying for enrichment.

**Prompt discipline** — an explicit requirement, so this is a first-class deliverable:

- **One prompt per stage, one file each, in git.** The single source of truth, used by *all three*
  backends. Reviewable as a diff; no prompt strings scattered in code.
- **Allowed canonical values are injected from `targeting_matrix.json` at render time.** The model can
  only return values the matrix can score — this structurally kills the `agroalimentaire`-vs-`food`
  contract violation, and it can never drift from the matrix.
- **The rules encode the decisions taken**: appointment = opportunity; resignation/departure with no
  named successor = not; public sector acceptable; micro-caps out (best-effort — see limitation below);
  junior hires (e.g. "nommé Analyste") judged on seniority; **never invent a company or a person**.
- **Structured output**: strict JSON, one object per candidate, `candidate_id` echoed for the join.
  Unparseable output fails loudly — never silently degrades to a fabricated signal.
- **A literal JSON output example in the prompt.** Each prompt shows the exact expected shape, filled in
  with a real case — not a schema description. Stage B1:

  ```json
  {"results": [
    {"candidate_id": "a3f9c1", "keep": true,  "sector_guess": "tmt",  "reason": "new DG appointment, decision-maker level"},
    {"candidate_id": "b7e204", "keep": false, "sector_guess": "food", "reason": "CFO resignation, no successor named"}
  ]}
  ```

  Stage B2:

  ```json
  {"signals": [
    {
      "candidate_id": "a3f9c1",
      "is_opportunity": true,
      "verdict_reason": "New DG appointment at a large market-research group; decision-maker level.",
      "company": "Ipsos",
      "company_confidence": "high",
      "sector": "tmt",
      "geography": "france",
      "contact_function": "strategie",
      "trigger_type": "new_appointment",
      "person_name": "Kelly Beaver",
      "person_title": "Directrice Générale",
      "seniority": "C-level",
      "size_hint": "large"
    }
  ]}
  ```

- **Worked cases behind those examples**, drawn from *real* items we already have:

  | Example | Expected |
  |---|---|
  | "Kelly Beaver accède à la direction générale d'Ipsos" | accept — `person_name`, `C-level`, `strategie` |
  | "Planet Based Foods Announces CFO **Resignation**…" | reject — departure, no successor named |
  | "Yann Gaël Amghar nommé DG de l'**Agence régionale de santé**" | accept but `sector=public`, low priority |
  | "Laurent Turpault nommé directeur **corporate affairs** de Heineken France" | accept company, `contact_function` **not** a target |
  | "Arthur Bois nommé **Analyste** chez Meanings Infra" | reject — below seniority floor |
  | "SOCIETE FRANCAISE DE CASINOS : projet d'acquisition par Merkur" | reject — sector out of scope |
  | "Agroalimentaire. **Nexira** se renforce… acquisition" | accept — company must be `Nexira`, not "Agroalimentaire" |

  These double as the golden-file fixtures, so examples and tests can never drift apart.
- **Review mechanism**: golden-file tests over the table above, plus a `--explain` flag printing the
  rendered prompt so the team can read exactly what was sent. Prompt changes show up as a reviewable diff
  plus a test delta.

**Backends** share one interface; reuse the provider-precedence pattern already proven in
`step04_draft.py:372` (Databricks → Anthropic → mock).

**Known limitation to state in the output, not hide:** the "no €5M company" rule is not reliably
answerable from a headline. The model returns `size_hint`, and small/unknown surfaces as a flag for human
eyeballing rather than a silent drop.

---

## Workstream 4 — Qualify

**Files:** `src/bd_watch/steps/step02_qualify.py`, `targeting_matrix.json`

1. **Re-tier the sector axis** for cross-sector scope. Draft below, **to be reviewed by Ben/Ugo before it
   lands** — neither current file matches what was described (`broad` promotes retail/luxe that weren't
   named and buries assurance/defense/banque that were):

   | Tier | Draft |
   |---|---|
   | P1 | `food`, `life_sciences` (pharma/biotech/medtech/santé), `assurance` |
   | P2 | `defense`, `banque_finance`, `retail`, `luxe` |
   | P3 | `industrie`, `tmt`, `energie`, `transport`, `public` |

   *Assumption to confirm: "science" = life sciences.* Each entry keeps the existing
   `canonical + synonyms` shape so the config stays hand-editable, per the standing decision not to
   agentify the matrix.
2. **Fix the bypass so it stops masking failure.** Today `score = 1.0 if sector==P1 else min(...)`.
   Narrow it to what it was actually for — a P1-sector signal whose *geography* is absent from the
   headline (the original Fleury Michon case) — and **never** bypass a missing company or function, which
   is what steps 03/04 need. Everything else uses honest `min()`.
3. **Give the functional axis real tiers** (currently `P1=10, P2=0, P3=0`, i.e. inert), so
   "directeur data" and "directeur corporate affairs" no longer score identically.
4. **Threshold tuning** against the 5–30/week target, measured with the funnel report.
5. Keep the loud-failure `_load_matrix()` and the `TARGETING_MATRIX=default|broad` switch already in place.

---

## Workstream 5 — CLI, instrumentation, repo hygiene

**One CLI** (`src/bd_watch/cli.py`, wired to the existing `bd-watch` console script in `pyproject.toml`):

```
bd-watch collect       [--lookback-days 60] [--backfill] [--max-candidates N] --out candidates.json
bd-watch triage        --in candidates.json --out kept.json      [--backend auto|api|mock] [--explain]
bd-watch characterize  --in kept.json       --out signals.json   [--backend auto|api|mock] [--explain]
bd-watch qualify       --in signals.json    --out qualified.json [--threshold 0.5]
bd-watch run           # all four
```

**Designed to extend to steps 03/04, deliberately:** every subcommand is a `JSON file in → JSON file out`
transform over the `schemas.py` contracts, so `bd-watch contact` (wrapping `identify_contact/`) slots in
with no architectural change. Two decisions recorded now rather than discovered later:

- `bd-watch contact` **is** the intended home for step 03 — it is a Python module, and it already
  consumes a signal-shaped input.
- `bd-watch draft` is **not** planned. Step 04 ships as the `emerton-message-drafter` skill and the CLI
  must not reimplement its rules. If a headless drafting path is ever needed, it calls the skill's
  `parse_deals.py` / prompt files rather than forking the logic.

Retires `triggers_module/nominations_scraper.py` and the skill's `run_signals.py` as separate
implementations — both become thin callers. Removes the three-way drift (the skill copy is *already*
stale: it still contains the fabricated "Acme Retail" signal and the silent-empty-matrix).

**Funnel report** — `funnel_report.json`, a first-class output, not debug prints:
`fetched → dated → deduped → triaged → characterized → is_opportunity → qualified(P1/P2/P3)`, per
provider and total, with elapsed time per stage. This is how the threshold gets tuned; today none of
these numbers exist.

**Hygiene:**
- **Fixture the feeds.** Capture real XML (Google News, actusnews, LADN incl. a paginated page) into
  `tests/fixtures/feeds/` and test phases A and C fully offline. Target: **suite under 10s** (currently
  5+ minutes, and network-dependent for pass/fail). Keep one opt-in live smoke test.
- **Golden-file tests** for characterization against the mock backend.
- Add a `[tool.ruff]` config (ruff is already a dev dep but unconfigured) and a
  `.github/workflows/ci.yml` running `uv sync` → `ruff check` → `pytest`. There is no CI today.
- Fix the duplicated import block in `pipeline.py:16-30`.
- Bump the stale `BD_WATCH_MODEL` default (`claude-sonnet-4-6`) in `config.py`; pick the characterization
  model deliberately.

**Obsolete code & files to remove** — a dead-code sweep is an explicit task at the end of each
workstream, not an afterthought. To be re-verified before deleting:

| Item | Why it dies |
|---|---|
| `company_sector_map` (447 entries), `target_sectors`, `target_geographies` in `targeting_config.yaml` | only read by `_detect_dimension` / `_lookup_company_sector`, both deleted |
| `nomination_patterns_fr/en`, `target_roles`, `ma_/data_/strategy_keywords_*` | only read by the deleted regex gate |
| `_ROLE_TO_FUNCTION`, `_KEYWORD_TO_FUNCTION`, `_DE_PATTERN`, `_APPOINTS_PATTERN` in `rss.py` | replaced by the LLM |
| `RawSignal` | superseded by `Candidate` + `EnrichedSignal`; `mergermarket.py` still produces it, so migrate that first |
| `triggers_module/nominations_scraper.py`, `skills/emerton-signal-watch/scripts/run_signals.py` | replaced by the one CLI |
| `skills/emerton-signal-watch/scripts/bd_watch/` (vendored copy) | stale duplicate — still contains the fabricated "Acme Retail" signal and the silent-empty-matrix. Regenerate via `build.sh` when packaging, don't hand-maintain |
| `data/scratch/mm_debug.html`, `skill/dist/`, the Python 3.9 `.venv` under `skills/emerton-signal-watch/scripts/` | untracked debris |
| unused `Salience` / `TriggerType` imports left in `step01_watch.py` after the refactor | ruff will catch these once configured |

**Do not delete:** `scrapers/mergermarket.py` (disabled but intentionally reactivatable) and
`src/bd_watch/sample_signals.json` (hardcoded input for `identify_contact/cli.py` — step 03's, not ours).

---

## Verification

1. `uv run pytest` — full suite green, **under 10s**, no network.
2. `uv run bd-watch collect --out /tmp/c.json` — inspect `funnel_report.json`: confirm LADN contributes,
   cross-outlet duplicates collapsed, URLs resolvable (no `news.google.com/rss/articles/CBMi…` blobs
   surviving for curated sources).
3. **Check the volume before spending anything on the LLM.** First run (empty seen store, 60-day
   lookback) should report ~2400–3000 candidates — the expected one-off backfill. Then run `collect` a
   second time: it should report **~0 new**, proving the seen store works. Only then is a weekly run's
   ~300–600 figure trustworthy.
4. `uv run bd-watch triage --backend mock` then `characterize --backend mock` — verify every
   `EnrichedSignal` carries canonical values only, and that each row of the worked-examples table gets
   its expected verdict with a stated reason.
5. `--backend api` once against Databricks to confirm the live path, then the same run inside a Claude
   session, and diff: both must produce the same `signals.json` shape and the same `qualified.json`.
6. **False-drop test (recall gate).** Take a random sample of ~100 candidates that triage rejected, run
   stage 2 on them anyway, count how many would have qualified. Above a few percent → retune the triage
   prompt before trusting the pipeline. Record the number.
7. `uv run bd-watch qualify` — **5–30 qualified signals**, each with a company AND (a person or a
   function). Spot-check ~10 by hand against the source URL.
8. Read `funnel_report.json` end to end and sanity-check every stage transition against the measured
   baseline above.

**Definition of done:** a weekly run yields 5–30 signals, every one with a resolvable URL, a real company,
and a named person or target function — i.e. genuinely handoff-ready for step 03.

---

## Out of scope (raise when the time comes)

- **Wiring step 03.** `identify_contact/` stays unwired; this plan only makes its *input* good (and adds
  the `person_name` it wants). The `TriggerType` naming mismatch between the two modules is a known
  integration question to settle then. Note also that `identify_contact/cli.py` writes its output
  (containing real names, work emails and LinkedIn URLs) into `src/bd_watch/` — the hardcoded path needs
  fixing at the same time.
- **Packaging as a Claude Code / Cowork skill.** Deliberately deferred until steps 01+02 are solid —
  packaging noise just ships noise faster. The single CLI is designed so the skill becomes a thin wrapper.
- The CRM/activation path, step 04/05 changes, and MergerMarket (stays disabled).

---

## Already done (branch `fix/p0-green-suite`, 2 commits, **not pushed**)

| Fix | Detail |
|---|---|
| Green suite | 4 failed + 23 errors → **46 passed**. `Trigger` had gained 3 required fields; `feeders.py` was never updated → `TypeError` in both feeders and `pipeline.run()`. The axes now default to `"unknown"`. |
| No fabricated signals | Removed step 01's "Acme Retail / Marie Dupont" fallback, which contradicted every SKILL.md's "never invent a signal" and would have flowed to a drafted message about a non-existent company. |
| Loud matrix failure | `_load_matrix()` raises on a missing/unknown matrix instead of returning `{}` and scoring everything 0.0. |
| `_enum_value` bug (step 04) | Our enums are str-mixins, so the `isinstance(x, str)` guard matched them and returned the member, which `str.format` rendered as `Relationship.EXISTING_CLIENT` instead of `existing_client` — leaking Python type names into every LLM prompt. |
| PII | `result_*.json` gitignored; step 03 was writing real emails and LinkedIn URLs into `src/`. |
