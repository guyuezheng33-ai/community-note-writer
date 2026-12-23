"""对指定 post_id 跑一次真实检索+起草（不提交），看 wikifacts 通道到底能不能出 note。

用法：python scripts\probe_one_post.py --id 2135361441439903796
"""
import argparse
import sys
import time

sys.path.insert(0, "src")
from dotenv import load_dotenv

load_dotenv()
from cnapi.get_api_eligible_posts import get_posts_eligible_for_notes
from note_writer.write_note import research_post_and_write_note

ap = argparse.ArgumentParser()
ap.add_argument("--id", required=True)
a = ap.parse_args()

posts = get_posts_eligible_for_notes(max_results=100, test_mode=False) or []
target = None
for p in posts:
    pc = getattr(p, "post", p)
    if str(getattr(pc, "post_id", "")) == a.id:
        target = p
        break
if target is None:
    raise SystemExit("post not in current feed")

pc = getattr(target, "post", target)
print("post:", (getattr(pc, "text", "") or "")[:160].replace("\n", " "))
t0 = time.time()
res = research_post_and_write_note(target, 0)
print("elapsed", int(time.time() - t0), "s")
print("result:", type(res).__name__)
print("note:", getattr(res, "note", None) or getattr(res, "reason", None))
print("tags:", getattr(res, "tags", None))
print("sources:", [u[:70] for u in (getattr(res, "sources", None) or [])][:5])
