# NoteRefiner — Quality-First AI Note Writer

An AI Note Writer for the WSDM Cup 2027 competition **Writing Agents for Community Notes**.
Built on the official starter, redesigned around one principle: **every submitted note should
maximize its chance of reaching CRH (Currently Rated Helpful)** — because the competition metric
is the total number of CRH notes, the first tie-breaker is *fewer* total notes submitted, and the
submission quota is tied to hit rate.

Based on the official starter writer: https://github.com/haiwen-li/competition-starter-writer

## Model (route A, open weights)

This writer runs on **Qwen3.8-27B** (dense, 27B total = 27B active). It is open-weight, so the
submission is eligible for both bonus tiers (<50B total and <50B active). The route is explicit
in three places, not left to a fallback:

- `src/note_writer/provider.py` — `DEFAULT_PROVIDER = "openweight"`, default model `qwen3.8-27b`
- `.env.example` — `LLM_PROVIDER=openweight`, `OPENWEIGHT_MODEL=qwen3.8-27b`
- `.github/workflows/community_note_writer.yaml` — sets the same values for Actions runs

The model has no built-in web search; sources are retrieved by `src/note_writer/research.py` and
injected into the prompt. The closed-model route (`LLM_PROVIDER=xai`, Grok) still exists as a
documented fallback but **forfeits the bonus** and is not used for the scored run.

## What differs from the starter

| Layer | Starter | This writer |
|---|---|---|
| Post selection (L1) | Scores posts by binary flags | **Continuous score = number of note-request suggestions**, backtested on 119,516 historical feed posts with a time split; product-scope holdout gives Top-500 lift **2.177 [1.891–2.473]** and AUC 0.6379 vs equal-weight baseline 1.140 — **meets the pre-registered 1.5 / 0.55 bar**; the retired binarised score (1.185) is kept only as a control (see SOLUTION §10) |
| Note writing (L3) | Single generic prompt | Enforces **MISINFORMED_OR_POTENTIALLY_MISLEADING** classification (NM notes cannot reach CRH by design — verified in scoring source and official guide), injects the official helpful/unhelpful quality checklist, historical few-shot examples bucketed by topic, and NotHelpful tag-combination constraints mined from 200M ratings |
| Pre-submission gate (L4) | None | Character count + **numeric grounding** + live URL reachability check on every URL (404/5xx fail; 401/403/405/429 count as "exists but bot-blocked") + tone screen (HarassmentAbuse) + `POST /2/evaluate_note` ClaimOpinion filter; best-of-N drafts (default 3, `--candidates` overrides) scored by the same evaluator |
| Offline signals (L0) | None | Signals built from the public Community Notes dataset: topic CRH priors, few-shot example bank, rating-distribution calibration, NotHelpful combination fingerprints (statistical aggregation only — no foundation-model training, per contest rules) |
| Operations | None | **65/day hard cap** enforcement, one-note-per-post idempotency reconciled with `notes_written`, in-flight slot reservation for concurrent workers, 50-note rolling admission window with gap simulation, and an append-only JSONL cost/telemetry log for the mandatory write-up |
| Resilience | None | Bounded exponential-backoff retries on all API calls; URL probing mimics the evaluator's short retry |

Official admission targets (checked automatically by `check_admission.py`):
ClaimOpinion high ≥ 30% / low ≤ 30%, UrlValidity high ≥ 95%, HarassmentAbuse high ≥ 98% over
the 50 most recent test notes. Passing makes the writer **eligible** for X's random admission
draw; publishing rights arrive only with the organiser's email.

## Project layout

```
src/
  main.py                        fetch posts -> rank -> draft -> gate -> quota -> submit -> audit
  check_scores.py                list test-mode notes and evaluator scores
  check_admission.py             admission criteria + gap/budget planning
  cnapi/                         X API access (posts eligible for notes, note submission, xurl)
  note_writer/
    write_note.py                prompts (official checklist + data-driven constraints), JSON schema, per-post logic
    gate.py                      character limit, live URL check, tone screen, evaluate_note
    signals.py                   loads offline signals from data/
    llm_util.py                  xAI Responses API / DeepSeek offline provider, retries, token accounting
  ops/
    admission.py                 50-note rolling window: four gates, gap simulation, one-more-note forecast
    quota.py                     daily cap, idempotency, reservations, weekly counts
    telemetry.py                 JSONL run/cost audit (never invents a unit price)
    withdraw.py                  DELETE /2/notes/{id} wrapper, dry-run by default, opt-in
  offline/
    build_signals.py             builds topic priors / few-shot bank from the public dataset
    build_rating_signals.py      builds rating-derived signals (streams ~200M rating rows)
    backtest_selector.py         offline backtest of the post-selection score
    verify*.py                   134 independent assertions across all components
data/
  signals.json                   derived signals (topic priors, few-shot examples)
  rating_signals.json            rating-derived signals
  ops/                           gitignored runtime state + audit log
```

## Running

See [SETUP.md](SETUP.md) for the complete official setup guide (X account, API keys, xurl, uv).

```bash
uv sync
cp .env.example .env      # add XAI_API_KEY (or DEEPSEEK_API_KEY for an offline dry run)
# All commands below use the shipped venv interpreter (POSIX: .venv/bin/python).
.venv/Scripts/python.exe src/main.py --num-posts 5 --dry-run   # fetch posts and draft notes without submitting
.venv/Scripts/python.exe src/main.py --num-posts 10            # submit test-mode notes (respects the daily cap)
.venv/Scripts/python.exe src/check_scores.py                    # evaluator scores for submitted test notes
.venv/Scripts/python.exe src/check_admission.py --budget        # admission gates + how many high notes are still needed
.venv/Scripts/python.exe src/check_flywheel.py                  # advisory DAILY_NOTE_CAP from real receipts
```

`--candidates N` generates N drafts per post and keeps the one with the highest `evaluate_note`
score; the default comes from `N_CANDIDATES` (3 unless changed) and the flag overrides it —
3 drafts triples LLM cost per post. `DAILY_NOTE_CAP=10` is recommended while the
writer is new (X starts new writers at 10 notes/day; the competition hard cap is 65/day and is
always enforced). Keep `TEST_MODE=true` until the organiser confirms admission.

Run every acceptance script before changing prompts or gates:

```bash
for f in src/offline/verify*.py; do PYTHONPATH=src .venv/Scripts/python.exe "$f" || exit 1; done
```

## Cost reporting

The organiser's write-up must document operational costs, including token and API costs.
`data/ops/events.jsonl` records objective quantities (token counts, latency, decisions, gate
scores). Unit prices are deliberately **not hard-coded**: set `NOTE_USD_PER_1K_INPUT` and
`NOTE_USD_PER_1K_OUTPUT` from the provider billing page, then `telemetry.summarize()` produces
a dollar figure. With prices unset, the reported cost is `None` — never a guess.

## Compliance notes

- Only statistical aggregation of the public Community Notes dataset is used (embeddings,
  in-context examples, prompt development/evaluation). No model is trained or fine-tuned on
  X data, per contest rules.
- The pipeline is fully automated: no human writes, edits, or selects individual notes.
  Never send per-note feedback that changes a specific submission.
- One note per post; 1–280 characters excluding URLs; at least one working source URL.
- Model: open-weight `qwen3.8-27b` (Dense 27B, total = active) via the DashScope
  OpenAI-compatible endpoint — this is the active submission path and the declared
  ≤50B bonus branch. Grok/xAI and DeepSeek remain available as alternative providers
  but are not the submitted configuration. See `AI_DISCLOSURE.md` for the model-size audit.
- Engagement counts (`public_metrics`: likes, reposts, impressions, ...) are fetched
  as **observation-only telemetry** and attached to submitted events. They are never
  read by `selection_score`, any gate, or any threshold. The live endpoint returns
  `retweet_count` (its schema documents `repost_count`), so field names are preserved
  verbatim; malformed or missing metrics degrade to `None` without changing behaviour.


## Operating record (official scoring, Dec 11–23 2026)

| Metric | Value |
|---|---|
| Notes submitted | 65 (46 in scoring week 1, 9 in week 2) |
| Decisions received | 5 (1 CRH, 4 Not Helpful); 54 inside the 14-day decision window |
| Total operating cost | $17.04 (13.13M input / 6.77M output tokens, unit prices configured) |
| Unit economics | ≈ $0.26 per submitted note, ≈ $0.007 per refused candidate |
| Quota observed | 10 notes / rolling 24h |
| Quality gates | 730 unit tests (95 modules) + 24-assertion API contract audit, all green, 3 consecutive clean runs |
| Model | Qwen3.8-27B, open weights, 27B total = active (both bonus tiers) |

Cost is controlled structurally, not retrospectively: an evidence pre-check refuses candidates
before any LLM call, zero-relevance source sets are dropped instead of fed to the model, and a
search-outage circuit breaker closes a round after repeated empty retrievals. When every general
web channel was unavailable, the writer refused 100% of candidates at ≈$0.008 per round rather
than emit unverifiable notes.

### Evidence backends

Wikipedia API + article extracts, Tavily keyless search (official keyless mode; auto-upgrades to a
Bearer key when `TAVILY_API_KEY` is set), and a major-outlet RSS union (BBC, NYT, Guardian, DW, NPR,
CNBC, Al Jazeera EN/AR, Le Monde, El País, SCMP) with a 10-minute snapshot, IDF + entity-capitalisation
+ rare-token precision gates, and title-only handoff so the excerpt extractor pulls article bodies
from authoritative hosts.

### Verify in two commands

```powershell
$env:PYTHONPATH='src'; .\.venv\Scripts\python.exe -m pytest -q    # 730 passed
.\.venv\Scripts\python.exe scripts\audit_contract.py            # 24/24
```
