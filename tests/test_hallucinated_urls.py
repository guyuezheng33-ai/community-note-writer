"""Deterministic detector for URLs a note cites that research never provided.

Real 2026-12-04 failure: an openweight note cited
  https://www.aljazeera.com/news/2026-10-24/is-iran-planning-attacks-on-americans-why-is-the-us-on-alert
which returned 404 and got its note thrown away by the URL gate — even though
research had supplied 37 live sources. The 27B model "repaired" the slug. The
detector must flag this, while leaving verbatim-cited URLs alone.
"""
import sys
from pathlib import Path
from unittest import TestCase

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from note_writer.text_features import hallucinated_urls

CONTEXT = (
    "Source links suggested by note requesters (found by external research, use verbatim only):\n"
    "- https://www.aljazeera.com/news/2026-10-24/iran-attack-alert-live — Al Jazeera — live\n"
    "- https://www.snopes.com/fact-check/iran-alert — Snopes — live\n"
)


class TestHallucinatedUrls(TestCase):
    def test_flags_repaired_slug_as_hallucination(self):
        note = ("The alert is about attacks on U.S. personnel abroad, not the U.S. "
                "itself. According to Al Jazeera, https://www.aljazeera.com/news/"
                "2026-10-24/is-iran-planning-attacks-on-americans-why-is-the-us-on-alert")
        bad = hallucinated_urls(note, CONTEXT)
        self.assertEqual(len(bad), 1)
        self.assertIn("is-iran-planning-attacks-on-americans", bad[0])

    def test_verbatim_url_not_flagged(self):
        note = ("The alert concerns attacks on U.S. personnel abroad. "
                "https://www.aljazeera.com/news/2026-10-24/iran-attack-alert-live")
        self.assertEqual(hallucinated_urls(note, CONTEXT), [])

    def test_trailing_punctuation_does_not_false_positive(self):
        note = "See https://www.snopes.com/fact-check/iran-alert."
        self.assertEqual(hallucinated_urls(note, CONTEXT), [])

    def test_no_context_means_no_detection(self):
        # Non-openweight / research-empty path: no whitelist -> don't touch.
        note = "See https://anything.example.com/x"
        self.assertEqual(hallucinated_urls(note, None), [])
        self.assertEqual(hallucinated_urls(note, ""), [])

    def test_no_url_in_note(self):
        self.assertEqual(hallucinated_urls("A note with no links.", CONTEXT), [])

    def test_context_without_url_section(self):
        # Post description with no injected URLs -> no whitelist.
        self.assertEqual(hallucinated_urls("See https://x.example.com/a", "just text"), [])


if __name__ == "__main__":
    import unittest
    unittest.main()
