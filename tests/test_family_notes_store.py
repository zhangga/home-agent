"""Shared family material stays separate from shopping lists and reminders."""

import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from home_agent.home_store import HouseholdStore


class FamilyNotesStoreTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = HouseholdStore(root / "household.db")
        self.word = {
            "category": "dictation", "title": "语文听写", "content": "蝴蝶的蝶是虫字旁",
            "note_date": "2026-04-06",
        }

    def save(self, *notes):
        return self.store.save_family_notes(list(notes), added_by="家长", source="weixin")

    def test_retry_preserves_origin_and_distinct_material(self):
        first, second = self.save(self.word, self.word, {**self.word, "content": "晴天的晴是日字旁"})
        mike = HouseholdStore(self.store.db_path)
        retried = mike.save_family_notes([self.word], added_by="家人", source="voice")
        self.assertEqual(retried, [first])
        self.assertEqual((first["added_by"], first["source"]), ("家长", "weixin"))
        self.assertEqual(mike.find_family_notes(), [second, first])
        self.assertEqual(mike.get_lists(include_checked=True), {})
        self.assertEqual(mike.list_schedules(), [])
        self.assertTrue(mike.delete_family_note(first["id"]))
        self.assertFalse(mike.delete_family_note(first["id"]))
        self.assertEqual(self.store.find_family_notes(), [second])

    def test_date_order_pagination_and_categories(self):
        now = datetime(2026, 4, 7, 17, 18, tzinfo=timezone.utc)
        with patch("home_agent.home_store.local_now", return_value=now):
            latest, word, exercise, other = self.save(
                {"title": "周末约定", "content": "饭后散步", "category": "general"},
                self.word, {**self.word, "category": "study"},
                {**self.word, "note_date": "2026-04-05"},
            )
        self.assertEqual(latest["note_date"], "2026-04-07")
        self.assertEqual(word["created_at"], now.isoformat())
        self.assertEqual(self.store.find_family_notes(), [latest, exercise, word, other])
        self.assertEqual(self.store.find_family_notes(limit=2, offset=1), [exercise, word])
        self.assertEqual(self.store.find_family_notes(category="study"), [exercise, word, other])
        self.assertEqual(self.store.find_family_notes(category="dictation"), [word, other])
        self.assertEqual(self.store.find_family_notes(category="general"), [latest])
        self.assertEqual(self.store.find_family_notes(note_date="2026-04-06"), [exercise, word])

    def test_literal_keywords_rank_distinct_hits_before_recency(self):
        both, partial, special = self.save(
            self.word, {**self.word, "content": "七色彩虹"},
            {**self.word, "title": "百分数", "content": "50% = 1/2"},
        )
        find = self.store.find_family_notes
        self.assertEqual(find(query=" 语文\t蝴蝶 语文 未知词 "), [both, partial])
        self.assertEqual(find(query="听写 虫", category="study", limit=1), [both])
        self.assertEqual(find(query="%", note_date="2026-04-06"), [special])
        self.assertEqual(find(query="_"), [])
        self.assertEqual(find(query=" \n"), find())
        self.assertEqual(find(query="七色", category="general"), [])

    def test_bad_batch_does_not_write_any_notes(self):
        for bad in (
            {}, "text", {"category": "general", "title": "只有标题"},
            {**self.word, "image": "original.jpg"}, {**self.word, "category": "unknown"},
            {**self.word, "content": None}, {**self.word, "title": "  "},
            {**self.word, "title": "题" * 121}, {**self.word, "content": "字" * 1201},
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.save(self.word, bad)
        for size in (0, 51):
            with self.assertRaises(ValueError):
                self.save(*([self.word] * size))
        self.assertEqual(self.store.find_family_notes(), [])

    def test_date_and_control_arguments_are_strict(self):
        for bad in ("", "2026-02-29", "20260406", "2026-W15-1", "2026-04-06 ", 123):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.save({**self.word, "note_date": bad})
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.store.find_family_notes(note_date=bad)
        for kwargs in (
            {"category": "unknown"}, {"limit": 0}, {"limit": 51}, {"limit": True},
            {"offset": -1}, {"offset": 1.5}, {"query": []},
        ):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                self.store.find_family_notes(**kwargs)
        self.save(self.word)
        for invalid in (True, -1, "1", 0):
            with self.assertRaises(ValueError):
                self.store.delete_family_note(invalid)
        self.assertEqual(len(self.store.find_family_notes()), 1)
