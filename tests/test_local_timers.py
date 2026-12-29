"""Household timers with an isolated database, a manual clock and a silent queue."""
import datetime as dt
import queue
import sqlite3
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from home_agent.home_store import HouseholdStore
from home_agent.local_timer import LocalTimerManager


class TimerManagerTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = HouseholdStore(root / "home.db")
        self.now = dt.datetime(2026, 12, 28, 16, 0).timestamp()
        self.rings = queue.Queue()
        self.manager = self._new_manager()

    def _new_manager(self, on_ring=None, *, autostart=True):
        manager = LocalTimerManager(
            store=self.store, on_ring=on_ring or self.rings.put, clock=lambda: self.now, autostart=autostart,
        )
        self.addCleanup(manager.close)
        return manager

    def _restart(self, elapsed=0):
        self.manager.close()
        self.now += elapsed
        self.store = HouseholdStore(self.store.db_path)
        self.manager = self._new_manager()

    def _create(self, seconds=60, label=""):
        return self.manager.apply(dict(action="create", kind="timer", label=label, seconds=seconds))

    def test_restart_and_sleep_catch_up_without_ringing_or_retaining_content(self):
        self._create(10, "私有任务")
        self._create(25)
        self._create(90)
        self._advance(10)
        self.rings.get(timeout=2)
        self._restart(20)
        self._advance(125)
        deadline = time.monotonic() + 2
        while self.manager.active_count() and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertTrue(self.rings.empty())
        self._restart()
        with self.store._connect() as conn:
            rows = [dict(r) for r in conn.execute("SELECT * FROM ring_receipts ORDER BY fire_at")]
        self.assertEqual([r["reason"] for r in rows], ["interrupted", "overdue", "overdue"])
        self.assertNotIn("私有任务", str(rows))
        self.assertFalse(self.manager.active_count())

    def test_snooze_and_explicit_stop_remove_inflight_receipts(self):
        task = self._create(10)
        self._advance(10)
        old = self.rings.get(timeout=2)
        self.manager.apply(dict(action="snooze", id=task["id"], seconds=10))
        self.manager.finish(old, missed=True)
        self._advance(10)
        self.rings.get(timeout=2)
        self.manager.apply(dict(action="cancel", id=task["id"]))
        self._restart()
        with self.store._connect() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM ring_receipts").fetchone()[0], 0)

    def _advance(self, seconds):
        self.now += seconds
        # Wake the real scheduler without needing to sleep for a wall-clock tick.
        with self.manager._changed:
            self.manager._changed.notify()

    def test_restart_keeps_future_tasks_with_original_deadlines_and_drops_expired_ones(self):
        self.assertIn("06:30", self.manager.handle_utterance("明早六点半叫我起床"))
        self.assertIn("煮蛋", self.manager.handle_utterance("六分钟后提醒我煮蛋"))
        self._create(15, "已过期")
        tasks = self.manager.snapshot()
        self.assertEqual([t["label"] for t in tasks], ["已过期", "煮蛋", "起床"])
        self.assertEqual([t["remaining_s"] for t in tasks], [15, 360, 52200])
        self._restart(elapsed=30)
        self.assertEqual(self.manager.snapshot(), [
            {**t, "remaining_s": t["remaining_s"] - 30} for t in tasks[1:]
        ])
        self.assertTrue(self.rings.empty())
        self._advance(330)
        timer = self.rings.get(timeout=2)
        self.assertEqual(timer.id, tasks[1]["id"])
        self.assertIn("煮蛋", timer.message)
        self._restart()
        self.assertTrue(timer.cancel.is_set())
        self.assertEqual([t["kind"] for t in self.manager.snapshot()], ["alarm"])
        with self.store._connect() as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM local_timers").fetchone()[0], 1)

    def test_deferred_start_waits_for_player_then_accepts_snooze_and_stop(self):
        self._create(1)
        self.manager.close()
        unused = self._new_manager(autostart=False)
        unused.close()
        with self.assertRaises(RuntimeError):
            unused.start()
        self.manager = self._new_manager(autostart=False)
        self._advance(1)
        self.assertTrue(self.rings.empty())
        self.manager.start()
        self.manager.start()
        first = self.rings.get(timeout=2)
        self.assertIn("5分钟", self.manager.handle_utterance("再睡五分钟"))
        self.assertTrue(first.cancel.is_set())
        self._advance(300)
        second = self.rings.get(timeout=2)
        self.assertEqual(second.id, first.id)
        self.assertIn("已取消", self.manager.handle_utterance("知道了"))
        self.assertTrue(second.cancel.is_set())
        self.assertEqual(self.manager.snapshot(), [])

    def test_named_adjust_query_cancel_and_explicit_all_are_scoped(self):
        say = self.manager.handle_utterance
        self.assertIn("炖汤", say("炖汤倒计时二十分钟"))
        self.assertIn("煮蛋", say("六分钟后提醒我煮蛋"))
        self.assertIn("闹钟", say("明早六点半叫我起床"))
        before = self.manager.snapshot()
        self.assertIn("多个", say("取消倒计时"))
        self.assertIn("多个", say("再加五分钟"))
        self.assertIsNone(say("会议还剩多久"))
        self.assertIsNone(say("取消会议"))
        self.assertIn("没有", say("取消烤箱倒计时"))
        self.assertEqual(before, self.manager.snapshot())
        self.assertIn("11分钟", say("把煮蛋倒计时再加五分钟"))
        self.assertIn("煮蛋倒计时还剩11分钟", say("煮蛋的倒计时还有多久"))
        self.assertIn("9分钟", say("煮蛋提前两分钟"))
        self.assertIn("06:28", say("起床闹钟提前两分钟"))
        self.assertIn("已取消", say("取消煮蛋的倒计时"))
        self._restart()
        self.assertEqual([t["label"] for t in self.manager.snapshot()], ["炖汤", "起床"])
        self._create(80)
        self.assertIn("已取消", self.manager.handle_utterance("取消所有倒计时"))
        self._restart()
        self.assertEqual([t["label"] for t in self.manager.snapshot()], ["起床"])
        self.assertIn("06:28", self.manager.handle_utterance("闹钟是几点"))

    def test_same_name_never_picks_an_arbitrary_timer(self):
        first = self._create(label="ABC")
        second = self._create(label="Ａ ｂ ｃ")
        self.assertTrue(self.manager.has_label("abc"))
        self.assertFalse(self.manager.has_label("AB"))
        self.assertFalse(self.manager.has_label(""))
        self.assertIn("同名", self.manager.handle_utterance("取消abc的倒计时"))
        self.assertIn("同名", self.manager.handle_utterance("abc倒计时提前十秒"))
        self.assertEqual(self.manager.snapshot(), [first, second])
        self.manager.apply(dict(action="cancel", id=first["id"]))
        self.assertEqual(self.manager.snapshot(), [second])
        self.assertIn("已取消", self.manager.handle_utterance("取消abc的倒计时"))
        self.assertFalse(self.manager.has_label("abc"))

    def test_alarm_adjustment_crosses_midnight_with_seconds(self):
        self.manager.apply(dict(action="create", kind="alarm", time="23:59"))
        self.assertIn("明天00:00:30", self.manager.handle_utterance("闹钟推迟一分半"))
        self._restart()
        self.assertIn("明天00:00:30", self.manager.handle_utterance("闹钟几点响"))
        self.assertIn("今天23:58:30", self.manager.handle_utterance("闹钟提前两分钟"))

    def test_same_deadline_snooze_only_one_and_late_finish_cannot_dismiss_new_ring(self):
        alarm = self.manager.apply(dict(action="create", kind="alarm", time="16:01", label="起床"))
        timer = self._create(60, "煮蛋")
        self._advance(60)
        first, second = self.rings.get(timeout=2), self.rings.get(timeout=2)
        self.assertEqual((first.id, second.id), (alarm["id"], timer["id"]))
        self.assertIn("起床", first.message)
        self.assertTrue(all(t["status"] == "ringing" for t in self.manager.snapshot()))
        self.manager.apply(dict(action="cancel", id=second.id))
        self.assertTrue(second.cancel.is_set())
        self.assertFalse(first.cancel.is_set())
        new = self.manager.apply(dict(action="snooze", id=first.id, seconds=300))
        self.assertTrue(first.cancel.is_set())
        self.assertEqual(new["id"], first.id)
        self.assertEqual(new["remaining_s"], 300)
        self.assertEqual(new["status"], "active")
        self.manager.finish(first)
        self.assertEqual(self.manager.snapshot(), [new])
        self._restart()
        self.assertEqual(self.manager.snapshot(), [new])
        self._advance(300)
        again = self.rings.get(timeout=2)
        self.manager.finish(first)
        self.assertFalse(again.cancel.is_set())
        self.manager.finish(again)
        self.assertEqual(self.manager.snapshot(), [])
        self._restart()
        self.assertEqual(self.manager.active_count(), 0)

    def test_dismissed_ring_cannot_be_snoozed_during_player_cleanup(self):
        self._create(1)
        self._advance(1)
        ring = self.rings.get(timeout=2)
        ring.cancel.set()
        with self.assertRaises(ValueError):
            self.manager.apply(dict(action="snooze", id=ring.id, seconds=120))
        self.manager.finish(ring)
        self._restart()
        self.assertEqual(self.manager.active_count(), 0)

    def test_validation_does_not_modify_schedule(self):
        task = self._create(600)
        op = dict(action="adjust", id=task["id"])
        create = dict(action="create", kind="timer", seconds=300)
        for data in (
            None, [], {}, {"action": "remove"}, {**op, "seconds": True}, {**op, "seconds": 0},
            {**op, "seconds": -600}, {**op, "seconds": 86400}, {**op, "seconds": 1.2},
            {**op, "seconds": 5, "id": True}, dict(action="cancel", id=998),
            dict(action="cancel", id=task["id"], label="extra"),
            dict(action="snooze", id=task["id"], seconds=5),
            {**create, "seconds": 0}, {**create, "seconds": 86401}, {**create, "seconds": "40"},
            {**create, "label": "a" * 33}, {**create, "label": "bad\nname"}, {**create, "label": 7},
            {**create, "time": "06:30"}, {**create, "kind": "event"},
            dict(action="create", kind="alarm", time="25:00"),
            dict(action="create", kind="alarm", time="8:15"),
            dict(action="create", kind="alarm", time=False),
        ):
            with self.subTest(data=data), self.assertRaises(ValueError):
                self.manager.apply(data)
        self._restart()
        self.assertEqual(self.manager.snapshot(), [task])
        self.assertEqual(self._create(86400)["remaining_s"], 86400)

    def test_failed_writes_preserve_original_timer_and_ringing_state(self):
        task = self._create(12)
        with patch.object(self.store, "_connect", side_effect=sqlite3.OperationalError()):
            with self.assertRaises(sqlite3.Error):
                self._create(150)
            with self.assertRaises(sqlite3.Error):
                self.manager.handle_utterance("提前两秒")
            with self.assertRaises(sqlite3.Error):
                self.manager.apply(dict(action="cancel", id=task["id"]))
            self.assertEqual(self.manager.snapshot(), [task])
        self._advance(12)
        timer = self.rings.get(timeout=2)
        with patch.object(self.store, "_connect", side_effect=sqlite3.OperationalError()):
            with self.assertRaises(sqlite3.Error):
                self.manager.apply(dict(action="snooze", id=task["id"], seconds=300))
        self.assertFalse(timer.cancel.is_set())
        self.assertEqual(self.manager.snapshot()[0]["status"], "ringing")
        self.manager.finish(timer)

    def test_serialized_voice_and_admin_adjustments_are_kept_after_restart(self):
        task = self._create(60)
        with ThreadPoolExecutor(4) as executor:
            writes = [
                executor.submit(self.manager.apply, dict(action="adjust", id=task["id"], seconds=12))
                if i % 2 else executor.submit(self.manager.handle_utterance, "再加五秒")
                for i in range(10)
            ]
            for completion in writes:
                completion.result(timeout=2)
        self._restart()
        self.assertEqual(self.manager.snapshot()[0]["remaining_s"], 60 + 5 * (12 + 5))

    def test_claim_retries_after_transient_db_error_without_disclosing_label(self):
        task = self._create(1, "虚构的提醒")
        failed = threading.Event()

        def unavailable():
            failed.set()
            raise sqlite3.OperationalError("临时不可用")

        with self.assertLogs("home_agent.local_timer", level="WARNING") as logs:
            with patch.object(self.store, "_connect", side_effect=unavailable):
                self._advance(1)
                self.assertTrue(failed.wait(2))
                self.assertEqual(self.manager.snapshot()[0]["status"], "active")
                self.assertTrue(self.rings.empty())
            self._advance(0)
            self.assertEqual(self.rings.get(timeout=2).id, task["id"])
        self.assertNotIn(task["label"], str(logs.output))

    def test_callback_runs_outside_lock_and_close_cancels_live_audio(self):
        started = threading.Event()

        def on_ring(timer):
            self.rings.put(timer)
            started.set()
            timer.cancel.wait(3)

        self.manager.close()
        self.manager = self._new_manager(on_ring)
        self._create(1)
        self._advance(1)
        self.assertTrue(started.wait(2))
        timer = self.rings.get(timeout=2)
        with ThreadPoolExecutor(1) as executor:
            executor.submit(self.manager.close).result(timeout=1)
        self.assertTrue(timer.cancel.is_set())

    def test_only_one_worker_may_claim_the_same_persisted_timer(self):
        self._create(1)
        other = self._new_manager()
        self._advance(1)
        with other._changed:
            other._changed.notify()
        self.rings.get(timeout=2)
        self.manager.close()
        other.close()
        self.assertTrue(self.rings.empty())
