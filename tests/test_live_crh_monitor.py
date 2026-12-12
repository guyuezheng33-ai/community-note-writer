"""live CRH monitor observability fix: valid note.fields + CRH 口径.

Regression for the 2026-12-13 finding: the monitor queried an invalid
note field (created_at), which the notes_written API rejects, so the live
primary-metric check could not run at all. The API only accepts
id,info,status,test_result,scoring_status and carries no note timestamp.
"""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from ops import live_crh_monitor as m

VALID_FIELDS = {"id", "info", "status", "test_result", "scoring_status"}


def _first_path_from_fetch(responses):
    """Drive fetch_live_notes with mocked run_xurl and capture the requested path."""
    calls = []

    def fake_run_xurl(argv):
        calls.append(argv[1])
        return responses.pop(0)

    with mock.patch.object(m, "run_xurl", side_effect=fake_run_xurl):
        m.fetch_live_notes()
    return calls


class LiveCrhMonitorFields(unittest.TestCase):
    def test_query_uses_only_api_valid_note_fields(self):
        paths = _first_path_from_fetch([{"data": [], "meta": {}}])
        self.assertEqual(len(paths), 1)
        path = paths[0]
        self.assertIn("test_mode=false", path)
        field_part = path.split("note.fields=")[1].split("&")[0]
        fields = set(field_part.split(","))
        self.assertTrue(fields, "note.fields must not be empty")
        self.assertTrue(fields.issubset(VALID_FIELDS),
                        f"invalid note fields: {fields - VALID_FIELDS}")
        self.assertNotIn("created_at", fields)

    def test_pagination_reuses_same_valid_fields(self):
        paths = _first_path_from_fetch([
            {"data": [{"id": "1", "status": m.CRH}], "meta": {"next_token": "t"}},
            {"data": [], "meta": {}},
        ])
        self.assertEqual(len(paths), 2)
        for path in paths:
            field_part = path.split("note.fields=")[1].split("&")[0]
            self.assertTrue(set(field_part.split(",")).issubset(VALID_FIELDS))
        self.assertIn("pagination_token=t", paths[1])

    def test_dry_shape_crh_口径_and_week_math(self):
        s = m.dry_shape()
        self.assertEqual((s["crh"], s["crnh"], s["pending"]), (3, 1, 1))
        self.assertEqual(s["crh_by_week"]["w1"], 1)
        self.assertEqual(s["crh_by_week"]["w2"], 1)
        self.assertEqual(s["crh_by_week"]["no_timestamp"], 1)
        # CRNH and pending notes must never be counted as CRH.
        self.assertEqual(s["crh_by_week"]["outside_scoring_window"], 0)

    def test_classify_is_strict_on_official_status(self):
        self.assertEqual(m.classify({"status": m.CRH}), "crh")
        self.assertEqual(m.classify({"status": m.CRNH}), "crnh")
        # ClaimOpinion High is not a status value; empty/unknown -> pending.
        self.assertEqual(m.classify({"status": ""}), "pending")
        self.assertEqual(m.classify({"status": "HIGH"}), "pending")
        self.assertEqual(m.classify({}), "pending")
