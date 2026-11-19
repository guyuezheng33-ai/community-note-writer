"""L4 调度：拉取帖子 → L3 写作 → L4 闸门 → 提交。

改造点 vs starter：
- 提交前过 gate.py（字数/URL/claim_opinion），低分 skip
- 按 L0 话题先验对 feed 排序（选贴层 L1 的最小实现）
- 记录每次运行的提交/跳过统计，供验收
"""
import argparse
import os
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from typing import List

from cnapi.get_api_eligible_posts import get_posts_eligible_for_notes
from cnapi.submit_note import submit_note
from data_models import NoteResult, PostWithContext
import dotenv
from note_writer.write_note import research_post_and_write_note
from note_writer.gate import gate
from note_writer.signals import get_signals

MIN_CLAIM_SCORE = float(os.getenv("MIN_CLAIM_SCORE", "0.5"))


def _xurl_error_details(exc: Exception) -> str:
    if isinstance(exc, subprocess.CalledProcessError):
        return ((exc.stdout or "") + (exc.stderr or "")).strip() or str(exc)
    return str(exc)


def _check_setup() -> None:
    provider = os.getenv("LLM_PROVIDER", "xai").strip().lower()
    required_key = "DEEPSEEK_API_KEY" if provider == "deepseek" else "XAI_API_KEY"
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
    """L1 选贴打分。用 note_request_suggestions 的**数量**（连续特征）。

    依据：src/offline/backtest_selector.py 在 119,516 条"写过 note 的 feed 帖"上回测
    （特征均选贴时可得，无数据泄漏）：
      - n_sugg   AUC=0.6304, Top-500 lift=2.265  ← 在线可得，采用
      - layers   AUC=0.6004, Top-500 lift=1.695  ← 仅 batSignals 有，API 不返回，弃用
      - n_src    AUC=0.5480, lift≈1.0            ← 几乎无信号，弃用
      - 旧二值打分 AUC=0.5512, lift=1.198        ← FAIL，已废弃
    """
    return float(len(p.note_request_suggestions or []))


def _rank_posts(posts: List[PostWithContext]) -> List[PostWithContext]:
    """L1 选贴：按回测验证过的 suggestions 数量降序。"""
    return sorted(posts, key=selection_score, reverse=True)


def _worker(post: PostWithContext, dry_run: bool = False, test_mode: bool = True):
    result: NoteResult = research_post_and_write_note(post)
    lines = ["-" * 20, f"Post: {post.post.post_id}", "-" * 20]
    if result.error:
        lines.append(f"\n*ERROR:* {result.error}")
    if result.refusal:
        lines.append(f"\n*REFUSAL:* {result.refusal}")
    if result.note is None:
        print("".join(lines) + "\n")
        return ("skip", result.refusal or result.error or "no note")

    note = result.note
    lines.append(f"\n*NOTE:*\n  {note.note_text}\n")

    if dry_run:
        lines.append("\n*DRY RUN - not submitted*\n")
        print("".join(lines) + "\n")
        return ("dry", "")

    # L4 闸门
    g = gate(note.note_text, note.post_id, min_claim_score=MIN_CLAIM_SCORE)
    lines.append(
        f"\n*GATE:* passed={g.passed} reason={g.reason} "
        f"claim_score={g.claim_opinion_score} chars={g.char_count}\n"
    )
    if not g.passed:
        lines.append("\n*SKIPPED BY GATE*\n")
        print("".join(lines) + "\n")
        return ("gated", g.reason)

    try:
        response = submit_note(note=note, test_mode=test_mode, verbose_if_failed=False)
        note_id = response["data"]["id"]
        lines.append(f"\n*SUCCESSFULLY SUBMITTED NOTE*  id={note_id}\n")
        print("".join(lines) + "\n")
        return ("submitted", "")
    except Exception as e:
        lines.append(f"\n*ERROR SUBMITTING NOTE*: {_xurl_error_details(e)}\n")
        print("".join(lines) + "\n")
        return ("error", _xurl_error_details(e))


def main(num_posts=10, dry_run=False, concurrency=1, test_mode=True):
    print(f"Getting up to {num_posts} eligible posts (test_mode={test_mode})")
    try:
        posts: List[PostWithContext] = get_posts_eligible_for_notes(
            max_results=num_posts, test_mode=test_mode
        )
    except subprocess.CalledProcessError as e:
        sys.exit("Could not fetch posts. X API said:\n" + _xurl_error_details(e))
    print(f"Found {len(posts)} posts")
    if not posts:
        return

    posts = _rank_posts(posts)
    outcomes = []
    if concurrency > 1:
        with ThreadPoolExecutor(max_workers=concurrency) as ex:
            futures = [ex.submit(_worker, p, dry_run, test_mode) for p in posts]
            outcomes = [f.result() for f in futures]
    else:
        for p in posts:
            outcomes.append(_worker(p, dry_run, test_mode))

    from collections import Counter
    c = Counter(o[0] for o in outcomes)
    print("\n=== RUN SUMMARY ===")
    for k, v in c.most_common():
        print(f"  {k}: {v}")
    print("Done.")


if __name__ == "__main__":
    dotenv.load_dotenv()
    parser = argparse.ArgumentParser(description="Quality-first CN note writer.")
    parser.add_argument("--num-posts", type=int, default=10)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--concurrency", type=int, default=1)
    args = parser.parse_args()
    _check_setup()
    main(
        num_posts=args.num_posts,
        dry_run=args.dry_run,
        concurrency=args.concurrency,
        test_mode=os.getenv("TEST_MODE", "true").strip().lower() != "false",
    )
