import sys
sys.path.insert(0, "src")
from dotenv import load_dotenv
load_dotenv()
from ops import search_health

print("ddg_alive:", search_health.ddg_alive())
print("harnyx_alive:", search_health.harnyx_alive())
print("retrieval_ok:", search_health.retrieval_ok())

from cnapi import oauth2
try:
    q = oauth2.get_quota()
    keep = {k: q.get(k) for k in ("daily_writing_limit", "notes_written_in_past_24_hours",
                                  "remaining_quota", "can_write_notes")}
    print("quota:", keep)
except Exception as exc:  # noqa: BLE001
    print("quota ERROR:", repr(exc))
