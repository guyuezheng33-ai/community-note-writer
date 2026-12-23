"""验证：缓存里的来源能不能通过流水线的相关性过滤（这是"有缓存但用不上"的隐患点）。"""
import json
import sys
from pathlib import Path
sys.path.insert(0, "src")
from dotenv import load_dotenv
load_dotenv()
from note_writer import research

cache = Path("data/ops/search_cache")
claims = {
    "c89d63972a4ac4f84123": "Florian Dussoulier says David Lisnard wants to defend non-reimbursed medical consultations",
    "71c26b274b084a26efc3": "This is what the iPhone 18 looks like; it is currently in mass production with completely new back design",
    "91956a3e8c6ccb5288dd": "The idea that a so-called multibillionaire like Trump is somehow self-made",
}
for key, claim in claims.items():
    f = cache / f"{key}.json"
    if not f.exists():
        print(key, "MISSING file")
        continue
    d = json.loads(f.read_text(encoding="utf-8"))
    rows = d.get("sources") or []
    scored = [(research.relevance_strength(research.SourceItem(url=r["url"], title=r.get("title", ""),
                                                              snippet=r.get("snippet", "")), claim),
              r["title"][:50]) for r in rows]
    print(f"{key}: n={len(rows)} strengths={[s for s,_ in scored]}")
    for s, t in scored:
        print(f"   {s}  {t}")
