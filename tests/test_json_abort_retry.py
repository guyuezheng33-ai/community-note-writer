"""12-04 pm2 真实失败：百炼 JSON 模式 400 InvalidParameter（生成中止）应重试一次，其他 400 不重试。"""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from note_writer import llm_util

ABORT_BODY = ('{"error":{"message":"<400> InternalError.Algo.InvalidParameter: Model output became abnormal '
              'while generating a JSON response for response_format. The generation was aborted because the '
              'partial output may be incomplete or invalid JSON. Please retry the request or adjust your prompt '
              'or JSON schema.","type":"invalid_request_error","code":"invalid_parameter_error"}}')
OK_BODY = {"choices": [{"message": {"content": '{"decision":"NO NOTE NEEDED","note_text":"","misleading_tags":[]}'}}]}


def _resp(status, text="", js=None):
    r = mock.Mock(status_code=status, text=text, headers={})
    r.json.return_value = js
    return r


class TestJsonAbortRetry(unittest.TestCase):
    def test_abort_400_retried_once_then_succeeds(self):
        with mock.patch.object(llm_util.requests, "post",
                               side_effect=[_resp(400, ABORT_BODY), _resp(200, js=OK_BODY)]) as post, \
             mock.patch.object(llm_util.time, "sleep"):
            out = llm_util._make_openweight_request({"model": "m"})
        self.assertIn("NO NOTE NEEDED", out)
        self.assertEqual(post.call_count, 2)

    def test_abort_400_twice_fails_after_one_retry(self):
        with mock.patch.object(llm_util.requests, "post",
                               side_effect=[_resp(400, ABORT_BODY), _resp(400, ABORT_BODY)]) as post, \
             mock.patch.object(llm_util.time, "sleep"), \
             self.assertRaisesRegex(Exception, "Error making request: 400"):
            llm_util._make_openweight_request({"model": "m"})
        self.assertEqual(post.call_count, 2)

    def test_other_400_not_retried(self):
        with mock.patch.object(llm_util.requests, "post",
                               side_effect=[_resp(400, '{"error":{"message":"bad model name"}}')]) as post, \
             self.assertRaisesRegex(Exception, "Error making request: 400"):
            llm_util._make_openweight_request({"model": "m"})
        self.assertEqual(post.call_count, 1)


if __name__ == "__main__":
    unittest.main()
