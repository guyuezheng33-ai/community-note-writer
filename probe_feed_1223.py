import os, sys, statistics
sys.path.insert(0, "src")
from dotenv import load_dotenv
load_dotenv()
from cnapi.get_api_eligible_posts import get_posts_eligible_for_notes

posts = get_posts_eligible_for_notes() or []
if isinstance(posts, dict):
    posts = posts.get("posts") or posts.get("data") or []
print("total", len(posts))
if posts:
    print("keys", sorted(posts[0].keys())[:20])
rows = []
for p in posts:
    imp = p.get("impressions") or p.get("view_count") or 0
    nreq = p.get("note_request_count")
    if nreq is None:
        nr = p.get("note_requests")
        nreq = len(nr) if isinstance(nr, list) else 0
    rows.append((int(imp), int(nreq), p.get("lang") or "?", p.get("id")))
rows.sort(reverse=True)
print("with_requests", sum(1 for r in rows if r[1] > 0))
for r in rows[:14]:
    print("imp=%d req=%s lang=%s id=%s" % r)
imp = [r[0] for r in rows]
print("imp p50=%s p90=%s max=%s" % (statistics.median(imp), imp[int(len(imp) * 0.9)], max(imp)))
