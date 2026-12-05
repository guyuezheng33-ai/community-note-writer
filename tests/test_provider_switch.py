"""§6 provider 单点开关：只改 LLM_PROVIDER，路线 A / B 的业务路径随之切换。"""
import json
import os
import sys
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import main as main_mod
from data_models import Post, PostWithContext
from note_writer import llm_util, write_note
from note_writer import provider as llm_provider

_JSON_NOTE = {"decision": "NOT ENOUGH EVIDENCE", "note_text": "", "misleading_tags": []}


def _post():
    return PostWithContext(post=Post(post_id="1", author_id="2", created_at=datetime(2026, 12, 12, tzinfo=UTC),
                                     text="claim", media=[]))


class TestSpecs(unittest.TestCase):
    def test_route_a_and_b(self):
        with mock.patch.dict(os.environ, {"LLM_PROVIDER": "openweight", "OPENWEIGHT_MODEL": "qwen3.8-27b"}):
            s = llm_provider.current()
            self.assertEqual((s.route, s.open_weights, s.external_research), ("A", True, True))
            self.assertEqual(main_mod._provider_model(), ("openweight", "qwen3.8-27b"))
            self.assertIn("route=A", llm_provider.route_line())
        with mock.patch.dict(os.environ, {"LLM_PROVIDER": "xai", "XAI_MODEL": ""}):
            s = llm_provider.current()
            self.assertEqual((s.route, s.open_weights, s.external_research), ("B", False, False))
            self.assertEqual(main_mod._provider_spec("xai")[0], "XAI_API_KEY")
            self.assertIn("NOT bonus-eligible", llm_provider.route_line())

    def test_unknown_provider_keeps_old_accounting(self):
        self.assertEqual(main_mod._provider_spec("nope"), ("XAI_API_KEY", "XAI_MODEL", "grok-4.3"))


class TestBusinessPathFollowsSwitch(unittest.TestCase):
    def test_openweight_runs_research_xai_does_not(self):
        from note_writer import research
        fake = research.ResearchResult(urls=[], reason="none", available=False)
        for prov, expect in (("openweight", 1), ("xai", 0)):
            with mock.patch.dict(os.environ, {"LLM_PROVIDER": prov}), \
                 mock.patch.object(research, "research_urls", return_value=fake) as r, \
                 mock.patch.object(write_note, "get_grok_search_json_response", return_value=_JSON_NOTE):
                write_note.research_post_and_write_note(_post())
            self.assertEqual(r.call_count, expect, prov)

    def test_llm_dispatch(self):
        with mock.patch.dict(os.environ, {"LLM_PROVIDER": "openweight"}), \
             mock.patch.object(llm_util, "_make_openweight_request", return_value=json.dumps(_JSON_NOTE)) as ow, \
             mock.patch.object(llm_util, "_make_request") as xa:
            llm_util.get_grok_search_json_response("p", {})
        self.assertEqual((ow.call_count, xa.call_count), (1, 0))
        with mock.patch.dict(os.environ, {"LLM_PROVIDER": "xai", "XAI_MODEL": "grok-test"}), \
             mock.patch.object(llm_util, "_make_openweight_request") as ow, \
             mock.patch.object(llm_util, "_make_request", return_value=json.dumps(_JSON_NOTE)) as xa:
            llm_util.get_grok_search_json_response("p", {})
        self.assertEqual((ow.call_count, xa.call_count), (0, 1))
        self.assertEqual(xa.call_args.args[0]["model"], "grok-test", "XAI_MODEL must reach the request")


if __name__ == "__main__":
    unittest.main()
