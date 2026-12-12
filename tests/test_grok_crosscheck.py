"""src/offline/grok_crosscheck.py 的纯函数测试（不触网）。"""
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

from offline import grok_crosscheck as gc


def _note(status, text="note text", post_text="post text", tags=None, nid="1", pid="99"):
    return {"id": nid, "status": status,
            "info": {"text": text, "post_id": pid, "post_text": post_text,
                     "misleading_tags": tags or []}}


def test_resolved_filters_pending():
    notes = [_note(gc.HELPFUL), _note("needs_more_ratings"), _note(gc.NOT_HELPFUL)]
    assert len(gc.resolved(notes)) == 2


def test_note_and_post_text_tolerate_missing():
    assert gc.note_text({}) == ""
    assert gc.post_text_of({"info": None}) == ""


def test_build_messages_includes_post_and_note():
    msgs = gc.build_messages("the post", "the note", ["missing_context"])
    assert msgs[0]["role"] == "system"
    body = msgs[1]["content"]
    assert "the post" in body and "the note" in body and "missing_context" in body


def test_build_messages_marks_missing_post_text():
    body = gc.build_messages("", "note only")[1]["content"]
    assert "(post text unavailable)" in body


def test_parse_verdict_plain_json():
    v = gc.parse_verdict('{"verdict":"helpful","confidence":0.8,"reason":"r"}')
    assert v["verdict"] == "helpful" and v["confidence"] == 0.8


def test_parse_verdict_fenced_and_padded():
    raw = 'Sure!\n```json\n{"verdict": "not_helpful", "reason": "x"}\n```\nDone.'
    assert gc.parse_verdict(raw)["verdict"] == "not_helpful"


def test_parse_verdict_rejects_garbage_and_unknown_verdict():
    assert gc.parse_verdict("") is None
    assert gc.parse_verdict("no json here") is None
    assert gc.parse_verdict('{"verdict":"maybe"}') is None


def test_parse_verdict_skips_broken_object_then_finds_good_one():
    raw = '{broken} then {"verdict":"helpful"}'
    assert gc.parse_verdict(raw)["verdict"] == "helpful"


def test_confusion_math():
    pairs = [{"actual": True, "predicted": True},    # tp
             {"actual": False, "predicted": True},   # fp (dangerous)
             {"actual": False, "predicted": False},  # tn
             {"actual": True, "predicted": False}]   # fn
    c = gc.confusion(pairs)
    assert (c["tp"], c["fp"], c["tn"], c["fn"]) == (1, 1, 1, 1)
    assert c["agreement"] == 0.5 and c["dangerous_misses"] == 1


def test_confusion_empty_is_safe():
    c = gc.confusion([])
    assert c["n"] == 0 and c["agreement"] == 0.0
    assert "0 comparable notes" in gc.summarize([])


def test_summarize_reports_agreement():
    s = gc.summarize([{"actual": True, "predicted": True}])
    assert "n=1" in s and "100%" in s


def test_load_post_texts_reads_only_submit_events(tmp_path):
    p = tmp_path / "events.jsonl"
    rows = [
        {"stage": "submit", "post_id": "p1", "post_text": "hello"},
        {"stage": "llm", "post_id": "p2", "text": "no post_text key here"},
        {"stage": "submit", "post_id": "p3"},  # no text -> skipped
        "{broken json}",
    ]
    p.write_text("\n".join(json.dumps(r) if isinstance(r, dict) else r for r in rows),
                 encoding="utf-8")
    m = gc.load_post_texts(str(p))
    assert m == {"p1": "hello"}


def test_load_post_texts_missing_file_is_empty():
    assert gc.load_post_texts(os.path.join(os.sep, "no", "such", "events.jsonl")) == {}


def test_load_notes_json_accepts_list_and_envelope(tmp_path):
    p = tmp_path / "d.json"
    p.write_text(json.dumps([_note(gc.HELPFUL)]), encoding="utf-8")
    assert len(gc.load_notes_json(str(p))) == 1
    p.write_text(json.dumps({"data": [_note(gc.HELPFUL)]}), encoding="utf-8")
    assert len(gc.load_notes_json(str(p))) == 1