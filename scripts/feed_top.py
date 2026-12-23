"""列出真实 feed（200 条）里值得写的候选：帖子文本、请求数、真实 query、缓存命中。"""
import os
import sys
sys.path.insert(0, "src")
from dotenv import load_dotenv
load_dotenv()
from cnapi.get_api_eligible_posts import get_posts_eligible_for_notes
from note_writer import research

posts = get_posts_eligible_for_notes(max_results=100, test_mode=False) or []
print("fetched", len(posts))
rows = []
for p in posts:
    pc = getattr(p, "post", p)
    text = (getattr(pc, "text", "") or "").replace("\n", " ").strip()
    if len(text) < 40:
        continue
    sugg = getattr(p, "note_request_suggestions", None) or []
    req = " ".join((s.get("suggestion") or s.get("text") or "") for s in sugg[:2] if isinstance(s, dict))
    qtext = f"{text} {req}".strip()
    try:
        q = research.build_web_query(qtext, words=research.build_queries(qtext))
    except Exception:  # noqa: BLE001
        q = ""
    hit = len(research.cache_sources(q)) if q else 0
    rows.append((len(sugg), hit, q, text, getattr(pc, "lang", None), getattr(pc, "post_id", None)))
rows.sort(key=lambda r: (-r[0], -r[1]))
print("candidates", len(rows))
for req, hit, q, text, lang, pid in rows[:12]:
    print(f"req={req} hit={hit} lang={lang} id={pid}")
    print(f"   text: {text[:140]}")
    print(f"   q   : {q[:110]}")
