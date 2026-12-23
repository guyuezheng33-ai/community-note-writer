"""端到端：用"已缓存来源"直接喂给起草链，验证 相关性过滤 → LLM → note 是否真的通。

缓存查找本身另有单测覆盖；这里验证的是"有来源以后能不能写出 note"这一段。
"""
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, "src")
from dotenv import load_dotenv

load_dotenv()

from data_models import Post, PostWithContext  # noqa: E402
from note_writer import research  # noqa: E402

CACHE_FILE = Path("data/ops/search_cache/c89d63972a4ac4f84123.json")
CLAIM = ("Florian Dussoulier : David Lisnard veut défendre les consultations médicales non "
         "remboursées, et il assume de privatiser une partie de la Sécu.")

raw = json.loads(CACHE_FILE.read_text(encoding="utf-8"))
sources = [research.SourceItem(url=r["url"], title=r.get("title", ""), snippet=r.get("snippet", ""))
           for r in raw["sources"]]
print("cached sources:", len(sources))

_orig = research.research_urls


def fake_research_urls(*a, **kw):
    return research.ResearchResult(urls=[s.url for s in sources], queries=["cached"],
                                   reason="cache", available=True, sources=sources,
                                   factcheck_hits=0, authoritative_hits=len(sources), weak_only=False)


research.research_urls = fake_research_urls

from note_writer.write_note import research_post_and_write_note  # noqa: E402

post = Post(post_id="synthetic-1", author_id="synthetic", created_at=datetime.now(timezone.utc),
            text=CLAIM, media=[], lang="fr")
res = research_post_and_write_note(PostWithContext(post=post))
print("note:", bool(res.note), "| refusal:", res.refusal, "| error:", getattr(res, "error", None))
if res.note:
    print("---- NOTE ----")
    print(res.note.note_text[:700])
    print("tags:", res.note.misleading_tags)
research.research_urls = _orig
