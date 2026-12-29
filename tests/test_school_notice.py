"""A single shared school notice feeds the family calendar and actual daily plan."""

import json
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient
from family_ov_fixture import FamilyOV
from home_agent.admin_web import create_app
from home_agent.family_notes import FamilyNotes, NoteConflict
from home_agent.home_mcp import HomeMcpService
from home_agent.home_store import HouseholdStore


class SchoolNoticeTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = self.root / "family.db"
        self.store = HouseholdStore(self.db)
        self.store.upsert_member("kid", "小雨", role="child")
        self.store.save_courses([
            {"weekday": day, "category": "school", "name": "科学", "reminder_note": "带实验材料"}
            for day in range(1, 6)
        ] + [{"weekday": 3, "category": "extracurricular", "name": "钢琴"}])
        self.ov = FamilyOV(self, self.root)
        self.wx = HomeMcpService(self.store, actor="alice", source="weixin", family_notes=self.ov.notes)
        self.mike = HomeMcpService(HouseholdStore(self.db), source="voice", family_notes=FamilyNotes(self.root))
        self.holiday = {"kind": "break", "date": "2027-01-25", "title": "寒假", "until_notice": True}
        self.pickup = {"kind": "dismissal", "date": "2027-01-06", "time": "15:10", "title": "提前放学"}
        self.note = {"category": "general", "title": "学校通知", "content": "本学期放学、考试及假期安排"}

    def save(self, *changes, **kw):
        args = dict(notes=[self.note], school_changes=list(changes), shareable=True)
        args.update(kw)
        reply = self.wx.call_tool("save_family_notes", args)
        return json.loads(reply.split("\n", 1)[1])

    def test_sync_retry_and_correction_preserve_manual_records(self):
        self.store.upsert_schedule("提前放学", due_at="2027-01-06T14:00:00+08:00", channel="weixin")
        self.store.upsert_course_day_override("2027-01-06", extra_note="带围巾")
        changes = [self.pickup, self.holiday,
                   {"kind": "break", "title": "居家调整", "date": "2027-01-21", "end_date": "2027-01-22"}]
        first = self.save(*changes)
        self.assertEqual(first, self.save(*changes))
        self.assertEqual(len(self.ov.notes.find()), 1)
        self.assertEqual(len(self.store.list_course_breaks()), 2)
        self.assertEqual(len(self.store.list_course_day_overrides()), 2)
        self.assertEqual(len(self.store.list_schedules()), 4)
        self.save({**self.pickup, "time": "14:50"})
        plan = self.mike.call_tool("get_daily_courses", {"date": "2027-01-06"})
        self.assertIn("带围巾", plan)
        self.assertIn("14:50", plan)
        self.assertNotIn("15:10", plan)
        notices = [s for s in self.store.list_schedules() if s["source"] == "school_notice"]
        self.assertEqual(len(notices), 3)
        self.assertTrue(all(s["channel"] == "none" and s["next_notify_at"] is None for s in notices))
        self.assertEqual(len(self.store.list_courses()), 6)
        for day in ("2027-01-21", "2027-01-22", "2027-01-25", "2027-03-12"):
            self.assertNotIn("实验材料", self.store.resolve_bedtime_summary(day)["weixin_text"])
        self.assertIn("钢琴", self.store.resolve_daily_courses("2027-01-27")["announcement_text"])

    def test_later_correction_cannot_overtake_a_pending_calendar_write(self):
        # Pause WeChat's first calendar write after OV has published the notice.
        # A second worker can then see it and submit a fresh correction.
        pending, corrected = Event(), Event()
        connect = sqlite3.connect

        def pause_first_write(statement):
            if statement.startswith("BEGIN IMMEDIATE") and not pending.is_set():
                pending.set()
                corrected.wait(timeout=0.5)

        def delayed_connection(*args, **kwargs):
            conn = connect(*args, **kwargs)
            conn.set_trace_callback(pause_first_write)
            return conn

        with patch("sqlite3.connect", delayed_connection), ThreadPoolExecutor(max_workers=1) as pool:
            first = pool.submit(self.save, self.pickup, notes=[dict(self.note, content="15:10 放学")])
            try:
                self.assertTrue(pending.wait(timeout=5))
                notice, = self.ov.notes.find()
                correction = dict(self.note, id=notice["id"], revision=notice["revision"], content="16:00 放学")
                self.mike.call_tool("save_family_notes", {
                    "notes": [correction],
                    "school_changes": [dict(self.pickup, time="16:00")], "shareable": True,
                })
            finally:
                corrected.set()
            first.result()

        current, = self.ov.notes.find()
        event, = self.store.schedules_for_date(self.pickup["date"])
        override, = self.store.list_course_day_overrides()
        self.assertEqual(current["content"], "16:00 放学")
        self.assertEqual(event["time"], "16:00")
        self.assertIn("16:00", override["extra_note"])

    def test_stale_correction_cannot_change_the_calendar(self):
        self.save(self.pickup, notes=[dict(self.note, content="15:10 放学")])
        original, = self.ov.notes.find()
        base = dict(self.note, id=original["id"], revision=original["revision"])
        self.save(dict(self.pickup, time="16:00"), notes=[dict(base, content="16:00 放学")])
        with self.assertRaises(NoteConflict):
            self.mike.call_tool("save_family_notes", {
                "notes": [dict(base, content="14:30 放学")],
                "school_changes": [dict(self.pickup, time="14:30")], "shareable": True,
            })
        self.assertEqual(self.ov.notes.get(original["id"])["content"], "16:00 放学")
        self.assertEqual(self.store.schedules_for_date(self.pickup["date"])[0]["time"], "16:00")
        self.assertIn("16:00", self.store.resolve_daily_courses(self.pickup["date"])["announcement_text"])

    def test_preparations_deadlines_and_pickup_flow_once_into_both_briefings(self):
        day = self.pickup["date"]
        clothing = dict(kind="wear", date=day, title="穿校服")
        payment = dict(kind="payment", date=day, title="缴纳活动费", time="13:30")
        changes = [dict(kind="bring", date=day, title="带跳绳"), clothing, payment, self.pickup]
        saved = self.save(*changes)
        self.assertEqual(saved, self.save(*changes))
        self.assertEqual(len(self.ov.notes.find()), 1)
        self.assertEqual(len(self.store.list_schedules()), 4)
        for scheduled in self.store.list_schedules():
            self.assertEqual(scheduled["channel"], "none")
            self.assertIsNone(scheduled["next_notify_at"])
        for text in (self.store.resolve_daily_courses(day)["announcement_text"],
                     self.store.resolve_morning_briefing(day)["spoken_text"],
                     self.store.resolve_bedtime_summary(day)["weixin_text"]):
            for term in ("带跳绳", "穿校服", "缴纳活动费", "13:30", "15:10"):
                self.assertEqual(text.count(term), 1, text)
        self.save(dict(payment, previous_date=day, date="2027-01-07"))
        self.assertNotIn("缴纳活动费", self.store.resolve_morning_briefing(day)["spoken_text"])
        self.assertIn("缴纳活动费", self.store.resolve_bedtime_summary("2027-01-07")["weixin_text"])
        self.assertIn("科学", self.store.resolve_daily_courses(day)["announcement_text"])

    def test_invalid_preparations_rejected_before_openviking(self):
        for change in (dict(kind="payment", title="缴纳活动费", details="支付链接"),
                       dict(kind="payment", title="缴纳活动费 30 元"),
                       dict(kind="payment", title="转账 123456789"),
                       dict(kind="payment", title="缴费 https://example.invalid"),
                       dict(kind="wear", title="穿校服", replaces_classes=True),
                       dict(kind="bring", title="带水壶", end_date="2027-01-08")):
            with self.assertRaises(ValueError):
                self.save(dict(change, date="2027-01-06"))
        self.assertFalse(self.ov.requests)
        self.assertFalse(self.store.list_schedules())

    def test_range_special_dismissal_and_exams_when_regular_classes_continue(self):
        changes = [
            {"kind": "dismissal", "date": "2027-01-08", "end_date": "2027-01-12",
             "time": "16:10", "title": "常规放学"},
            {"kind": "exam", "date": "2027-01-12", "time": "08:30", "end_time": "09:40",
             "title": "数学考试", "details": "带量角器"},
            {"kind": "exam", "date": "2027-01-12", "time": "10:10", "title": "语文考试"},
            {**self.pickup, "date": "2027-01-12"},
        ]
        self.save(*changes)
        self.assertEqual(len(self.store.list_schedules()), 5)
        self.assertFalse(self.store.schedules_for_date("2027-01-09"))
        self.assertIn("16:10", self.store.resolve_daily_courses("2027-01-11")["announcement_text"])
        morning = self.store.resolve_morning_briefing("2027-01-12")
        for text in ("校内课有科学", "数学考试", "语文考试", "带量角器", "15:10"):
            self.assertEqual(morning["spoken_text"].count(text), 1)
        self.assertNotIn("16:10", morning["spoken_text"])
        self.assertEqual(len(morning["schedules"]), 3)
        self.assertNotIn("放学", self.store.resolve_daily_courses("2027-01-14")["announcement_text"])

    def test_activity_and_confirmed_resumption(self):
        self.save(self.holiday,
                  {"kind": "activity", "date": "2027-01-24", "time": "08:15", "title": "结业活动",
                   "details": "穿运动服", "replaces_classes": True})
        plan = self.store.resolve_morning_briefing("2027-01-24")
        self.assertEqual(plan["broadcast_time"], "07:40")
        self.assertIn("穿运动服", plan["spoken_text"])
        self.save({"kind": "return", "date": "2027-02-22", "title": "正式复课"})
        self.assertEqual(self.store.list_course_breaks()[0]["end_date"], "2027-02-21")
        self.assertIn("科学", self.store.resolve_daily_courses("2027-02-22")["announcement_text"])
        self.save(self.holiday)  # an old duplicate must not reopen a closed holiday
        self.assertEqual(self.store.list_course_breaks()[0]["end_date"], "2027-02-21")

    def test_invalid_or_private_batch_rolls_back_and_child_is_scoped(self):
        for change in (dict(self.holiday, until_notice=False), dict(self.pickup, time="31:00"),
                       dict(self.pickup, date="2027-02-30"), dict(self.pickup, raw_chat="private"),
                       dict(self.holiday, end_date="2027-01-30"), dict(self.pickup, kind="unknown")):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.save(self.pickup, change)
        with self.assertRaises(ValueError):
            self.save(self.holiday, shareable=False)
        self.store.upsert_member("kid2", "小林", role="child")
        with self.assertRaises(ValueError):
            self.save(self.holiday)
        with self.assertRaises(ValueError):
            self.save(self.holiday, member="无匹配")
        self.assertFalse(self.ov.notes.find())
        self.assertFalse(self.store.list_schedules())
        self.assertFalse(self.store.list_course_day_overrides())
        self.save(self.holiday, member="小林")
        self.assertTrue(self.store.resolve_daily_courses("2027-01-26", member="kid")["should_announce"])

    def test_open_break_can_be_closed_from_admin_and_voice(self):
        self.save(self.holiday)
        bid = self.store.list_course_breaks()[0]["id"]
        origin = "http://127.0.0.1:8765"
        with TestClient(create_app(Mock(), store=self.store, ovsa_dir=self.root), base_url=origin) as client:
            url = f"/api/household/timetable/breaks/{bid}/resume"
            for date, status in [("2027-01-25", 400), ("2027-02-22", 200)]:
                response = client.post(url, headers={"Origin": origin}, json={"resume_date": date})
                self.assertEqual(response.status_code, status)
            self.assertEqual(response.json()["end_date"], "2027-02-21")
        self.save({**self.holiday, "title": "暑假", "date": "2027-07-01"})
        bid = self.store.list_course_breaks()[-1]["id"]
        response = self.mike.call_tool("manage_course_breaks", {
            "action": "resume", "break_id": bid, "resume_date": "2027-09-01",
        })
        self.assertIn("2027-08-31", response)

    def test_ov_failure_keeps_calendar_untouched(self):
        self.ov.fail = "content/batch-write"
        with self.assertRaisesRegex(RuntimeError, "未完全确认"):
            self.save(self.pickup, self.holiday)
        self.assertFalse(self.ov.files)
        self.assertFalse(self.store.list_schedules())
        self.assertFalse(self.store.list_course_day_overrides())
        self.ov.fail = None
        self.ov.drop = True
        with self.assertRaisesRegex(RuntimeError, "未完全确认"):
            self.save(self.pickup)
        self.assertFalse(self.store.list_schedules())

    def test_timetable_failure_reports_saved_note_and_permits_retry(self):
        with sqlite3.connect(self.db) as conn:
            conn.execute("CREATE TRIGGER block BEFORE INSERT ON course_breaks BEGIN SELECT RAISE(ABORT,'fail'); END")
        with self.assertRaisesRegex(RuntimeError, "OpenViking 已收录.*日程和课表未同步"):
            self.save(self.pickup, self.holiday)
        note, = self.ov.notes.find()
        self.assertFalse(self.store.list_schedules())
        self.assertFalse(self.store.list_course_day_overrides())
        with sqlite3.connect(self.db) as conn:
            conn.execute("DROP TRIGGER block")
        self.assertEqual(self.save(self.pickup, self.holiday)["ids"], [note["id"]])
        self.assertEqual(len(self.store.list_schedules()), 2)
        self.assertEqual(len(self.ov.files), 1)
        self.ov.notes.delete(note["id"], revision=note["revision"])
        self.assertEqual(len(self.store.list_schedules()), 2)

    def test_guest_cannot_retrieve_or_change_school_material_through_other_tools(self):
        ids = self.save(self.pickup, self.holiday)["schedule_ids"]
        self.store.set_guest_mode(True)
        day = {"date": self.pickup["date"], "include_weather": False}
        guest = HomeMcpService(self.store, actor="homeagent")
        for tool, args in [
            ("find_family_notes", {}), ("list_schedules", {}), ("list_timetable", {}),
            ("get_daily_courses", day), ("get_morning_briefing", day), ("get_bedtime_summary", day),
            ("update_schedule_status", {"schedule_id": ids[0], "status": "delete"}),
            ("manage_course_day_override", {"action": "list"}),
            ("manage_course_breaks", {"action": "delete", "break_id": self.store.list_course_breaks()[0]["id"]}),
        ]:
            with self.subTest(tool=tool), self.assertRaisesRegex(ValueError, "访客"):
                guest.call_tool(tool, args)
        self.assertIn("15:10", self.wx.call_tool("get_daily_courses", day))
        self.assertEqual(len(self.store.list_schedules()), 2)

    def test_date_only_exam_and_timed_dismissal(self):
        day = self.pickup["date"]
        self.save(dict(kind="exam", date=day, title="数学考试"), self.pickup)
        for plan in (self.store.resolve_morning_briefing(day), self.store.resolve_bedtime_summary(day)):
            self.assertEqual(plan["spoken_text"].count("数学考试"), 1)
            self.assertIn("15:10", plan["spoken_text"])
            self.assertNotIn("00:00", plan["spoken_text"])
        with self.assertRaises(ValueError):
            self.save(dict(kind="exam", date=day, title="数学考试", end_time="10:00"))

    def test_manual_return_can_be_rescheduled_by_school(self):
        self.save(self.holiday)
        bid = self.store.list_course_breaks()[0]["id"]
        self.store.resume_course_break(bid, "2027-02-22")
        self.save(dict(kind="return", title="开学", date="2027-02-24", previous_date="2027-02-22"))
        self.assertEqual(self.store.list_course_breaks()[0]["end_date"], "2027-02-23")
        self.assertFalse(self.store.resolve_daily_courses("2027-02-22")["should_announce"])

    def test_school_can_replace_a_fixed_end_with_until_notice(self):
        self.save(dict(kind="break", title="停课", date="2027-01-25", end_date="2027-01-26"))
        self.save(self.holiday)
        self.assertFalse(self.store.list_course_breaks()[0]["end_date"])

    def test_all_day_silence_keeps_school_events_out_of_summaries(self):
        self.save(self.pickup)
        day = self.pickup["date"]
        self.store.upsert_course_day_override(day, kind="skip_all", member="kid")
        self.assertIn("提前放学", self.store.schedules_for_date(day)[0]["title"])
        for plan in (self.store.resolve_morning_briefing(day), self.store.resolve_bedtime_summary(day)):
            self.assertNotIn("提前放学", plan["spoken_text"] + plan["weixin_text"])

    def test_courses_created_before_registration_follow_the_only_child(self):
        db = HouseholdStore(self.root / "initial.db")
        db.save_courses([dict(name="科学", weekday=2)])
        db.upsert_member("kid", "小雨", role="child")
        changes = db.prepare_school_changes([self.holiday])
        db.save_school_changes(child_id=changes.child_id, items=changes.items, added_by="家长")
        self.assertIn("科学", db.resolve_morning_briefing("2027-01-19")["spoken_text"])
        self.assertNotIn("科学", db.resolve_morning_briefing("2027-01-26")["spoken_text"])

    def test_late_school_closure_suspends_only_routine_pickup(self):
        day = self.pickup["date"]
        self.store.upsert_schedule("接家人", due_at=day+"T16:00:00+08:00", channel="weixin")
        self.save({**self.pickup, "end_date": "2027-01-08"})
        def check(allowed):
            self.assertEqual("提前放学" in self.store.resolve_morning_briefing(day)["spoken_text"], allowed)
            self.assertEqual("提前放学" in self.store.resolve_bedtime_summary(day)["weixin_text"], allowed)
            self.assertEqual([s["title"] for s in self.store.schedules_for_date(day)],
                             ["提前放学", "接家人"] if allowed else ["停课（至2027-01-06）", "接家人"])
            self.assertIn("接家人", self.store.resolve_morning_briefing(day)["spoken_text"])
        check(True)
        sid = self.save(dict(kind="break", date=day, end_date=day, title="停课"))["schedule_ids"][0]
        check(False)
        self.store.update_schedule_status(sid, "cancelled")
        check(True)
        self.store.update_schedule_status(sid, "active")
        check(False)
        self.store.delete_course_break(self.store.list_course_breaks()[0]["id"])
        check(True)
        self.assertFalse(self.store.list_schedules(query="停课", status="all"))

    def test_calendar_and_timetable_cancellations_work_both_ways(self):
        activity = dict(kind="activity", date="2027-01-06", title="运动会", time="09:00", replaces_classes=True)
        sid = self.save(activity)["schedule_ids"][0]
        self.store.update_schedule_status(sid, "cancelled")
        self.assertFalse(self.store.list_course_day_overrides())
        self.assertIn("科学", self.store.resolve_daily_courses(activity["date"])["announcement_text"])
        self.store.update_schedule_status(sid, "active")
        self.store.delete_course_day_override(self.store.list_course_day_overrides()[0]["id"])
        self.assertFalse(self.store.list_schedules(status="all"))
        for sid in self.save(activity, self.holiday)["schedule_ids"]:
            self.store.update_schedule_status(sid, "delete")
        self.assertFalse(self.store.list_course_breaks())
        self.assertFalse(self.store.list_course_day_overrides())

    def test_return_rescheduled_then_withdrawn(self):
        back = dict(kind="return", date="2027-02-22", title="复课")
        self.save(self.holiday, back)
        later = dict(back, date="2027-02-24", previous_date=back["date"])
        sid = self.save(later)["schedule_ids"][0]
        self.save(later)
        self.assertFalse(self.store.schedules_for_date(back["date"]))
        self.assertFalse(self.store.resolve_daily_courses(back["date"])["should_announce"])
        self.assertEqual(self.store.list_course_breaks()[0]["end_date"], "2027-02-23")
        self.assertEqual(len(self.store.list_schedules()), 2)
        self.store.update_schedule_status(sid, "cancelled")
        self.assertFalse(self.store.list_course_breaks()[0]["end_date"])
        self.store.update_schedule_status(sid, "active")
        self.assertEqual(self.store.list_course_breaks()[0]["end_date"], "2027-02-23")
        self.store.update_schedule_status(sid, "delete")
        self.assertFalse(self.store.list_course_breaks()[0]["end_date"])
