"""测 wikifacts 后端能否拿到条目正文级证据（零成本）。"""
import os
import sys
sys.path.insert(0, "src")
from dotenv import load_dotenv

load_dotenv()
os.environ["SEARCH_BACKENDS"] = "wikifacts"
from note_writer import research

for q in ["Iran Makran forward base ship", "Iran aircraft carrier navy",
          "Elon Musk pay package Tesla 2018"]:
    src = research.web_search_sources(q)
    print(f"{q!r} -> {len(src)}")
    for s in src[:3]:
        print("  -", s.title[:70], "|", s.url.split('wiki/')[-1][:40] if 'wiki/' in s.url else s.url[:40])
        print("    ", s.snippet[:220])
