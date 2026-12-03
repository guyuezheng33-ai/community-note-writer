"""The model occasionally wraps or appends content around its JSON object.

These are pure FORMAT issues, not quality issues: the first complete JSON object
is the model's real answer. The parser must recover it without changing any
downstream gate/threshold/selection decision, while still rejecting genuinely
malformed output (counterexamples pinned here).
"""
import sys
from pathlib import Path
from unittest import TestCase

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from note_writer.llm_util import _parse_json_object


class TestParseJsonRobust(TestCase):
    def test_clean_object(self):
        r = _parse_json_object('{"decision":"WRITE NOTE","note_text":"x"}')
        assert r["decision"] == "WRITE NOTE"

    def test_trailing_text_after_object(self):
        r = _parse_json_object(
            '{"decision":"WRITE NOTE","note_text":"x"}\n\nHere is the note.'
        )
        assert r["decision"] == "WRITE NOTE"

    def test_two_consecutive_objects_takes_first(self):
        # The real failure mode behind "Extra data: line 1 column 28".
        r = _parse_json_object(
            '{"decision":"WRITE NOTE","note_text":"x"}{"decision":"NO NOTE NEEDED"}'
        )
        assert r["decision"] == "WRITE NOTE"

    def test_anthropic_text_wrapper(self):
        # Model returned {"type":"text","text":"<json string>"}.
        inner = '{"decision":"WRITE NOTE","note_text":"x"}'
        import json

        r = _parse_json_object(json.dumps({"type": "text", "text": inner}))
        assert r["decision"] == "WRITE NOTE"

    def test_markdown_fence(self):
        r = _parse_json_object('```json\n{"decision":"WRITE NOTE","note_text":"x"}\n```')
        assert r["decision"] == "WRITE NOTE"

    def test_rejects_no_object(self):
        with self.assertRaises(ValueError):
            _parse_json_object("not json at all")

    def test_rejects_non_object_value(self):
        # A JSON array is valid JSON but not an object; raw_decode returns list.
        # The helper skips it and finds no dict -> ValueError.
        with self.assertRaises(ValueError):
            _parse_json_object("[1,2,3]")

    def test_rejects_truncated_object(self):
        with self.assertRaises(ValueError):
            _parse_json_object('{"decision":"WRITE NOTE","note_text":')
