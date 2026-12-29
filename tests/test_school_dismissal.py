"""One-day school pickups take priority without erasing the routine time."""

import sqlite3
import tempfile
import unittest
from pathlib import Path

from home_agent.home_store import HouseholdStore


class SchoolDismissalTest(unittest.TestCase):
    def setUp(self):
        self.db = Path(self.enterContext(tempfile.TemporaryDirectory())) / "test.db"
        self.store = HouseholdStore(self.db)
        self.store.upsert_member("a", "小青", role="child")
        self.store.upsert_member("b", "小蓝", role="child")
        self.routine = dict(kind="dismissal", date="2027-01-06", end_date="2027-01-08",
                            time="16:10", title="常规放学")
        self.early = dict(kind="dismissal", date="2027-01-06", time="15:00", title="提前放学")

    def save(self, *changes, member="a"):
        _, school = self.store.save_family_material(
            [dict(category="general", title="学校通知", content="本周放学安排")],
            source="weixin", added_by="家长", member=member, school_changes=list(changes),
        )
        return school["schedule_ids"]

    def check_pickup(self, day, time, member="a"):
        events = [s for s in self.store.schedules_for_date(day)
                  if s["target_member_id"] == member and s["source"] == "school_notice"]
        self.assertEqual([s["time"] for s in events], [time])
        adjustments = self.store.list_course_day_overrides(from_date=day, to_date=day, member=member)
        self.assertEqual([ov["schedule_id"] for ov in adjustments], [events[0]["id"]])
        self.assertTrue(adjustments[0]["extra_note"].startswith(time))
        return events[0]["id"]

    def test_move_and_retry_within_range_restores_original_day(self):
        old, new = "2027-01-06", "2027-01-07"
        regular_ids = self.save(self.routine)
        self.save(self.routine, member="b")
        manual = self.store.upsert_schedule("接孩子", due_at=new + "T14:30:00", target_member="a", channel="weixin")
        early_id, = self.save(self.early)
        self.assertEqual(self.check_pickup(old, "15:00"), early_id)
        self.check_pickup(old, "16:10", member="b")
        move = dict(self.early, previous_date=old, date=new)
        for _ in range(2):
            self.assertEqual(self.save(move), [early_id])
            self.assertEqual(self.check_pickup(old, "16:10"), regular_ids[0])
            self.assertEqual(self.check_pickup(new, "15:00"), early_id)
        self.assertEqual(self.store.list_schedules(query="接孩子"), [manual])
        self.assertEqual(self.save(dict(self.routine, time="16:20")), regular_ids)
        self.check_pickup(new, "15:00")
        self.store.update_schedule_status(early_id, "cancelled")
        self.assertEqual(self.check_pickup(new, "16:20"), regular_ids[1])
        self.store.update_schedule_status(early_id, "active")
        self.assertEqual(self.check_pickup(new, "15:00"), early_id)

    def test_same_batch_in_either_order_and_delete_from_timetable(self):
        for member, changes in (("a", [self.early, self.routine]), ("b", [self.routine, self.early])):
            self.save(*changes, member=member)
            day = self.early["date"]
            self.check_pickup(day, "15:00", member)
            override, = self.store.list_course_day_overrides(from_date=day, to_date=day, member=member)
            self.store.delete_course_day_override(override["id"])
            self.check_pickup(day, "16:10", member)

    def test_upgrade_preserves_ids_of_both_kinds_of_pickup(self):
        regular_ids = self.save(self.routine)
        early_id, = self.save(dict(self.early, date="2027-01-11"))
        with sqlite3.connect(self.db) as conn:
            conn.execute("UPDATE schedules SET school_key='dismissal:' || substr(due_at,1,10) "
                         "WHERE notes='阶段性放学安排'")
        for _ in range(2):
            self.store = HouseholdStore(self.db)
            self.assertEqual(self.save(self.routine), regular_ids)
            self.assertEqual(self.check_pickup("2027-01-11", "15:00"), early_id)
        self.save(dict(self.early, previous_date="2027-01-11"))
        self.assertEqual(self.check_pickup(self.early["date"], "15:00"), early_id)
