"""Family notes must survive switching from a WeChat worker to the speaker."""

import fcntl
import json
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Event
from unittest.mock import patch

from family_ov_fixture import FamilyOV
from home_agent.family_notes import FamilyNotes
from home_agent.home_mcp import HomeMcpService, handle_rpc_message
from home_agent.home_mcp_setup import MEMBER_RULE_MD, MIKE_RULE_MD
from home_agent.home_store import HouseholdStore


class FamilyNotesMcpTest(unittest.TestCase):
    def setUp(self):
        db = Path(self.enterContext(tempfile.TemporaryDirectory())) / "household.db"
        self.db = db
        self.ov = FamilyOV(self, db.parent)
        self.wx = HomeMcpService(HouseholdStore(db), actor="alice", source="weixin", family_notes=self.ov.notes)
        self.voice = HomeMcpService(HouseholdStore(db), actor="mike", source="voice", family_notes=FamilyNotes(db.parent))
        self.notes = [
            {"category": "dictation", "title": "语文错题本", "content": "听写湖泊，泊在这里读 pō。"},
            {"category": "study", "title": "数学错题本", "content": "1 分米等于 10 厘米。"},
            {"category": "general", "title": "家电维护", "content": "每月清洗空调滤网。"},
        ]

    def call(self, service, name, **args):
        reply = handle_rpc_message(service, {
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": name, "arguments": args},
        })["result"]
        self.assertFalse(reply.get("isError"), reply)
        return json.loads(reply["content"][0]["text"].split("\n", 1)[1])

    def test_wechat_to_voice_review_and_removal(self):
        saved = self.call(self.wx, "save_family_notes", notes=self.notes, shareable=True)
        self.assertEqual(len(saved["ids"]), 3)
        result = self.call(self.voice, "find_family_notes", category="dictation")["notes"]
        self.assertEqual([n["content"] for n in result], [self.notes[0]["content"]])
        self.assertEqual(result[0]["source"], "weixin")
        self.assertEqual(len(self.call(self.voice, "find_family_notes", category="study")["notes"]), 2)
        self.assertEqual(len(self.call(self.voice, "find_family_notes", query="滤网")["notes"]), 1)
        self.assertFalse(self.voice.store.get_lists(include_checked=True))
        self.assertFalse(self.voice.store.list_schedules())
        self.assertTrue(self.call(self.voice, "delete_family_note", note_id=result[0]["id"],
                                  revision=result[0]["revision"])["deleted"])
        self.assertFalse(self.call(self.wx, "find_family_notes", category="dictation")["notes"])

    def test_school_schedule_is_usable_offline_without_a_copy_of_the_notice(self):
        self.wx.store.upsert_member("child", "小雨", role="child")
        note = dict(category="general", title="春季家长信", content="通知原文仅用于后续复查")
        pickup = dict(kind="dismissal", title="提前放学", date="2027-01-06", time="15:10")
        args = dict(notes=[note], shareable=True, school_changes=[pickup])
        self.ov.drop = True
        with self.assertRaises(RuntimeError):
            self.wx.call_tool("save_family_notes", args)
        self.assertFalse(self.voice.store.list_schedules())
        self.assertFalse(self.voice.store.list_course_day_overrides())
        self.ov.drop = False
        self.call(self.wx, "save_family_notes", **args)
        self.call(self.wx, "save_family_notes", **args)
        self.ov.fail = "system/status"
        self.assertEqual(len(self.voice.store.list_schedules()), 1)
        self.assertIn("15:10", self.voice.call_tool("get_daily_courses", {"date": pickup["date"]}))
        with self.assertRaises(RuntimeError):
            self.voice.call_tool("find_family_notes", {"query": note["title"]})
        with closing(sqlite3.connect(self.db)) as db:
            dump = "\n".join(db.iterdump())
        for field in ("title", "content"):
            self.assertNotIn(note[field], dump)

    def test_fail_closed_for_private_or_unreviewed_input(self):
        for flags in ({}, {"shareable": False}, {"shareable": "false"}, {"shareable": 1},
                      {"shareable": True, "raw_chat": "私聊原文"}):
            with self.subTest(flags=flags), self.assertRaises(ValueError):
                self.wx.call_tool("save_family_notes", {"notes": self.notes, **flags})
        self.assertFalse(self.ov.requests)

    def test_guest_mode_blocks_room_access_and_changes(self):
        self.wx.store.set_guest_mode(True)
        saved = self.call(self.wx, "save_family_notes", notes=self.notes, shareable=True)
        for name, args in [
            ("find_family_notes", {}),
            ("save_family_notes", {"notes": self.notes, "shareable": True}),
            ("delete_family_note", {"note_id": saved["ids"][0]}),
        ]:
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "访客"):
                self.voice.call_tool(name, args)
        self.assertEqual(len(self.call(self.wx, "find_family_notes")["notes"]), 3)

    def test_guest_mode_blocks_queued_room_writes_after_lock_wait(self):
        self.call(self.wx, "save_family_notes", notes=self.notes[:1], shareable=True)
        original, = self.call(self.wx, "find_family_notes")["notes"]
        flock = fcntl.flock
        waiting = Event()

        def wait_for_lock(fd, operation):
            waiting.set()
            return flock(fd, operation)

        for tool, args in [
            ("save_family_notes", dict(shareable=True, notes=self.notes[1:])),
            ("delete_family_note", dict(note_id=original["id"], revision=original["revision"])),
        ]:
            with self.subTest(tool=tool), ThreadPoolExecutor(max_workers=1) as pool:
                self.wx.store.set_guest_mode(False)
                waiting.clear()
                with self.wx.family_notes.mutation(), patch("fcntl.flock", wait_for_lock):
                    pending = pool.submit(self.voice.call_tool, tool, args)
                    self.assertTrue(waiting.wait(timeout=5))
                    self.wx.store.set_guest_mode(True)
                with self.assertRaisesRegex(ValueError, "访客"):
                    pending.result(timeout=5)
                self.assertEqual(self.call(self.wx, "find_family_notes")["notes"], [original])

    def test_guest_mode_hides_room_query_results_that_are_in_flight(self):
        self.call(self.wx, "save_family_notes", notes=self.notes[:1], shareable=True)
        request = self.ov.http.return_value.request
        respond = request.side_effect

        def guest_arrives(method, path, **kwargs):
            respond(method, path, **kwargs)
            if "/content/read?" in path:
                self.wx.store.set_guest_mode(True)

        request.side_effect = guest_arrives
        with self.assertRaisesRegex(ValueError, "访客"):
            self.voice.call_tool("find_family_notes", {})
        self.assertEqual(len(self.call(self.wx, "find_family_notes")["notes"]), 1)

    def test_agents_are_told_to_save_summaries_and_query_actual_words(self):
        listed = handle_rpc_message(self.wx, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        tools = {t["name"]: t for t in listed["result"]["tools"]}
        self.assertIn("shareable", tools["save_family_notes"]["inputSchema"]["required"])
        self.assertIn("易错字", tools["find_family_notes"]["description"])
        voice_prompt = (Path(__file__).resolve().parents[1] / "docs/home-voice-prompt.md").read_text()
        for rules in (MEMBER_RULE_MD, MIKE_RULE_MD, voice_prompt):
            self.assertIn("save_family_notes", rules)
            self.assertIn("find_family_notes", rules)
            self.assertIn("dictation", rules)
            self.assertIn("敏感", rules)
        self.assertIn("PDF", MEMBER_RULE_MD)
        self.assertIn("只给我记", MEMBER_RULE_MD)

    def test_shared_space_is_authoritative_even_for_stale_or_foreign_hits(self):
        args = dict(notes=self.notes, shareable=True)
        ids = self.call(self.wx, "save_family_notes", **args)["ids"]
        self.assertEqual(self.call(self.voice, "save_family_notes", **args)["ids"], ids)
        self.assertEqual(len(self.ov.files), 3)
        self.assertEqual(len(self.ov.notes.find(limit=2, offset=1)), 2)
        self.assertEqual(len(self.ov.notes.find(category="dictation", limit=1)), 1)
        self.assertEqual(self.ov.notes.get(ids[0])["added_by"], "alice")
        self.assertFalse(self.ov.notes.find(note_date="2020-01-01"))
        first = next(iter(self.ov.files))
        self.ov.semantic = [first, first.replace("family.test", "alice"), first.replace(".md", "/other.md")]
        direct, = self.call(self.voice, "find_family_notes", query="空调滤网")["notes"]
        self.assertEqual(direct["id"], ids[2])
        self.assertFalse(self.ov.notes.find(query="空调滤网", offset=1))
        hit, = self.call(self.voice, "find_family_notes", query="水域")["notes"]
        self.assertEqual(hit["content"], self.notes[0]["content"])
        correction = dict(self.notes[0], id=ids[0], revision=hit["revision"], content="听写湖泊，注意声调。")
        self.assertEqual(self.call(self.voice, "save_family_notes", notes=[correction], shareable=True)["ids"], ids[:1])
        self.assertEqual(self.ov.notes.find(query="水域")[0]["content"], correction["content"])
        self.assertEqual(len(self.ov.files), 3)
        with self.assertRaisesRegex(ValueError, "更正"):
            self.wx.call_tool("save_family_notes", args)
        revision = self.ov.notes.get(ids[0])["revision"]
        self.assertTrue(self.ov.notes.delete(ids[0], revision=revision))
        self.assertFalse(self.ov.notes.delete(ids[0], revision=revision))
        self.assertFalse(self.ov.notes.find(query="水域"))
        with self.assertRaisesRegex(ValueError, "不存在"):
            self.ov.notes.save([correction], added_by="alice", source="weixin")
        with sqlite3.connect(self.db) as conn:
            self.assertIsNone(conn.execute("SELECT name FROM sqlite_master WHERE name='family_notes'").fetchone())
            self.assertNotIn("听写湖泊", "".join(conn.iterdump()))

    def test_legacy_sqlite_notes_are_never_consulted_or_updated_even_when_ov_fails(self):
        db = self.enterContext(closing(sqlite3.connect(self.db)))
        db.executescript("""
            CREATE TABLE family_notes (
                id INTEGER PRIMARY KEY, category TEXT, title TEXT, content TEXT,
                note_date TEXT, added_by TEXT, source TEXT, created_at TEXT
            );
            INSERT INTO family_notes VALUES
                (1, 'general', '家电维护', '每年清洗空调滤网。', '2026-12-29', 'alice', 'weixin', '2026-12-29');
        """)
        before = list(db.iterdump())
        legacy_access = []
        connect = sqlite3.connect

        # A dump alone cannot detect a discarded read or a rolled-back write.
        def monitor(action, table, column, *unused):
            if table == "family_notes":
                legacy_access.append((action, column))
            return sqlite3.SQLITE_OK

        def monitored_connect(*args, **kwargs):
            conn = connect(*args, **kwargs)
            conn.set_authorizer(monitor)
            return conn

        self.enterContext(patch("sqlite3.connect", monitored_connect))

        def check_sqlite():
            self.assertEqual(legacy_access, [])
            self.assertEqual(list(db.iterdump()), before)

        def call(service, name, **args):
            result = self.call(service, name, **args)
            check_sqlite()
            return result

        query = {"query": "空调滤网"}
        self.assertFalse(call(self.voice, "find_family_notes", **query)["notes"])
        note = dict(self.notes[2], note_date="2026-12-29")
        call(self.wx, "save_family_notes", shareable=True, notes=[note])
        original, = call(self.voice, "find_family_notes", **query)["notes"]
        self.assertEqual(original["content"], note["content"])
        edit = dict(note, id=original["id"], revision=original["revision"], content="每两周清洗空调滤网。")
        call(self.voice, "save_family_notes", shareable=True, notes=[edit])
        current, = call(self.wx, "find_family_notes", **query)["notes"]
        self.assertEqual(current["content"], edit["content"])
        deletion = dict(note_id=current["id"], revision=current["revision"])
        for route, service, tool, args in (
            ("search/grep", self.voice, "find_family_notes", query),
            ("system/status", self.wx, "save_family_notes", dict(shareable=True, notes=self.notes[:1])),
            ("content/batch-write", self.wx, "save_family_notes",
             dict(shareable=True, notes=[dict(note, id=current["id"], revision=current["revision"])])),
            ("fs", self.voice, "delete_family_note", deletion),
        ):
            with self.subTest(route=route):
                self.ov.fail = route
                with self.assertRaisesRegex(RuntimeError, "OpenViking"):
                    service.call_tool(tool, args)
                check_sqlite()
        self.ov.fail = None
        self.assertEqual(call(self.voice, "find_family_notes")["notes"], [current])
        self.assertTrue(call(self.wx, "delete_family_note", **deletion)["deleted"])
        self.assertFalse(call(self.voice, "find_family_notes", **query)["notes"])

    def test_failures_are_not_empty_results_or_sqlite_fallback(self):
        self.ov.fail = "system/status"
        for name, args in [("find_family_notes", {}), ("save_family_notes", dict(shareable=True, notes=self.notes))]:
            with self.assertRaisesRegex(RuntimeError, "OpenViking") as err:
                self.wx.call_tool(name, args)
            self.assertNotIn("private server details", str(err.exception))
        self.assertFalse(self.ov.files)
        self.assertFalse(self.wx.store.list_schedules())
        self.assertIn("items", self.wx.call_tool("find_item_location", {}))
        with self.assertRaisesRegex(RuntimeError, "OpenViking"):
            FamilyNotes(self.db.parent / "missing").find()

    def test_no_access_if_mikes_connection_is_personal_or_server_changes_identity(self):
        personal = self.db.parent / "private.json"
        config = json.loads((self.db.parent / "mike.json").read_text())
        personal.write_text(json.dumps(dict(config, api_key="other", url="http://localhost:10001/")))
        with self.assertRaisesRegex(RuntimeError, "家庭"):
            self.ov.notes.save(self.notes, added_by="alice", source="weixin")
        self.assertFalse(self.ov.requests)
        personal.write_text(json.dumps(dict(config, user="alice")))
        self.ov.user = "alice"
        with self.assertRaisesRegex(RuntimeError, "身份"):
            self.ov.notes.find()
        self.assertEqual([route for _, route, _ in self.ov.requests], ["system/status"])

    def test_a_wechat_instance_named_homeagent_cannot_supply_the_family_space(self):
        path = self.db.parent / "config.json"
        config = json.loads(path.read_text())
        config["agents"][0]["channel"] = "weixin"
        path.write_text(json.dumps(config))
        with self.assertRaisesRegex(RuntimeError, "家庭"):
            self.ov.notes.save(self.notes, added_by="alice", source="weixin")
        self.assertFalse(self.ov.requests)

    def test_bad_batch_or_path_rejected_before_contacting_ov(self):
        for bad in [dict(raw_chat="private"), dict(title=""), dict(content="a" * 1201), dict(category="private"),
                    dict(id="../../private"), dict(note_date="2025-02-29"), dict(note_date="20260912")]:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.ov.notes.save([self.notes[0], dict(self.notes[1], **bad)], added_by="a", source="weixin")
        for invalid in (1, True, "1", "viking://user/alice", "a" * 32 + "/.."):
            with self.assertRaises(ValueError):
                self.ov.notes.delete(invalid, revision="0" * 64)
        for kwargs in ({"category": "unknown"}, {"offset": -1}, {"limit": False}, {"query": []}):
            with self.assertRaises(ValueError):
                self.ov.notes.find(**kwargs)
        self.assertFalse(self.ov.requests)

    def test_stale_and_missing_revisions_cannot_overwrite_or_withdraw_a_newer_note(self):
        self.call(self.wx, "save_family_notes", notes=self.notes[:1], shareable=True)
        original, = self.call(self.voice, "find_family_notes")["notes"]
        edit = dict(self.notes[0], id=original["id"], content="听写湖泊和河流")
        revision = original["revision"]
        self.call(self.wx, "save_family_notes", notes=[dict(edit, revision=revision)], shareable=True)
        for version, error in (({}, ValueError), ({"revision": revision}, RuntimeError)):
            with self.assertRaises(error):
                self.voice.call_tool("save_family_notes", dict(shareable=True, notes=[dict(edit, **version, content="旧版更正")]))
            with self.assertRaises(error):
                self.voice.call_tool("delete_family_note", dict(note_id=original["id"], **version))
        current, = self.call(self.voice, "find_family_notes")["notes"]
        self.assertNotEqual(current["revision"], revision)
        self.assertEqual(current["content"], edit["content"])

    def test_reposting_corrected_content_reuses_original_id_and_one_withdrawal_is_enough(self):
        saved = self.call(self.wx, "save_family_notes", notes=self.notes, shareable=True)
        original = self.ov.notes.get(saved["ids"][0])
        updated = dict(self.notes[0], note_date="2026-11-01", title='听写 (A) "第一课"', content="湖泊")
        edit = dict(updated, id=original["id"], revision=original["revision"])
        self.call(self.voice, "save_family_notes", notes=[edit], shareable=True)
        retried = self.call(self.wx, "save_family_notes", notes=[updated], shareable=True)
        self.assertEqual(retried["ids"], [original["id"]])
        current, = self.call(self.voice, "find_family_notes", category="dictation")["notes"]
        self.call(self.voice, "delete_family_note", note_id=current["id"], revision=current["revision"])
        self.assertFalse(self.call(self.wx, "find_family_notes", category="dictation")["notes"])

    def test_unconfirmed_withdrawal_is_not_reported_as_an_absent_note(self):
        self.call(self.wx, "save_family_notes", notes=self.notes[:1], shareable=True)
        current, = self.call(self.voice, "find_family_notes")["notes"]
        self.ov.drop = True
        with self.assertRaisesRegex(RuntimeError, "撤回"):
            self.voice.call_tool("delete_family_note", dict(note_id=current["id"], revision=current["revision"]))
        self.assertEqual(self.call(self.wx, "find_family_notes")["notes"], [current])
