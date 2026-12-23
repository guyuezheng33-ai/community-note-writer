"""对带 suggested_source_links 的候选跑真实检索（不调 LLM），看证据强度够不够过 precheck。"""
import sys

sys.path.insert(0, "src")
from dotenv import load_dotenv

load_dotenv()
import os

os.environ.setdefault("MIN_NOTE_REQUESTS", "1")
from cnapi.get_api_eligible_posts import get_posts_eligible_for_notes
from ops import post_filters
from note_writer import research

posts = get_posts_eligible_for_notes(max_results=100, test_mode=False) or []
kept, _, _ = post_filters.apply_all(posts)

seeded = []
for p in kept:
    links = getattr(p, "suggested_source_links_with_counts", None) or []
    if links:
        seeded.append(p)
print("kept", len(kept), "seeded", len(seeded))

for p in seeded[:3]:
    pc = getattr(p, "post", p)
    text = (getattr(pc, "text", "") or "").strip()
    sugg = getattr(p, "note_request_suggestions", None) or []
    ctx = " ".join((s.get("suggestion") or "") for s in sugg if isinstance(s, dict))
    seeds = []
    for it in (getattr(p, "suggested_source_links_with_counts", None) or [])[:5]:
        u = it.get("url") if isinstance(it, dict) else str(it or "")
        if u:
            seeds.append(u)
    res = research.research_urls(text, None, ctx, seed_urls=seeds)
    strengths = sorted((research.relevance_strength(s, text) for s in res.sources), reverse=True)
    print(f"\nid={getattr(pc,'post_id','')} lang={getattr(pc,'lang','')} seeds={len(seeds)} src={len(res.sources)}")
    print("  text:", text[:120].replace("\n", " "))
    print("  strengths:", strengths[:5])
    for s in res.sources[:3]:
        print("   -", s.title[:60], "|", (s.snippet or "")[:90])
