"""Family notes must survive switching from a WeChat worker to the speaker."""

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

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
        self.assertTrue(self.call(self.voice, "delete_family_note", note_id=result[0]["id"])["deleted"])
        self.assertFalse(self.call(self.wx, "find_family_notes", category="dictation")["notes"])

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
        correction = dict(self.notes[0], id=ids[0], content="听写湖泊，注意声调。")
        self.assertEqual(self.call(self.voice, "save_family_notes", notes=[correction], shareable=True)["ids"], ids[:1])
        self.assertEqual(self.ov.notes.find(query="水域")[0]["content"], correction["content"])
        self.assertEqual(len(self.ov.files), 3)
        with self.assertRaisesRegex(ValueError, "更正"):
            self.wx.call_tool("save_family_notes", args)
        self.assertTrue(self.ov.notes.delete(ids[0]))
        self.assertFalse(self.ov.notes.delete(ids[0]))
        self.assertFalse(self.ov.notes.find(query="水域"))
        with self.assertRaisesRegex(ValueError, "不存在"):
            self.ov.notes.save([correction], added_by="alice", source="weixin")
        with sqlite3.connect(self.db) as conn:
            self.assertIsNone(conn.execute("SELECT name FROM sqlite_master WHERE name='family_notes'").fetchone())
            self.assertNotIn("听写湖泊", "".join(conn.iterdump()))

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

    def test_bad_batch_or_path_rejected_before_contacting_ov(self):
        for bad in [dict(raw_chat="private"), dict(title=""), dict(content="a" * 1201), dict(category="private"),
                    dict(id="../../private"), dict(note_date="2025-02-29"), dict(note_date="20260912")]:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.ov.notes.save([self.notes[0], dict(self.notes[1], **bad)], added_by="a", source="weixin")
        for invalid in (1, True, "1", "viking://user/alice", "a" * 32 + "/.."):
            with self.assertRaises(ValueError):
                self.ov.notes.delete(invalid)
        for kwargs in ({"category": "unknown"}, {"offset": -1}, {"limit": False}, {"query": []}):
            with self.assertRaises(ValueError):
                self.ov.notes.find(**kwargs)
        self.assertFalse(self.ov.requests)
