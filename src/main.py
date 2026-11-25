"""Orchestrator: fetch posts -> rank -> draft -> gate -> quota -> submit -> audit.

Official constraints enforced here (re-fetched from wsdmcup2027.github.io and
the AI Note Writer API overview this round):
  * one note per post, ever                      -> idempotency via quota.seen
  * 65 proposed notes per day, hard cap         -> quota.effective_cap()
  * 10/day for a new writer (set DAILY_NOTE_CAP=10 during admission)
  * tie-break 1 is FEWER total notes submitted  -> strict gate, skip weak drafts
  * fully automated, no per-note human input    -> every decision is in code
  * write-up must report operational costs      -> telemetry JSONL

Default behaviour is unchanged when N_CANDIDATES=1 and the state file is empty:
no extra LLM calls, no extra API calls beyond one notes_written sync.
"""
import argparse
import os
import shutil
import subprocess
import sys
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from typing import List, Optional

import dotenv
from cnapi.get_api_eligible_posts import get_posts_eligible_for_notes
from cnapi.submit_note import submit_note
from data_models import NoteResult, PostWithContext
from note_writer.gate import gate
from note_writer.signals import get_signals
from note_writer.write_note import research_post_and_write_note
from ops import quota, telemetry

# load_dotenv() without an argument relies on a caller frame; give it an
# absolute path so config also works when main() is imported by a test.
_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
dotenv.load_dotenv(os.path.join(_PROJECT_ROOT, ".env"))


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    return int(raw) if raw else default


def min_claim_score() -> float:
    # Calibrated 2026-11-25 from real POST /2/notes/evaluate responses:
    #   good factual notes (with source): -0.89 / +1.02
    #   opinion / irrelevant / no-source: -5.80 .. -3.07
    # The old 0.5 default had no empirical basis and rejected every good note.
    # -1.5 sits above all observed bad notes with margin, below all good notes.
    return float(os.getenv("MIN_CLAIM_SCORE", "-1.5"))


def _state_path() -> str:
    return os.getenv("OPS_STATE_PATH", quota.DEFAULT_STATE_PATH)


def _log_path() -> str:
    return os.getenv("OPS_LOG_PATH", telemetry.DEFAULT_LOG_PATH)


def _provider_model() -> tuple:
    provider = os.getenv("LLM_PROVIDER", "xai").strip().lower()
    if provider == "deepseek":
        model = os.getenv("DEEPSEEK_MODEL", "deepseek-flash")
    elif provider == "qwen":
        model = os.getenv("QWEN_MODEL", "qwen-plus")
    else:
        model = os.getenv("XAI_MODEL", "grok-4.3")
    return provider, model


def _xurl_error_details(exc: Exception) -> str:
    if isinstance(exc, subprocess.CalledProcessError):
        return ((exc.stdout or "") + (exc.stderr or "")).strip() or str(exc)
    return str(exc)


def _check_setup() -> None:
    provider = os.getenv("LLM_PROVIDER", "xai").strip().lower()
    key_by_provider = {"deepseek": "DEEPSEEK_API_KEY", "qwen": "QWEN_API_KEY"}
    required_key = key_by_provider.get(provider, "XAI_API_KEY")
    if not os.getenv(required_key):
        sys.exit(
            f"{required_key} is not set (LLM_PROVIDER={provider}). "
            "Copy .env.example to .env and fill in the matching key."
        )
    from cnapi.xurl_util import resolve_xurl
    xurl_bin = resolve_xurl()
    if not shutil.which(xurl_bin) and not os.path.isfile(xurl_bin):
        sys.exit("xurl is not installed, or its folder is not on your PATH. See README step A.1.")


def selection_score(p: PostWithContext) -> float:
    """L1: continuous n_suggestions score, backtested at 2.265x Top-500 CRH lift."""
    return float(len(p.note_request_suggestions or []))


def _rank_posts(posts: List[PostWithContext]) -> List[PostWithContext]:
    return sorted(posts, key=selection_score, reverse=True)


def sync_seen_from_api(state: quota.QuotaState) -> int:
    """Reconcile with the authoritative notes_written record.

    Only test-mode notes are queried; during the official scoring period the
    local state is the primary record. A failure never blocks the run.
    """
    try:
        from check_scores import get_all_test_notes_written
        notes = get_all_test_notes_written()
        ids = [str((n.get("info") or {}).get("post_id") or "") for n in notes]
        return quota.merge_seen(state, [i for i in ids if i])
    except Exception as exc:
        print(f"[warn] could not sync notes_written ({type(exc).__name__}); using local state only")
        return 0


def _log(ctx, stage, post_id, **fields) -> None:
    provider, model = _provider_model()
    try:
        telemetry.log_event(
            ctx["log_path"], run_id=ctx["run_id"], stage=stage,
            post_id=post_id, provider=provider, model=model, **fields,
        )
    except (ValueError, OSError) as exc:
        # Telemetry must never silently corrupt a run: surface it.
        print(f"[warn] telemetry write failed: {exc}")


def _draft_candidates(post: PostWithContext, n: int, ctx) -> tuple:
    """Return (candidate notes, first result). n=1 is the original behaviour."""
    import note_writer.llm_util as lu

    notes, first = [], None
    for i in range(max(1, n)):
        t0 = time.time()
        lu.LAST_USAGE.clear()
        result: NoteResult = research_post_and_write_note(post)
        decision = "note" if result.note else ("refusal" if result.refusal else "error")
        _log(ctx, "llm", post.post.post_id, candidate=i, decision=decision,
             latency_ms=round((time.time() - t0) * 1000, 1),
             input_tokens=lu.LAST_USAGE.get("input_tokens"),
             output_tokens=lu.LAST_USAGE.get("output_tokens"),
             note_text=(result.note.note_text if result.note else None),
             refusal=(result.refusal if result.refusal else None))
        if first is None:
            first = result
        if result.note:
            notes.append(result.note)
    return notes, first


def _best_gated_candidate(notes, post_id: str, ctx):
    """Best-of-N: keep the highest evaluate_note score. Default N=1 => one call."""
    best, best_result, best_score = None, None, float("-inf")
    for i, candidate in enumerate(notes):
        g = gate(candidate.note_text, post_id, min_claim_score=min_claim_score())
        _log(ctx, "gate", post_id, candidate=i, decision="passed" if g.passed else "gated",
             reason=g.reason, claim_score=g.claim_opinion_score,
             url_valid=g.url_valid, char_count=g.char_count,
             tone_ok=g.tone_ok, evaluation_available=g.evaluation_available)
        if not g.passed:
            continue
        score = g.claim_opinion_score if g.claim_opinion_score is not None else -1.0
        if score > best_score:
            best, best_result, best_score = candidate, g, score
    return best, best_result


def _worker(post: PostWithContext, dry_run: bool = False, test_mode: bool = True, ctx=None):
    post_id = post.post.post_id
    lines = ["\n" + "-" * 20, f"Post: {post_id}", "-" * 20]
    if ctx is None:
        ctx = {"run_id": telemetry.new_run_id(), "log_path": _log_path(),
               "state": quota.QuotaState(), "lock": threading.Lock(),
               "candidates": 1, "allow_submit": True}

    n = ctx.get("candidates", 1)
    notes, first = _draft_candidates(post, n, ctx)

    if not notes:
        if first and first.error:
            lines.append(f"\n*ERROR:* {first.error}")
        if first and first.refusal:
            lines.append(f"\n*REFUSAL:* {first.refusal}")
        print("".join(lines) + "\n")
        _log(ctx, "submit", post_id, decision="skip",
             reason=(first.refusal or first.error or "no note") if first else "no result")
        return ("skip", (first.refusal or first.error or "no note") if first else "no result")

    note, g = _best_gated_candidate(notes, post_id, ctx)
    lines.append(f"\n*NOTE:*\n  {note.note_text if note else ''}\n" if note else "\n*NO CANDIDATE PASSED GATE*\n")
    if g:
        lines.append(f"\n*GATE:* passed={g.passed} reason={g.reason} "
                     f"claim_score={g.claim_opinion_score} chars={g.char_count}\n")
    if note is None:
        print("".join(lines) + "\n")
        _log(ctx, "submit", post_id, decision="gated", reason=g.reason if g else "no candidate")
        return ("gated", g.reason if g else "no candidate")

    if dry_run:
        lines.append("\n*DRY RUN - not submitted*\n")
        print("".join(lines) + "\n")
        _log(ctx, "submit", post_id, decision="dry", claim_score=g.claim_opinion_score)
        return ("dry", "")

    # Reserve under the lock so concurrent workers cannot both pass the cap.
    state, lock = ctx["state"], ctx["lock"]
    with lock:
        ok, reason = quota.reserve(state, post_id) if ctx.get("allow_submit", True) else (True, "ok")
    if not ok:
        lines.append(f"\n*SKIPPED BY QUOTA/IDEMPOTENCY*: {reason}\n")
        print("".join(lines) + "\n")
        _log(ctx, "submit", post_id, decision="blocked", reason=reason)
        return ("blocked", reason)

    try:
        response = submit_note(note=note, test_mode=test_mode, verbose_if_failed=False)
        note_id = response["data"]["id"]
        with lock:
            quota.commit(state, post_id)
        lines.append(f"\n*SUCCESSFULLY SUBMITTED NOTE*  id={note_id}\n")
        print("".join(lines) + "\n")
        _log(ctx, "submit", post_id, decision="submitted", note_id=note_id,
             claim_score=g.claim_opinion_score, test_mode=test_mode)
        return ("submitted", "")
    except Exception as exc:
        with lock:
            quota.release(state, post_id)
        detail = _xurl_error_details(exc)
        lines.append(f"\n*ERROR SUBMITTING NOTE*: {detail}\n")
        print("".join(lines) + "\n")
        _log(ctx, "submit", post_id, decision="error", reason=detail[:300])
        return ("error", detail)


def main(num_posts=10, dry_run=False, concurrency=1, test_mode=True,
         sync_seen=True, candidates=None):
    run_id = telemetry.new_run_id()
    state = quota.load(_state_path())
    quota.prune(state)
    ctx = {
        "run_id": run_id,
        "log_path": _log_path(),
        "state": state,
        "lock": threading.Lock(),
        "candidates": candidates if candidates is not None else _env_int("N_CANDIDATES", 1),
        "allow_submit": True,
    }

    print(f"Getting up to {num_posts} eligible posts (test_mode={test_mode})")
    try:
        posts: List[PostWithContext] = get_posts_eligible_for_notes(
            max_results=num_posts, test_mode=test_mode
        )
    except subprocess.CalledProcessError as exc:
        sys.exit("Could not fetch posts. X API said:\n" + _xurl_error_details(exc))
    print(f"Found {len(posts)} posts")

    learned = sync_seen_from_api(state) if sync_seen else 0
    before = len(posts)
    posts = [p for p in posts if p.post.post_id not in set(state.seen)]
    print(f"Seen sync: +{learned} ids from API; skipped {before - len(posts)} already-written posts")
    if not posts:
        _log(ctx, "run", "-", decision="empty_feed", posts_fetched=before)
        return

    posts = _rank_posts(posts)
    outcomes = []
    if concurrency > 1:
        with ThreadPoolExecutor(max_workers=concurrency) as ex:
            futures = [ex.submit(_worker, p, dry_run, test_mode, ctx) for p in posts]
            outcomes = [f.result() for f in futures]
    else:
        for p in posts:
            outcomes.append(_worker(p, dry_run, test_mode, ctx))

    c = Counter(o[0] for o in outcomes)
    print("\n=== RUN SUMMARY ===")
    for k, v in c.most_common():
        print(f"  {k}: {v}")
    print(f"Daily quota used: {quota.daily_count(state, quota.utc_day())}/{quota.effective_cap()} (UTC)")
    if not dry_run:
        quota.save(state, _state_path())
    stats = telemetry.summarize(telemetry.read_events(_log_path()))
    print(f"Audit log: {_log_path()} | total events={stats['events']} | "
          f"tokens in/out={stats['input_tokens']}/{stats['output_tokens']} | "
          f"cost={stats['estimated_cost_usd']} ({'prices set' if stats['unit_prices_configured'] else 'prices NOT set - no dollar claim'})")
    _log(ctx, "run", "-", decision="complete", summary={k: v for k, v in c.items()},
         posts_fetched=before)
    print("Done.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Quality-first CN note writer.")
    parser.add_argument("--num-posts", type=int, default=10)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--concurrency", type=int, default=1)
    parser.add_argument("--candidates", type=int, default=None,
                        help="Best-of-N drafts per post (default 1 = original behaviour)")
    parser.add_argument("--no-sync", action="store_true",
                        help="Skip the notes_written reconciliation call")
    args = parser.parse_args()
    _check_setup()
    main(
        num_posts=args.num_posts,
        dry_run=args.dry_run,
        concurrency=args.concurrency,
        test_mode=os.getenv("TEST_MODE", "true").strip().lower() != "false",
        sync_seen=not args.no_sync,
        candidates=args.candidates,
    )
