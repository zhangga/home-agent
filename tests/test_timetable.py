"""Automated tests for China holiday calendar, school/extracurricular timetable,
morning living-room broadcast scheduling, home-mcp tools, and admin HTTP API.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock

from fastapi.testclient import TestClient

from home_agent.admin_web import create_app
from home_agent.cn_calendar import classify_cn_day, parse_date_input, parse_weekday
from home_agent.home_delivery import HouseholdDispatcher
from home_agent.home_mcp import HomeMcpService, handle_rpc_message
from home_agent.home_store import HouseholdStore

TZ_CN = timezone(timedelta(hours=8))


class TimetableFeatureTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.store = HouseholdStore(self.root / "household.db")
        self.store.upsert_member("dad", "小舟", role="parent", aliases=["爸爸"], instance_id="alice", voice_id="A")
        self.store.upsert_member("kid", "小米", role="child", aliases=["宝宝"], voice_id="B")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_cn_calendar_holidays_adjusted_workdays_and_parsers(self) -> None:
        # 2026 statutory holidays & adjusted workdays (国办发明电〔2025〕7号)
        self.assertEqual(classify_cn_day("2026-01-01").kind, "statutory_holiday")
        self.assertEqual(classify_cn_day("2026-01-04").kind, "adjusted_workday")
        self.assertTrue(classify_cn_day("2026-01-04").is_school_day)
        self.assertEqual(classify_cn_day("2026-02-14").kind, "adjusted_workday")
        self.assertEqual(classify_cn_day("2026-02-15").holiday_name, "春节")
        self.assertEqual(classify_cn_day("2026-05-09").kind, "adjusted_workday")
        self.assertEqual(classify_cn_day("2026-10-10").kind, "adjusted_workday")

        # 2027 statutory holidays & adjusted workdays
        self.assertEqual(classify_cn_day("2027-01-01").kind, "statutory_holiday")
        self.assertEqual(classify_cn_day("2027-01-31").kind, "adjusted_workday")
        self.assertEqual(classify_cn_day("2027-02-05").holiday_name, "春节")
        self.assertEqual(classify_cn_day("2027-05-08").kind, "adjusted_workday")
        self.assertEqual(classify_cn_day("2027-09-26").kind, "adjusted_workday")
        self.assertEqual(classify_cn_day("2027-10-09").kind, "adjusted_workday")

        # Normal workday & weekend
        self.assertEqual(classify_cn_day("2026-12-30").kind, "workday")
        self.assertEqual(classify_cn_day("2026-12-26").kind, "weekend")

        # Weekday & relative date helpers
        self.assertEqual(parse_weekday("周三"), 3)
        self.assertEqual(parse_weekday("星期天"), 7)
        self.assertEqual(parse_weekday("FRI"), 5)
        today = datetime(2026, 12, 27, 9, 0, tzinfo=TZ_CN).date()
        self.assertEqual(parse_date_input("明天", today=today).isoformat(), "2026-12-28")
        self.assertEqual(parse_date_input("后天", today=today).isoformat(), "2026-12-29")

    def test_course_batch_import_voice_update_and_daily_rules(self) -> None:
        # 1) Add extracurricular classes first
        self.store.save_courses(
            [
                {
                    "weekday": "周三",
                    "category": "extracurricular",
                    "name": "钢琴课",
                    "time_slot": "16:30-17:30",
                    "reminder_note": "带琴谱",
                },
                {
                    "weekday": "周六",
                    "category": "extracurricular",
                    "name": "围棋",
                    "time_slot": "09:30-11:00",
                    "location": "少年宫",
                    "reminder_note": "带练习册",
                },
            ]
        )
        # 2) Photo-to-timetable batch import with replace_scope='school' preserves extracurricular!
        self.store.save_courses(
            [
                {"weekday": 1, "category": "school", "name": "语文", "time_slot": "上午第1节"},
                {"weekday": 1, "category": "school", "name": "数学", "time_slot": "上午第2节"},
                {"weekday": 1, "category": "school", "name": "数学", "time_slot": "上午第4节"},
                {"weekday": 3, "category": "school", "name": "语文", "sort_order": 1},
                {"weekday": 3, "category": "school", "name": "体育", "sort_order": 2},
                {"weekday": 3, "category": "school", "name": "美术", "sort_order": 3, "reminder_note": "带画具"},
                {"weekday": 5, "category": "school", "name": "英语", "sort_order": 1},
            ],
            replace_scope="school",
        )
        # Extracurricular survived replace_scope='school'
        self.assertEqual(len(self.store.list_courses(category="extracurricular")), 2)
        # Two distinct Monday Math slots preserved
        mon_math = [c for c in self.store.list_courses(weekday=1) if c["name"] == "数学"]
        self.assertEqual(len(mon_math), 2)

        # 3) Incremental voice edit updates existing Wednesday PE reminder in place (no duplicate!)
        self.store.save_courses(
            [{"weekday": "周三", "category": "school", "name": "体育", "reminder_note": "穿运动鞋带跳绳"}],
            replace_scope="none",
        )
        wed_pe = [c for c in self.store.list_courses(weekday=3) if c["name"] == "体育"]
        self.assertEqual(len(wed_pe), 1)
        self.assertEqual(wed_pe[0]["reminder_note"], "穿运动鞋带跳绳")

        # 4) Normal Wednesday (2026-12-30) -> 07:40, school + after-school + reminders
        plan_wed = self.store.resolve_daily_courses("2026-12-30")
        self.assertTrue(plan_wed["should_announce"])
        self.assertEqual(plan_wed["broadcast_time"], "07:40")
        self.assertIn("语文、体育、美术", plan_wed["announcement_text"])
        self.assertIn("钢琴课（16:30-17:30）", plan_wed["announcement_text"])
        self.assertIn("体育：穿运动鞋带跳绳", plan_wed["announcement_text"])
        self.assertIn("美术：带画具", plan_wed["announcement_text"])
        self.assertIn("钢琴课：带琴谱", plan_wed["announcement_text"])

        # 5) Saturday with extracurricular (2026-12-26) -> 08:30 (user choice A1!)
        plan_sat = self.store.resolve_daily_courses("2026-12-26")
        self.assertTrue(plan_sat["should_announce"])
        self.assertEqual(plan_sat["broadcast_time"], "08:30")
        self.assertIn("围棋（09:30-11:00，少年宫）", plan_sat["announcement_text"])
        self.assertNotIn("校内课", plan_sat["announcement_text"])

        # 6) Sunday with no extracurricular (2026-12-27) -> silent
        plan_sun = self.store.resolve_daily_courses("2026-12-27")
        self.assertFalse(plan_sun["should_announce"])
        self.assertEqual(plan_sun["announcement_text"], "")

        # 7) Statutory holiday Friday (2027-01-01 元旦) -> school off, no Fri extra -> silent
        plan_nyd = self.store.resolve_daily_courses("2027-01-01")
        self.assertFalse(plan_nyd["should_announce"])
        self.assertIn("元旦", plan_nyd["blocked_reason"])

        # Statutory holiday Saturday (2027-01-02 元旦假期) -> Saturday extracurricular STILL runs at 08:30 (user choice A2!)
        plan_nyd_sat = self.store.resolve_daily_courses("2027-01-02")
        self.assertTrue(plan_nyd_sat["should_announce"])
        self.assertEqual(plan_nyd_sat["broadcast_time"], "08:30")
        self.assertIn("围棋", plan_nyd_sat["announcement_text"])

        # 8) Winter break: default pauses school ONLY, keeps extracurricular at 08:30
        brk = self.store.add_course_break("2027寒假", "2027-01-18", "2027-02-21")
        plan_break_wed = self.store.resolve_daily_courses("2027-01-20")  # Wed in winter break
        self.assertTrue(plan_break_wed["should_announce"])
        self.assertEqual(plan_break_wed["broadcast_time"], "08:30")
        self.assertNotIn("校内课", plan_break_wed["announcement_text"])
        self.assertIn("钢琴课", plan_break_wed["announcement_text"])

        # Winter break with pause_extracurricular=True pauses BOTH
        self.store.delete_course_break(brk["id"])
        self.store.add_course_break("春节全停", "2027-01-18", "2027-02-21", pause_school=True, pause_extracurricular=True)
        plan_break_all_off = self.store.resolve_daily_courses("2027-01-20")
        self.assertFalse(plan_break_all_off["should_announce"])

        # 9) Adjusted workday (2027-05-08 Saturday 劳动节调休):
        #    a) Unmapped -> 07:40, explicitly announces adjusted workday + Sat extracurricular
        plan_adj = self.store.resolve_daily_courses("2027-05-08")
        self.assertTrue(plan_adj["should_announce"])
        self.assertEqual(plan_adj["broadcast_time"], "07:40")
        self.assertIn("法定调休上课日", plan_adj["announcement_text"])
        self.assertIn("围棋", plan_adj["announcement_text"])

        #    b) With single-day override mapping to Wednesday + note -> 07:40 with Wed school courses + note
        ov = self.store.upsert_course_day_override("2027-05-08", kind="use_weekday", use_weekday="周三", extra_note="今天穿校服")
        plan_adj_mapped = self.store.resolve_daily_courses("2027-05-08")
        self.assertIn("按周三课表", plan_adj_mapped["announcement_text"])
        self.assertIn("语文、体育、美术", plan_adj_mapped["announcement_text"])
        self.assertIn("今天穿校服", plan_adj_mapped["announcement_text"])
        self.store.delete_course_day_override(ov["id"])

        # 10) Single-day skip_all silences everything
        self.store.upsert_course_day_override("2026-12-30", kind="skip_all")
        self.assertFalse(self.store.resolve_daily_courses("2026-12-30")["should_announce"])

    def test_dispatcher_broadcast_window_dedupe_guest_mode_and_owner_guard(self) -> None:
        self.store.save_courses([
            {"weekday": "周三", "category": "school", "name": "体育", "reminder_note": "带跳绳"},
            {"weekday": "周六", "category": "extracurricular", "name": "围棋", "time_slot": "09:30-11:00"},
        ])
        spoken: list[str] = []
        ovsa_dir = self.root / "ovsa"
        ovsa_dir.mkdir()

        # Dispatcher WITHOUT speaker callback (like home-mcp) must NEVER steal the morning claim!
        mcp_dispatcher = HouseholdDispatcher(self.store, ovsa_dir=ovsa_dir, on_room_announce=None)
        room_dispatcher = HouseholdDispatcher(self.store, ovsa_dir=ovsa_dir, on_room_announce=spoken.append)

        # 1) Before 07:40 -> does not fire
        c0 = room_dispatcher.tick(datetime(2026, 12, 30, 7, 39, 0, tzinfo=TZ_CN))
        self.assertEqual(c0["timetable_announced"], 0)
        self.assertEqual(spoken, [])

        # 2) In guest mode at 07:40 -> skipped cleanly
        self.store.set_guest_mode(True)
        c_guest = room_dispatcher.tick(datetime(2026, 12, 30, 7, 40, 5, tzinfo=TZ_CN))
        self.assertEqual(c_guest["timetable_announced"], 0)
        self.store.set_guest_mode(False)

        # 3) MCP dispatcher ticking at 07:40 does NOT steal the claim
        c_mcp = mcp_dispatcher.tick(datetime(2026, 12, 30, 7, 40, 10, tzinfo=TZ_CN))
        self.assertEqual(c_mcp["timetable_announced"], 0)

        # 4) Living-room dispatcher at 07:41 fires ONCE and deduplicates subsequent ticks
        c_room = room_dispatcher.tick(datetime(2026, 12, 30, 7, 41, 0, tzinfo=TZ_CN))
        self.assertEqual(c_room["timetable_announced"], 1)
        self.assertEqual(len(spoken), 1)
        self.assertIn("体育", spoken[0])
        self.assertIn("带跳绳", spoken[0])

        c_dup = room_dispatcher.tick(datetime(2026, 12, 30, 7, 42, 0, tzinfo=TZ_CN))
        self.assertEqual(c_dup["timetable_announced"], 0)
        self.assertEqual(len(spoken), 1)

        # 5) Saturday extracurricular does NOT fire at 07:40, fires at 08:30, and skips if past 15m window (14:00)
        self.assertEqual(room_dispatcher.tick(datetime(2026, 12, 26, 7, 40, 0, tzinfo=TZ_CN))["timetable_announced"], 0)
        self.assertEqual(room_dispatcher.tick(datetime(2026, 12, 26, 14, 0, 0, tzinfo=TZ_CN))["timetable_announced"], 0)
        c_sat = room_dispatcher.tick(datetime(2026, 12, 26, 8, 30, 5, tzinfo=TZ_CN))
        self.assertEqual(c_sat["timetable_announced"], 1)
        self.assertIn("围棋", spoken[-1])

    def test_home_mcp_timetable_tools_and_admin_http_api(self) -> None:
        svc = HomeMcpService(self.store, actor="dad", source="weixin")
        tools_res = handle_rpc_message(svc, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        tool_names = {t["name"] for t in tools_res["result"]["tools"]}
        for expected in (
            "get_daily_courses",
            "list_timetable",
            "save_courses",
            "delete_course",
            "manage_course_breaks",
            "manage_course_day_override",
        ):
            self.assertIn(expected, tool_names)

        # Save via MCP (stringified JSON arguments like Antigravity sometimes sends)
        res_save = handle_rpc_message(svc, {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "save_courses",
                "arguments": json.dumps({
                    "replace_scope": "school",
                    "entries": [
                        {"weekday": "周一", "category": "school", "name": "体育", "reminder_note": "穿运动鞋"},
                    ],
                }, ensure_ascii=False),
            },
        })
        self.assertFalse(res_save["result"].get("isError", False))

        # Add single-day override & query daily courses via MCP
        out_ov = svc.call_tool("manage_course_day_override", {
            "action": "add",
            "target_date": "2026-12-28",
            "kind": "note",
            "extra_note": "带水彩笔",
        })
        self.assertIn("2026-12-28", out_ov)
        out_day = svc.call_tool("get_daily_courses", {"date": "2026-12-28"})
        self.assertIn("体育", out_day)
        self.assertIn("带水彩笔", out_day)

        # Configure times & add break via MCP
        out_cfg = svc.call_tool("manage_course_breaks", {
            "action": "configure",
            "weekday_time": "07:45",
            "weekend_time": "08:45",
        })
        self.assertIn("07:45", out_cfg)
        self.assertEqual(self.store.get_timetable_settings()["weekend_time"], "08:45")

        # Admin HTTP API smoke test
        fake_rt = Mock()
        fake_rt.tts.preview_text.return_value = b"RIFFfakewav"
        fake_rt.speak_test_announcement.return_value = {"ok": True, "output": "array", "text": "ok"}
        app = create_app(fake_rt, port=8765, store=self.store, ovsa_dir=self.root / "ovsa")
        client = TestClient(app, base_url="http://127.0.0.1:8765")
        headers = {"Origin": "http://127.0.0.1:8765", "Content-Type": "application/json"}

        r_wav = client.post("/api/household/timetable/preview-audio", headers=headers, json={"date": "2026-12-28"})
        self.assertEqual(r_wav.status_code, 200)
        self.assertEqual(r_wav.headers["content-type"], "audio/wav")
        self.assertEqual(r_wav.content, b"RIFFfakewav")

        r_ann = client.post("/api/household/timetable/announce", headers=headers, json={"date": "2026-12-28"})
        self.assertEqual(r_ann.status_code, 200)
        self.assertTrue(r_ann.json()["ok"])
        # Manual test broadcast must NOT consume the scheduled daily dedupe date!
        self.assertEqual(self.store.get_timetable_settings()["last_announced_date"], "")

        snap = client.get("/api/household").json()
        self.assertIn("timetable", snap)
        self.assertEqual(snap["timetable"]["settings"]["weekday_time"], "07:45")

        r_set = client.put(
            "/api/household/timetable/settings",
            headers=headers,
            json={"weekday_time": "07:40", "weekend_time": "08:30", "paused": True},
        )
        self.assertEqual(r_set.status_code, 200)
        self.assertTrue(r_set.json()["paused"])

        r_add = client.post(
            "/api/household/timetable/courses",
            headers=headers,
            json={"weekday": 6, "category": "extracurricular", "name": "游泳", "time_slot": "10:00-11:00"},
        )
        self.assertEqual(r_add.status_code, 200)
        cid = r_add.json()["courses"][0]["id"]
        self.assertEqual(client.delete(f"/api/household/timetable/courses/{cid}", headers={"Origin": "http://127.0.0.1:8765"}).json(), {"deleted": True})

        r_brk = client.post(
            "/api/household/timetable/breaks",
            headers=headers,
            json={"title": "暑假", "start_date": "2027-07-10", "end_date": "2027-08-31"},
        )
        self.assertEqual(r_brk.status_code, 200)
        bid = r_brk.json()["id"]
        self.assertEqual(client.delete(f"/api/household/timetable/breaks/{bid}", headers={"Origin": "http://127.0.0.1:8765"}).json(), {"deleted": True})


if __name__ == "__main__":
    unittest.main()
