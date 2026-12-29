import io
import sqlite3
import tempfile
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from family_ov_fixture import FamilyOV
from home_agent.family_notes import FamilyNotes
from home_agent.migrate_family_notes import main


class MigrateFamilyNotesTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / "家庭 #1.db"
        self.db = self.enterContext(closing(sqlite3.connect(self.path)))
        self.db.executescript("""
            CREATE TABLE family_notes (
                id INTEGER PRIMARY KEY, category TEXT, title TEXT, content TEXT,
                note_date TEXT, added_by TEXT, source TEXT, created_at TEXT
            );
            INSERT INTO family_notes VALUES
                (1,'study','数学','原题内容','2026-12-01','小明','weixin','2026-12-02');
            CREATE TABLE schedules (id INTEGER PRIMARY KEY);
            INSERT INTO schedules VALUES (42);
        """)
        self.note = dict(category="study", title="数学", content="原题内容", note_date="2026-12-01")
        self.family = self.enterContext(patch("home_agent.migrate_family_notes.FamilyNotes"))
        self.ov = self.family.return_value
        self.ov.save.return_value = ["a" * 32]
        self.ov.get.return_value = {**self.note, "id": "a" * 32}

    def command(self, *flags, status=0):
        output = io.StringIO()
        with redirect_stdout(output), redirect_stderr(output):
            result = main(["--db", str(self.path), "--ovsa-dir", str(self.root), *flags])
        self.assertEqual(result, status)
        for private in ("数学", "原题内容", "小明"):
            self.assertNotIn(private, output.getvalue())
        return output.getvalue()

    def test_preview_only_counts_existing_records(self):
        before = self.path.read_bytes()
        self.assertIn("1 条", self.command())
        self.assertEqual(self.path.read_bytes(), before)
        self.db.execute("DROP TABLE family_notes")
        self.assertIn("0 条", self.command("--apply"))
        self.family.assert_not_called()
        self.assertEqual(self.db.execute("SELECT name FROM sqlite_master").fetchall(), [("schedules",)])

    def test_apply_verifies_before_removing_and_rerun_is_empty(self):
        self.assertIn("1 条", self.command("--apply"))
        self.assertIn("0 条", self.command("--apply"))
        self.family.assert_called_once_with(ovsa_dir=self.root)
        self.ov.save.assert_called_once_with([self.note], added_by="小明", source="weixin")
        self.ov.get.assert_called_once_with("a" * 32)
        self.assertEqual(self.db.execute("SELECT * FROM schedules").fetchall(), [(42,)])

    def test_unverified_record_is_retained_for_retry(self):
        self.ov.get.side_effect = [RuntimeError("原题内容"), None, {**self.note, "note_date": "2026-12-02"},
                                   self.note]
        for _ in range(3):
            self.command("--apply", status=1)
            self.assertIn("1 条", self.command())
        self.assertIn("1 条", self.command("--apply"))

    def test_concurrent_change_prevents_deletion(self):
        def changed(note_id):
            with self.db:
                self.db.execute("UPDATE family_notes SET content='更正' WHERE id=1")
            return self.note

        self.ov.get.side_effect = changed
        self.command("--apply", status=1)
        self.assertEqual(self.db.execute("SELECT content FROM family_notes").fetchone(), ("更正",))

    def test_one_failed_readback_keeps_entire_original_batch(self):
        with self.db:
            self.db.execute("INSERT INTO family_notes SELECT 2,category,title,'另一道题',note_date,added_by,"
                            "source,created_at FROM family_notes")
        self.ov.save.return_value = ["a" * 32, "b" * 32]
        self.ov.get.side_effect = [self.note, None]
        self.command("--apply", status=1)
        self.assertIn("2 条", self.command())
        self.ov.save.assert_called_once()

    def test_retry_after_an_interruption_never_republishes_a_withdrawn_record(self):
        with self.db:
            self.db.execute("INSERT INTO family_notes SELECT 2,category,title,'另一道题',note_date,added_by,"
                            "'zzz',created_at FROM family_notes")
        ov = FamilyOV(self, self.root)
        self.family.side_effect = lambda **kw: FamilyNotes(**kw)
        # Stop after the second batch reaches OV, but before its readback.
        def interrupt(method, path, **kwargs):
            if len(ov.files) == 2:
                ov.fail = "content/read"
            ov._request(method, path, **kwargs)

        ov.http.return_value.request.side_effect = interrupt
        self.command("--apply", status=1)
        ov.http.return_value.request.side_effect = ov._request
        ov.fail = None
        first, = ov.notes.find(query="原题内容")
        self.assertTrue(ov.notes.delete(first["id"], revision=first["revision"]))
        pending, = ov.notes.find(query="另一道题")
        with self.assertRaisesRegex(RuntimeError, "迁移"):
            ov.notes.delete(pending["id"], revision=pending["revision"])
        self.command("--apply")
        self.assertEqual([n["content"] for n in ov.notes.find()], ["另一道题"])
        self.assertIn("0 条", self.command())
        self.assertTrue(ov.notes.delete(pending["id"], revision=pending["revision"]))

    def test_retry_after_last_legacy_commit_releases_interrupted_batch(self):
        ov = FamilyOV(self, self.root)
        self.family.side_effect = lambda **kw: FamilyNotes(**kw)
        with patch.object(Path, "unlink", side_effect=OSError("interrupted cleanup")):
            self.command("--apply", status=1)
        self.assertIn("0 条", self.command())
        self.command("--apply")
        note, = ov.notes.find()
        self.assertTrue(ov.notes.delete(note["id"], revision=note["revision"]))
