"""Regression: notes whose ONLY citation is an X/Twitter post.

Evidence (_analysis_official_notes.json, 75 scored notes, 2026-12-05):
  0/48 High notes cite x.com as their sole URL; 4 Medium + 1 Low do,
  all with total-urls == 1.  An X post by another user is not independent
  evidence.  This detector only flags the pattern; it never loosens a gate.
"""
import os
import unittest

os.environ.setdefault("PYTHONPATH", "src")

from note_writer.text_features import only_internal_sources


class OnlyInternalSourcesTests(unittest.TestCase):
    def test_sole_x_post_flagged(self):
        note = ("The man was not acquitted; according to the linked X post, "
                "he was detained in a mental health unit. "
                "https://x.com/janicea91439399/status/2128772735530610756")
        self.assertTrue(only_internal_sources(note))

    def test_sole_twitter_post_flagged(self):
        note = "Claim false per user. https://twitter.com/someone/status/123"
        self.assertTrue(only_internal_sources(note))

    def test_tco_shortlink_flagged(self):
        note = "See here https://t.co/abc123"
        self.assertTrue(only_internal_sources(note))

    def test_external_source_not_flagged(self):
        note = ("According to Reuters, no evidence. "
                "https://www.reuters.com/world/x")
        self.assertFalse(only_internal_sources(note))

    def test_mixed_internal_and_external_not_flagged(self):
        note = ("Per user https://x.com/someone/status/1 but confirmed by Snopes "
                "https://www.snopes.com/fact-check/x")
        self.assertFalse(only_internal_sources(note))

    def test_no_url_not_flagged(self):
        self.assertFalse(only_internal_sources("A plain correction with no link."))


if __name__ == "__main__":
    unittest.main()
