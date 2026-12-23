"""零额度校验写入链路：test_mode 提交 + 官方 evaluate_note（不发布、不占配额）。

为什么需要：真提交上次发生在 12:34，之后 OAuth token / xurl / 代理 / 字段都可能变，
而"能起草"不等于"能提交"。这条脚本用 test_mode 走完 POST /2/notes 与 POST /2/notes/evaluate。
"""
import sys

sys.path.insert(0, "src")
from dotenv import load_dotenv

load_dotenv()
from cnapi.get_api_eligible_posts import get_posts_eligible_for_notes
from cnapi.oauth2 import evaluate_note
from cnapi.submit_note import submit_note
from data_models import MisleadingTag, ProposedMisleadingNote

posts = get_posts_eligible_for_notes(max_results=100, test_mode=False) or []
print("feed", len(posts))
if not posts:
    raise SystemExit("empty feed; cannot test write path")
pc = getattr(posts[0], "post", posts[0])
pid = str(getattr(pc, "post_id", ""))
print("post_id", pid)

note = ProposedMisleadingNote(
    post_id=pid,
    note_text=("The screenshot in this post does not show the event it claims; "
               "no official record supports it. See the cited coverage for what was verified."),
    misleading_tags=[MisleadingTag.missing_important_context],
)
res = submit_note(note, test_mode=True, verbose_if_failed=True)
print("submit(test_mode) ->", str(res)[:400])
score = evaluate_note(pid, note.note_text)
print("evaluate_note ->", score)

