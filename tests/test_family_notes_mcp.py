"""Family notes must survive switching from a WeChat worker to the speaker."""

import json
import tempfile
import unittest
from pathlib import Path

from home_agent.home_mcp import HomeMcpService, handle_rpc_message
from home_agent.home_mcp_setup import MEMBER_RULE_MD, MIKE_RULE_MD
from home_agent.home_store import HouseholdStore


class FamilyNotesMcpTest(unittest.TestCase):
    def setUp(self):
        db = Path(self.enterContext(tempfile.TemporaryDirectory())) / "household.db"
        self.wx = HomeMcpService(HouseholdStore(db), actor="alice", source="weixin")
        self.voice = HomeMcpService(HouseholdStore(db), actor="mike", source="voice")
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
        self.assertEqual(self.wx.store.find_family_notes(), [])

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
