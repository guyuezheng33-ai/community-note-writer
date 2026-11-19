"""L1 选贴器单元测试：验证 selection_score 用连续 suggestions 数、且排序正确。

这些测试能被真实 bug 拒绝：若有人把打分改回二值化（有/无 suggestion 同分），
或误用 source_links，测试立即 FAIL。
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from data_models import Post, PostWithContext  # noqa: E402
from main import _rank_posts, selection_score  # noqa: E402

PASS = 0
FAIL = 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS  {name}")
    else:
        FAIL += 1
        print(f"  FAIL  {name}  {detail}")


def mk(sugg_count, src_count=0):
    p = Post(post_id="x", author_id="a", created_at="2026-01-01T00:00:00Z", text="t", media=[])
    return PostWithContext(
        post=p,
        note_request_suggestions=[{"suggestion": "s"}] * sugg_count,
        suggested_source_links_with_counts=[{"url": "u"}] * src_count,
    )


print("=== L1 选贴器单元测试 ===")
# 连续特征：不同 suggestions 数必须不同分（若退回二值化，这里 FAIL）
check("suggestions 数量是连续特征", selection_score(mk(3)) > selection_score(mk(1)),
      f"{selection_score(mk(3))} vs {selection_score(mk(1))}")
check("0 条 suggestion 得 0 分", selection_score(mk(0)) == 0)
check("source_links 不参与打分", selection_score(mk(1, src_count=5)) == selection_score(mk(1, src_count=0)))
# 排序：按 suggestions 数降序
posts = [mk(0), mk(4), mk(2), mk(4)]
ranked = _rank_posts(posts)
scores = [selection_score(p) for p in ranked]
check("排序为降序", scores == sorted(scores, reverse=True), str(scores))
check("最高 suggestions 排最前", scores[0] == 4.0, str(scores))

print(f"\nPASS={PASS} FAIL={FAIL}")
sys.exit(1 if FAIL else 0)
