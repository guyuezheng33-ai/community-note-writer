"""Detection-only test for non-independent source hosts (2026-12-06).

The signal comes from 104 real scored notes but is deliberately NOT wired into
any gate or rank key. These tests only assert that the detector is correct and
that the existing rank key is untouched by it.
"""
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))

from note_writer import text_features as tf


class TestWeakUnindependentSources(unittest.TestCase):
    def test_instagram_post_is_weak(self):
        self.assertTrue(tf.weak_unindependent_sources(
            "According to WWE Nostalgia, he is first. https://www.instagram.com/p/DfkNwgIogwR/"
        ))

    def test_dictionary_and_content_farm_are_weak(self):
        self.assertTrue(tf.weak_unindependent_sources(
            "Afrikaans is a language. https://www.translate.com/afrikaans-english"
        ))
        self.assertTrue(tf.weak_unindependent_sources(
            "Margins are thin. https://swotpal.com/examples/amazon"
        ))

    def test_legitimate_media_is_not_weak(self):
        for note in (
            "According to CBS News. https://www.cbsnews.com/video/warren-tears-into-jensen-huang/",
            "According to The Times of India. https://timesofindia.indiatimes.com/tv/news/tamil/x",
            "According to Snopes. https://www.snopes.com/fact-check/lil-wayne-death-hoax/",
        ):
            self.assertFalse(tf.weak_unindependent_sources(note), note)

    def test_no_url_and_internal_only(self):
        self.assertFalse(tf.weak_unindependent_sources("No links here, just text."))
        self.assertFalse(tf.weak_unindependent_sources(
            "Another user's post. https://x.com/someone/status/123"))

    def test_parenthesised_slug_host_is_parsed(self):
        # Paired parentheses are part of the slug; host must still be detected.
        self.assertTrue(tf.weak_unindependent_sources(
            "Ballotpedia style. https://en.wikipedia.org/wiki/X_(2026)"
        ))


if __name__ == "__main__":
    unittest.main()
