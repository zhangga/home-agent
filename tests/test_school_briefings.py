"""School notices in the timetable, morning briefing and bedtime summary."""

import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from home_agent.home_delivery import HouseholdDispatcher
from home_agent.home_store import HouseholdStore


class SchoolBriefingsTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = HouseholdStore(root / "home.db")
        self.store.upsert_member("a", "小青", role="child")
        self.store.upsert_member("b", "小蓝", role="child")
        self.store.save_courses([
            {"weekday": 3, "name": "科学", "reminder_note": "带实验册"},
            {"weekday": 3, "category": "extracurricular", "name": "小提琴"},
        ], member="a")
        self.store.update_timetable_settings(weekday_time="07:25", weekend_time="09:10")

    def school_event(self, day, time, title, *, kind=None, member="a"):
        event = self.store.upsert_schedule(
            title, due_at=f"{day}T{time}:00", kind="event", target_member=member,
            source="school_notice", channel="none",
        )
        if kind:
            ov = self.store.upsert_course_day_override(
                day, member=member, kind=kind, extra_note=f"{time} {title}",
            )
            with self.store._connect() as db:
                db.execute(
                    "UPDATE course_day_overrides SET source='school_notice', schedule_id=? WHERE id=?",
                    (event["id"], ov["id"]),
                )
        return event["id"]

    def start_break(self):
        holiday = self.store.add_course_break("冬休", "2027-01-06", "2027-01-06", member="a")
        with self.store._connect() as db:
            db.execute("UPDATE course_breaks SET end_date='' WHERE id=?", (holiday["id"],))

    def test_open_break_pauses_only_this_child_and_keeps_extracurricular(self):
        self.start_break()
        self.assertIn("科学", self.store.resolve_daily_courses("2026-12-30")["announcement_text"])
        day = "2027-01-27"
        plan = self.store.resolve_daily_courses(day)
        self.assertIn("小提琴", plan["announcement_text"])
        self.assertNotIn("科学", plan["announcement_text"])
        self.assertIn("冬休", plan["member_plans"][0]["school_pause_reason"])
        self.assertEqual(plan["broadcast_time"], "09:10")
        self.assertEqual(self.store.resolve_morning_briefing(day)["broadcast_time"], "09:10")
        self.assertNotIn("实验册", self.store.resolve_bedtime_summary(day)["weixin_text"])
        self.store.save_courses([{"weekday": 3, "name": "英语"}], member="b")
        family = self.store.resolve_morning_briefing(day)
        self.assertEqual(family["broadcast_time"], "07:25")
        self.assertIn("小蓝校内课有英语", family["spoken_text"])
        self.assertNotIn("科学", family["spoken_text"])

    def test_adjusted_workday_during_break_does_not_prompt_for_textbooks(self):
        self.start_break()
        self.store.update_briefing_settings(morning_every_day=True)
        weather = {"temp_min": 3, "temp_max": 9}
        day = "2027-01-31"  # adjusted Sunday
        morning = self.store.resolve_morning_briefing(day, weather=weather)
        self.assertNotIn("课本", morning["spoken_text"])
        self.assertFalse(morning["has_courses"])
        self.assertEqual(morning["broadcast_time"], "09:10")
        claim = self.store.claim_morning_briefing_broadcast
        self.assertIsNone(claim(datetime(2027, 1, 31, 7, 25), weather=weather))
        self.assertIsNotNone(claim(datetime(2027, 1, 31, 9, 10), weather=weather))

    def test_all_day_break_has_no_midnight_in_speech_or_wechat(self):
        self.start_break()
        day = "2027-01-06"
        self.school_event(day, "00:00", "冬休开始")
        morning = self.store.resolve_morning_briefing(day)
        self.assertEqual(morning["broadcast_time"], "09:10")
        for result in (morning, self.store.resolve_bedtime_summary(day)):
            self.assertEqual(result["schedules"][0]["time"], "00:00")
            for key in ("spoken_text", "weixin_text"):
                self.assertEqual(result[key].count("冬休开始"), 1)
                self.assertNotIn("凌晨", result[key])
                self.assertNotIn("00:00", result[key])

    def test_weekend_attendance_triggers_early_and_only_once(self):
        day = "2027-01-10"  # regular Sunday
        self.school_event(day, "08:05", "返校参加展览", kind="skip_school")
        plan = self.store.resolve_daily_courses(day)
        self.assertEqual(plan["broadcast_time"], "07:25")
        self.assertIn("返校参加展览", plan["announcement_text"])
        claim = self.store.claim_morning_briefing_broadcast(datetime(2027, 1, 10, 7, 25))
        self.assertIsNotNone(claim)
        self.assertEqual(claim["spoken_text"].count("返校参加展览"), 1)
        self.assertIsNone(self.store.claim_daily_timetable_broadcast(datetime(2027, 1, 10, 7, 26)))
        self.assertIsNone(self.store.claim_morning_briefing_broadcast(datetime(2027, 1, 10, 9, 10)))

    def test_only_linked_schedules_are_omitted_from_rendered_briefings(self):
        day = "2027-01-06"
        self.school_event(day, "09:00", "英语测验", kind="note")
        self.school_event(day, "13:10", "提前放学", kind="note")
        self.school_event(day, "14:00", "线上家长会")
        self.school_event(day, "15:00", "足球训练", member="b")
        self.store.upsert_schedule("接奶奶", due_at=f"{day}T16:00:00", kind="event")
        for result in (self.store.resolve_morning_briefing(day), self.store.resolve_bedtime_summary(day)):
            self.assertEqual(len(result["schedules"]), 5)
            self.assertTrue(result["has_schedules"])
            for key in ("spoken_text", "weixin_text"):
                self.assertIn("科学", result[key])
                self.assertIn("带实验册", result[key])
                for text in ("英语测验", "提前放学", "线上家长会", "足球训练", "接奶奶"):
                    self.assertEqual(result[key].count(text), 1, result[key])

    def test_schedules_still_render_when_courses_are_off(self):
        day = "2027-01-10"
        self.school_event(day, "08:05", "返校参加展览", kind="skip_school")
        for enabled, paused in ((False, False), (True, True)):
            self.store.update_timetable_settings(enabled=enabled, paused=paused)
            morning = self.store.resolve_morning_briefing(day)
            self.assertEqual(morning["broadcast_time"], "07:25")
            for result in (morning, self.store.resolve_bedtime_summary(day)):
                self.assertFalse(result["has_courses"])
                self.assertEqual(result["spoken_text"].count("返校参加展览"), 1)
                self.assertEqual(result["weixin_text"].count("返校参加展览"), 1)

    def test_dispatcher_switches_windows_and_respects_the_timetable_fallback(self):
        spoken = []
        dispatcher = HouseholdDispatcher(
            self.store, ovsa_dir=self.store.db_path.parent, weather_fetcher=None,
            on_room_announce=spoken.append,
        )
        self.start_break()
        self.school_event("2027-01-10", "08:05", "返校参加展览", kind="skip_school")
        self.school_event("2027-01-24", "08:05", "合唱排练", kind="skip_school")
        for day, early, late in ((6, 0, 1), (10, 1, 0), (20, 0, 1), (24, 1, 0)):
            if day == 20:
                self.store.update_briefing_settings(morning_enabled=False)
            for hour, minute, expected in ((7, 25, early), (9, 10, late)):
                counts = dispatcher.tick(datetime(2027, 1, day, hour, minute))
                self.assertEqual(counts["timetable_announced"], expected)
                self.assertEqual(counts["morning_briefing_announced"], expected if day < 20 else 0)
                self.assertEqual(counts["schedules_fired"], 0)
        self.assertEqual(len(spoken), 4)
        self.assertEqual("".join(spoken).count("小提琴"), 2)
        self.assertEqual("".join(spoken).count("返校参加展览"), 1)
        self.assertEqual("".join(spoken).count("合唱排练"), 1)
