"""只跑检索（不调 LLM）：看 wikifacts 对这个帖子给出什么来源、相关性多强。"""
import json
import sys

sys.path.insert(0, "src")
from dotenv import load_dotenv

load_dotenv()
from cnapi.get_api_eligible_posts import get_posts_eligible_for_notes
from note_writer import research

PID = sys.argv[1] if len(sys.argv) > 1 else "2135361441439903796"
posts = get_posts_eligible_for_notes(max_results=100, test_mode=False) or []
pwc = None
for p in posts:
    if str(getattr(getattr(p, "post", p), "post_id", "")) == PID:
        pwc = p
        break
if pwc is None:
    raise SystemExit("not in feed")
pc = getattr(pwc, "post", pwc)
text = (getattr(pc, "text", "") or "").replace("\n", " ").strip()
sugg = getattr(pwc, "note_request_suggestions", None) or []
ctx = " ".join((s.get("suggestion") or "") for s in sugg if isinstance(s, dict))
qs = research.build_queries(text)
print("post:", text[:120])
print("queries:", qs)
res = research.research_urls(text, None, ctx)
print("available:", res.available, "reason:", res.reason, "weak_only:", res.weak_only)
print("sources:", len(res.sources))
for s in res.sources[:6]:
    print("  -", s.title[:60])
    print("    ", (s.snippet or "")[:150].replace("\n", " "))
print("relevance status:", "max_strength=", max([research.relevance_strength(s, text) for s in res.sources] or [0]),
      " per_source=", [research.relevance_strength(s, text) for s in res.sources])
