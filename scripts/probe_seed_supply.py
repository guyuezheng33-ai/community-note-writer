"""零成本供给盘点：req>=1 且过曝光的帖里，有多少条带"用户建议来源链接"。

为什么查这个：搜索通道全灭后，唯一不花钱、又能给出判定级证据的输入，是帖子自带的
`suggested_source_links_with_counts`（真人提的建议来源）与被引用帖正文。
"""
import sys

sys.path.insert(0, "src")
from dotenv import load_dotenv

load_dotenv()
import os

os.environ["MIN_NOTE_REQUESTS"] = "1"
from cnapi.get_api_eligible_posts import get_posts_eligible_for_notes
from ops import post_filters

posts = get_posts_eligible_for_notes(max_results=100, test_mode=False) or []
print("feed", len(posts))

kept, info, pre = post_filters.apply_all(posts)
print("after filters", len(kept), info)

with_links = 0
rows = []
for p in kept:
    pc = getattr(p, "post", p)
    links = getattr(p, "suggested_source_links_with_counts", None) or []
    quoted = getattr(p, "quoted_post", None)
    n_links = len(links)
    if n_links:
        with_links += 1
    rows.append((n_links, bool(quoted), str(getattr(pc, "post_id", "")),
                 (getattr(pc, "text", "") or "")[:100].replace("\n", " ")))
rows.sort(key=lambda r: (-r[0], r[1]))
print(f"kept={len(kept)} with_suggested_links={with_links} with_quote={sum(1 for r in rows if r[1])}")
for n, q, pid, txt in rows[:10]:
    print(f"links={n} quote={q} id={pid} :: {txt}")

