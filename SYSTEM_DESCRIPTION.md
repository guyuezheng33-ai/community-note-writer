# NoteRefiner · System Description
**WSDM Cup 2027 — Writing Agents for Community Notes**

This is the system description required by the official timeline (due 2027-02-05):
design, findings, hardware required, and operational costs. Every number below is a
measured output of a committed script or an official receipt already on disk; commands
to reproduce are at the end. Where a quantity cannot be measured yet, it is marked
`PENDING_*` rather than estimated. ClaimOpinion evaluator buckets are a **proxy** and
are never reported as official CRH.

---

## 1. Design

Fully automated four-stage pipeline (no human writes, edits, or selects notes):

1. **Post selection (L1)** — ranks requested posts in the official feed by a continuous
   signal (number of note-request suggestions), fetches a wide pool, then takes the
   top K that fit the remaining daily quota (coverage-first: the official primary
   metric is the **total number of CRH notes**, not the CRH rate). Engagement counts
   are observation-only telemetry and never enter any gate or score.
2. **Research (L2)** — injects real source URLs from structured channels (Bing News
   RSS; PolitiFact / FactCheck.org / LeadStories site search), each passing a query
   relevance check; DDG HTML and X recent search are fallbacks. Search failure returns
   `search_unavailable` — it never fabricates a URL or relaxes grounding.
3. **Drafting (L3)** — an open-weight LLM (`qwen3.8-27b`, Dense 27B, Apache-2.0) via
   the DashScope OpenAI-compatible endpoint writes ≤280-character notes (URLs excluded
   from the count), best-of-N drafts per post (`N_CANDIDATES=3`).
4. **Gate, rank, quota (L4)** — five gates (character count 1..280, numeric grounding
   with fail-closed on no context, live URL reachability, neutral-tone screen,
   `POST /2/evaluate_note` ClaimOpinion hard floor −2.5), then best-of-N ranking
   (above-target first, then highest evaluator score), one-note-per-post idempotency,
   and daily-cap enforcement. In test-mode every link must return HTTP 200; in live
   mode exists-but-bot-blocked codes (401/403/405/406/429/451) pass while
   404/410/5xx/DNS/TLS fail.

Provider is a single switch (`LLM_PROVIDER=openweight` for the submitted run, which
preserves the ≤50B bonus; Grok/xAI and DeepSeek remain alternative configurations but
are **not** the submitted one). Gates, thresholds, and provider/model are immutable
during the scoring period. See `AI_DISCLOSURE.md` for the model-size audit.

## 2. Findings

- **Selector (time-split, no future data, product scoring function)**: train AUC
  0.6273 / Top-500 lift 2.384; holdout AUC **0.6379 [0.6294–0.6466]** / lift
  **2.177 [1.891–2.473]**, n=35,855 — meets the pre-declared bar (lift ≥ 1.5,
  AUC > 0.55). Equal-weight baseline on the same holdout: AUC 0.5000 / lift 1.140.
  *Boundary*: these are old-feed figures; the December feed update raised the
  eligibility threshold and the new threshold is unpublished, so they are not claimed
  to predict scoring-period CRH (`src/offline/reverify_selector_newfeed.py`).
- **Coverage replay**: on the same holdout, feeding the top K that fit quota raises
  CRH from feed-random ≈14.3 to 32 at K=100, and from ≈147 to 321+ at K=500 —
  the gain comes from Top-K truncation itself. A multiplicative `expected_crh`
  reranker was built and **rejected** by its pre-declared criterion (K=1000 dropped
  321→320); production ranking stays the validated score
  (`src/offline/replay_coverage.py`, `data/tables/replay_coverage.json`).
- **Test-mode evaluator proxy (not CRH)**: 114 notes written, ClaimOpinion buckets
  High 56 / Medium 54 / Low 4, pending 0. Official `status` on these notes is empty
  and `scoring_status.has_access=false` — **CRH is not observable in test-mode**.
  Live CRH counts are `PENDING_LIVE` until the 2026-12-12 scoring period produces the
  first `status=CURRENTLY_RATED_HELPFUL` receipts (`src/ops/live_crh_monitor.py`).
- **Ranking robustness**: four independent score snapshots replayed for the
  weak-source tie-break — same-tier pairs High-first 9/19 → 17/19 with zero
  regressions; broad-correction AUC 0.634 ≥ 0.610 floor
  (`src/offline/verify_weak_source_rank.py`). Any CRH regression is reverted with
  `WEAK_SOURCE_RANK=false`.
- **Invariants**: 255 unit tests pass; ruff clean (`src/`, `tests/`).

## 3. Hardware Required

- **No model training or fine-tuning**; only statistical aggregation of the public
  Community Notes dataset (embeddings, in-context examples, prompt development).
- **No local GPU** for inference: the LLM runs on the organizer-provider-compatible
  hosted endpoint (DashScope, `qwen3.8-27b`). Local execution needs only a CPU host
  with Python 3.12, the shipped venv, `xurl` (Windows native binary) and network
  access to the X API and the LLM endpoint.
- Dataset scale processed offline: 3,251,685 notes scanned, 2,651,978 M-type,
  307,336 tweets with an M-type CRH note, 119,516 feed posts in the selector
  intersection; domain/topic tables (200 domains, 124 topics) exported as CSV.

## 4. Operational Costs

Measured from the real, append-only telemetry log (`data/ops/events.jsonl`),
aggregated by the **same** function the audit path uses
(`ops.telemetry.summarize()`, reproduced by `src/offline/summarize_cost.py`):

| Quantity | Measured value |
|---|---|
| Logged events | 1,059 (llm 602 / submit 216 / gate 201 / run 39 / probe 1) |
| Input tokens | 3,060,294 |
| Output tokens | 1,735,815 |
| Mean LLM latency | 55,259.5 ms |

**Dollar amount: ≈ $4.24 USD** (`estimated_cost_usd = 4.241507` in
`_claude/cost_summary.json`, reproduced by `src/offline/summarize_cost.py`).

Unit prices are from the **official** Alibaba Cloud Model Studio list-price page for
`qwen3.8-27b`, region **China (Beijing)** — the endpoint actually used
(`dashscope.aliyuncs.com`, see `AI_DISCLOSURE.md`):

| Billing item | Official list price | Per 1K token (configured) | Source |
|---|---|---|---|
| Input | 0.424 USD / million tokens | `NOTE_USD_PER_1K_INPUT=0.000424` | `alibabacloud.com/help/en/model-studio/qwen3-8-27b` (updated 2026-12-07) |
| Output | 1.696 USD / million tokens | `NOTE_USD_PER_1K_OUTPUT=0.001696` | same |

Cross-check: the Chinese official page (`help.aliyun.cn/zh/model-studio/qwen3-8-27b`,
updated 2026-12-02) lists the same Beijing price as 3 / 12 CNY per million tokens
(≈ 7.075 CNY/USD). Singapore/international prices (0.5 / 3 USD per million) are
**not** used — the project does not call that region.

The dollar figure is computed only from measured token counts × official list price:
`3,060,294/1000 × 0.000424 + 1,735,815/1000 × 0.001696 = $4.241507`. It excludes
promotions (official pages state list prices exclude limited-time offers) and X API
costs (covered by the organizer's credit allocation, not measured locally). Cache-hit
tokens, if any, are priced at the higher non-cache rate, so this is a conservative
upper bound. `.env` is gitignored; no credential or price variable is committed.

---

## Reproduce (from `note-writer/`)

- `PYTHONPATH=src .venv\Scripts\python.exe -m unittest discover -s tests -t .` → `Ran 255 tests ... OK`
- `PYTHONPATH=src .venv\Scripts\python.exe src/offline/verify_selector_product.py` → `data/tables/selector_current.json`
- `PYTHONPATH=src .venv\Scripts\python.exe src/offline/replay_coverage.py` → `data/tables/replay_coverage.json`
- `PYTHONPATH=src .venv\Scripts\python.exe src/offline/verify_weak_source_rank.py` → snapshot replay
- `PYTHONPATH=src .venv\Scripts\python.exe src/offline/summarize_cost.py` → token totals + priced USD (set `NOTE_USD_PER_1K_*` as above; with prices unset it correctly prints `PENDING_BILL`)
- `PYTHONPATH=src .venv\Scripts\python.exe src/ops/live_crh_monitor.py --dry-shape` → CRH口径 self-check

Boundaries: proxy cohorts are not official placements; no award claims; live CRH and
dollar cost remain `PENDING_*` until the official receipts / provider bill exist.
