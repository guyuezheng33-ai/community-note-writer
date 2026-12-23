"""把本轮存活候选的 (query, key) 落盘，供人工检索桥写缓存时精确对号。"""
import json
import sys
sys.path.insert(0, "src")
from dotenv import load_dotenv

load_dotenv()
from cnapi.get_api_eligible_posts import get_posts_eligible_for_notes
from ops import post_filters
from note_writer import research

posts = get_posts_eligible_for_notes(max_results=100, test_mode=False) or []
kept, info, _ = post_filters.apply_all(posts)
out = []
for p in kept:
    pc = getattr(p, "post", p)
    text = (getattr(pc, "text", "") or "").replace("\n", " ").strip()
    sugg = getattr(p, "note_request_suggestions", None) or []
    qtext = f"{text} {' '.join((s.get('suggestion') or '') for s in sugg if isinstance(s, dict))}"
    q = research.build_web_query(qtext, words=research.build_queries(qtext))
    if not q:
        continue
    out.append({
        "id": str(getattr(pc, "post_id", "")),
        "lang": getattr(pc, "lang", None),
        "req": len(sugg),
        "text": text[:200],
        "query": q,
        "key": research._cache_key(q),
    })
json.dump(out, open("data/ops/harvest_keys.json", "w", encoding="utf-8"), ensure_ascii=False, indent=1)
print("survivors with query:", len(out))
for r in out[:12]:
    print(f"{r['id']} lang={r['lang']} req={r['req']} key={r['key']}")
    print("   ", r["text"][:110])
