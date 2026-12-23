"""按 main 的真实过滤器顺序列出「能进研究的候选」及它们的 query / 缓存命中。

用途：确定性地找出这轮真正会被处理的帖，避免再靠截图猜。
"""
import sys
sys.path.insert(0, "src")
from dotenv import load_dotenv

load_dotenv()
from cnapi.get_api_eligible_posts import get_posts_eligible_for_notes
from ops import post_filters
from note_writer import research

posts = get_posts_eligible_for_notes(max_results=100, test_mode=False) or []
print("fetched", len(posts))
kept, info, dropped = post_filters.apply_all(posts)
print("kept", len(kept), "info", info)
for p in kept[:10]:
    pc = getattr(p, "post", p)
    text = (getattr(pc, "text", "") or "").replace("\n", " ").strip()
    sugg = getattr(p, "note_request_suggestions", None) or 0
    qtext = f"{text} {' '.join((s.get('suggestion') or '') for s in sugg if isinstance(s, dict))}"
    q = research.build_web_query(qtext, words=research.build_queries(qtext))
    hit = len(research.cache_sources(q))
    print(f"id={getattr(pc,'post_id',None)} req={len(sugg) if hasattr(sugg,'__len__') else sugg} hit={hit}")
    print("  text:", text[:180])
    print("  q   :", q[:120])
