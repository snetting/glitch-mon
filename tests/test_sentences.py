"""Run with: python -m unittest discover -s tests -v"""
import asyncio
from contextlib import closing
import importlib.util
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, patch

import httpx


class SentenceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        server = Path(__file__).resolve().parents[1] / "server"
        spec = importlib.util.spec_from_file_location("glitch_server", server / "main.py")
        self.app = importlib.util.module_from_spec(spec)
        dictionary = Path(self.temp.name) / "dictionary"
        dictionary.write_text("moon\nstar\nnight\ncloud\nwent\ntong\nides\nRico\nOSHA\n")
        filter_spec = importlib.util.spec_from_file_location("word_filter", server / "word_filter.py")
        self.word_filter = importlib.util.module_from_spec(filter_spec)
        previous = os.getcwd()
        try:
            os.chdir(server)
            with patch.dict(os.environ, {
                "DB_FILE": str(Path(self.temp.name) / "test.db"),
                "SENTENCE_DICTIONARY": str(dictionary), "SENTENCE_MIN_ZIPF": "3.5",
            }):
                filter_spec.loader.exec_module(self.word_filter)
                with patch.dict(sys.modules, {"word_filter": self.word_filter}):
                    spec.loader.exec_module(self.app)
        finally:
            os.chdir(previous)
        self.app.LLM_API_TOKEN = "test-token"
        self.now = time.time()

    def add_words(self, words, timestamp=None):
        with closing(sqlite3.connect(self.app.DB_FILE)) as conn, conn:
            conn.execute("INSERT INTO anomalies (timestamp, detected_words) VALUES (?, ?)",
                         (self.now if timestamp is None else timestamp, words))

    def llm(self, content):
        client = AsyncMock()
        client.post.return_value = httpx.Response(
            200, json={"choices": [{"message": {"content": content}}]},
            request=httpx.Request("POST", "https://example.test"))
        context = AsyncMock()
        context.__aenter__.return_value = client
        return patch.object(self.app.httpx, "AsyncClient", return_value=context), client

    async def test_threshold_uses_distinct_valid_words_without_calling_llm(self):
        self.add_words("Moon, moon, STAR, <script>alert(1)</script>")
        with patch.object(self.app.httpx, "AsyncClient") as client:
            result = await self.app.sentence_for_window(self.app.SentenceWindow())
        self.assertEqual(result["status"], "waiting")
        self.assertEqual(result["words"], ["moon", "star"])
        client.assert_not_called()

    async def test_exact_custom_range_and_thinking_removed(self):
        self.add_words("moon, star, night", self.now - 10)
        self.add_words("outside", self.now - 100)
        self.add_words("future", self.now + 100)
        mock, client = self.llm("<think>private reasoning</think> The moon and star light the night.")
        with mock:
            result = await self.app.sentence_for_window(self.app.SentenceWindow(start=self.now - 20, end=self.now))
        self.assertEqual(result["status"], "ready")
        self.assertEqual(result["sentence"], "The moon and star light the night.")
        self.assertEqual(result["words"], ["moon", "night", "star"])
        self.assertNotIn("outside", client.post.call_args.kwargs["json"]["messages"][1]["content"])

    async def test_simultaneous_windows_share_persistent_cache(self):
        self.add_words("moon, star, night")
        mock, client = self.llm("The moon and star light the night.")
        with mock:
            results = await asyncio.gather(*[
                self.app.sentence_for_window(self.app.SentenceWindow(time_span=span))
                for span in ("1h", "24h", "all")])
        self.assertTrue(all(result["status"] == "ready" for result in results))
        self.assertEqual(client.post.await_count, 1)
        with closing(sqlite3.connect(self.app.DB_FILE)) as conn, conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM sentences").fetchone()[0], 1)

    async def test_missing_words_are_rejected_and_errors_back_off(self):
        self.add_words("moon, star, night")
        mock, client = self.llm("The moon shines.")
        with mock:
            for _ in range(2):
                result = await self.app.sentence_for_window(self.app.SentenceWindow())
                self.assertEqual(result["status"], "error")
        self.assertEqual(client.post.await_count, 1)

    async def test_upstream_timeout_is_recoverable(self):
        self.add_words("moon, star, night")
        mock, client = self.llm("")
        client.post.side_effect = httpx.ReadTimeout("private endpoint details")
        with mock:
            result = await self.app.sentence_for_window(self.app.SentenceWindow())
        self.assertEqual(result["status"], "error")
        self.assertNotIn("private", str(result))

    async def test_changed_word_set_generates_new_sentence(self):
        self.add_words("moon, star, night")
        mock, client = self.llm("The moon and star light the night.")
        with mock:
            await self.app.sentence_for_window(self.app.SentenceWindow())
            self.add_words("cloud")
            client.post.return_value = httpx.Response(
                200, json={"choices": [{"message": {"content": "A cloud hides the moon and star at night."}}]},
                request=httpx.Request("POST", "https://example.test"))
            result = await self.app.sentence_for_window(self.app.SentenceWindow())
        self.assertEqual(result["status"], "ready")
        self.assertEqual(client.post.await_count, 2)

    async def test_invalid_window_and_missing_configuration(self):
        for window in (self.app.SentenceWindow(time_span="bad"),
                       self.app.SentenceWindow(start=20, end=10),
                       self.app.SentenceWindow(start=10)):
            with self.assertRaises(self.app.HTTPException):
                await self.app.sentence_for_window(window)
        self.add_words("moon, star, night")
        self.app.LLM_API_TOKEN = ""
        result = await self.app.sentence_for_window(self.app.SentenceWindow())
        self.assertEqual(result["status"], "unavailable")

    async def test_filters_obscure_words_names_and_acronyms_before_threshold(self):
        self.add_words("went, tong, rico, osha, ides")
        with patch.object(self.app.httpx, "AsyncClient") as client:
            result = await self.app.sentence_for_window(self.app.SentenceWindow())
        self.assertEqual(result["status"], "waiting")
        self.assertEqual(result["words"], ["went"])
        excluded = {item["word"]: item for item in result["vocabulary"]["excluded"]}
        self.assertEqual(set(excluded), {"tong", "rico", "osha", "ides"})
        self.assertIn("Uncommon", excluded["tong"]["reason"])
        self.assertIn("name or acronym", excluded["rico"]["reason"])
        client.assert_not_called()

    async def test_raw_detections_preserved_and_excluded_words_never_sent(self):
        original = "moon, star, night, Rico, OSHA, tong, ides"
        self.add_words(original)
        stats = await self.app.get_stats("all")
        self.assertEqual(stats["anomalies"][0]["detected_words"], original)
        self.assertEqual(stats["sentence_vocabulary"]["words"], ["moon", "night", "star"])
        mock, client = self.llm("The moon and star light the night.")
        with mock:
            result = await self.app.sentence_for_window(self.app.SentenceWindow())
        self.assertEqual(result["status"], "ready")
        import json
        supplied = json.loads(client.post.call_args.kwargs["json"]["messages"][1]["content"])
        self.assertEqual(supplied["words"], ["moon", "night", "star"])

    def test_frequency_cutoff_can_be_tuned(self):
        with patch.object(self.word_filter, "MIN_FREQUENCY", 8):
            self.word_filter.assess_word.cache_clear()
            result = self.word_filter.sentence_vocabulary([{"detected_words": "went"}])
        self.assertEqual(result["words"], [])
        self.assertEqual(result["minimum_score"], 8)
