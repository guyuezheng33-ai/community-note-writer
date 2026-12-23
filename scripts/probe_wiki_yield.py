"""抽样看 wikifacts 通道对英文候选的相关性分布（只检索、不调 LLM，零成本）。"""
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
print("kept", len(kept))

rows = []
MAX_SAMPLE = 8
for p in kept:
    if len(rows) >= MAX_SAMPLE:
        break
    pc = getattr(p, "post", p)
    lang = (getattr(pc, "lang", "") or "").lower()
    if lang not in ("en", "es", "fr", "de", "it", "pt", "tr", "id"):
        continue
    text = (getattr(pc, "text", "") or "").replace("\n", " ").strip()
    if len(text) < 60:
        continue
    sugg = getattr(p, "note_request_suggestions", None) or []
    ctx = " ".join((s.get("suggestion") or "") for s in sugg if isinstance(s, dict))
    res = research.research_urls(text, None, ctx)
    strengths = [research.relevance_strength(s, text) for s in res.sources]
    rows.append({
        "id": str(getattr(pc, "post_id", "")),
        "lang": lang, "n": len(res.sources),
        "max": max(strengths) if strengths else 0,
        "pos": sum(1 for s in strengths if s > 0),
        "text": text[:120],
        "titles": [s.title[:60] for s in res.sources[:2]],
        "reason": (res.reason or "")[:110],
    })

rows.sort(key=lambda r: -r["max"])
json.dump(rows, open("data/ops/wiki_yield_probe.json", "w", encoding="utf-8"),
          ensure_ascii=False, indent=1)
print("sampled", len(rows), "| max>=1:", sum(1 for r in rows if r["max"] >= 1),
      "| max>=2:", sum(1 for r in rows if r["max"] >= 2))
for r in rows[:10]:
    print(f"id={r['id']} {r['lang']} n={r['n']} max={r['max']} pos={r['pos']}")
    print("   ", r["text"][:100])
    print("   titles:", r["titles"])
