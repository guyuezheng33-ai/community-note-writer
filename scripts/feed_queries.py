"""列出当前 feed 候选 + 其真实 query + 是否有缓存命中（不联网、不调 LLM）。"""
import os
import sys
sys.path.insert(0, "src")
from dotenv import load_dotenv
load_dotenv()
from cnapi.get_api_eligible_posts import get_posts_eligible_for_notes
from note_writer import research

posts = get_posts_eligible_for_notes(test_mode=False) or []
if isinstance(posts, dict):
    posts = posts.get("posts") or []
print("total", len(posts), "cwd", os.getcwd())
print("cache dir resolved:", os.path.abspath(research._cache_dir()))
for p in posts[:40]:
    pc = getattr(p, "post", p)
    text = (getattr(pc, "text", "") or "").replace("\n", " ")
    if len(text) < 40:
        continue
    req = " ".join((s.get("suggestion") or s.get("text") or "")
                   for s in (getattr(p, "note_request_suggestions", None) or [])[:2]
                   if isinstance(s, dict))
    qtext = f"{text} {req}".strip()
    q = research.build_web_query(qtext, words=research.build_queries(qtext))
    hit = len(research.cache_sources(q)) if q else 0
    if hit:
        mark = "HIT"
    else:
        mark = "   "
    print(f"{mark} id={getattr(pc, 'post_id', None)} req={len(getattr(p, 'note_request_suggestions', None) or [])} "
          f"q=\"{q[:70]}\"")
    print(f"      text: {text[:90]}")
