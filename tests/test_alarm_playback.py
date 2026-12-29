"""Exercise the real wake worker and scheduler with a silent speaker and a local test clock."""
import datetime as dt
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

import numpy as np

from home_agent.alarm_audio import alarm_tone
from home_agent.home_store import HouseholdStore
from home_agent.home_voice_bridge import HomeVoiceBridge
from home_agent.standard_wake import StandardVoiceWake
from test_step2_standard_voice import _FakeJob, _FakePlayer


class AlarmTests(unittest.TestCase):
    def setUp(self):
        path = Path(self.enterContext(tempfile.TemporaryDirectory()))
        flag = path / "wake-enabled"
        flag.touch()
        (path / "wake-names.json").write_text('["麦克"]')
        self.store = HouseholdStore(path / "home.db")
        self.player = _FakePlayer()
        self.clips = []
        self.player.play_pcm = Mock(side_effect=self.record)
        self.bridge = HomeVoiceBridge(path / "offline.sock")
        self.bridge.ask = Mock(return_value=None)
        self.wake = StandardVoiceWake(self.player, None, self.store, self.bridge, flag,
                                      warmup=lambda: None, judge=Mock(return_value="ignore"))
        self.addCleanup(self.wake.close)
        self.wait(lambda: self.wake.prepared)
        self.manager = self.wake.timers
        self.now = time.time()
        self.manager._clock = lambda: self.now

    def record(self, samples, rate, cancel, *, generation, gain=None):
        self.clips.append((len(samples), gain))
        return not cancel.is_set()

    def wait(self, check):
        limit = time.monotonic() + 3
        while not check() and time.monotonic() < limit:
            time.sleep(.005)
        self.assertTrue(check())

    def say(self, text):
        self.assertTrue(self.wake.consume(_FakeJob(speech_end_at=time.monotonic()), text, None))

    def answer(self, text):
        count = len(self.player.spoken)
        self.say(text)
        self.wait(lambda: len(self.player.spoken) > count and self.wake.current is None)
        return self.player.spoken[-1]

    def advance(self, seconds):
        with self.manager._changed:
            self.now += seconds
            self.manager._changed.notify()

    def start(self, label="煮蛋"):
        return self.manager.apply({"action": "create", "kind": "timer", "seconds": 10, "label": label})["id"]

    def receipts(self):
        with self.store._connect() as conn:
            return [dict(r) for r in conn.execute("SELECT * FROM ring_receipts")]

    def test_local_self_check_even_without_a_working_bridge(self):
        self.wake.health_check = Mock(return_value="麦克后台未就绪，请稍后再试。")
        self.assertIn("后台未就绪", self.answer("麦克，你现在正常吗？"))
        self.wake.health_check.assert_called_once()
        self.bridge.ask.assert_not_called()
        self.say("麦克，冰箱现在正常吗？")
        self.wait(lambda: self.bridge.ask.called)

    def test_offline_speaker_and_failed_first_tone_produce_only_minimal_receipts(self):
        self.start("不应出现在日志")
        self.player.ready = False
        self.advance(10)
        self.wait(lambda: not self.manager.active_count())
        self.player.ready = True
        self.player.play_pcm.side_effect = lambda *a, **kw: False
        self.start()
        self.advance(10)
        self.wait(lambda: not self.manager.active_count())
        rows = self.receipts()
        self.assertEqual([x["reason"] for x in rows], ["output", "output"])
        self.assertNotIn("不应出现在日志", str(rows))
        self.assertFalse(self.player.spoken)

    def test_completed_tone_clears_receipt_before_the_next_round(self):
        self.start()
        self.advance(10)
        self.wait(lambda: self.player.spoken)
        self.assertFalse(self.receipts())
        self.say("停")
        self.wait(lambda: not self.manager.active_count())
        self.assertFalse(self.receipts())

    def test_alarms_and_timer_followups_are_local_and_do_not_repeat_side_effects(self):
        self.assertIn("煮蛋", self.answer("麦克，六分钟后提醒我煮蛋"))
        self.assertIn("11分钟", self.answer("再加五分钟"))
        self.assertIn("9分钟", self.answer("提前两分钟"))
        self.assertIn("炖汤", self.answer("炖汤倒计时二十分钟"))
        self.assertIn("多个", self.answer("取消倒计时"))
        self.assertEqual(self.manager.active_count(), 2)
        self.assertIn("已取消", self.answer("把煮蛋的倒计时取消"))
        self.assertEqual([i["label"] for i in self.manager.snapshot()], ["炖汤"])
        self.assertIn("闹钟", self.answer("麦克，设个六点半的闹钟"))
        self.assertEqual([i["kind"] for i in self.manager.snapshot()].count("alarm"), 1)
        self.answer("再说一遍")
        self.assertEqual(self.manager.active_count(), 2)
        self.wake.judge.assert_not_called()
        self.bridge.ask.assert_not_called()
        self.say("麦克，会议还剩多久")
        self.wait(lambda: self.bridge.ask.called)

    def test_volume_is_applied_to_both_tone_and_words_even_during_quiet_hours(self):
        self.assertIn("百分之60", self.answer("麦克，把闹钟音量调到百分之六十"))
        self.assertIn("百分之50", self.answer("再小一点"))
        self.assertEqual(self.store.get_output_settings()["output_volume"], .85)
        self.store.update_output_settings({"output_volume": .2, "notice_chime_enabled": False})
        self.wake.speaker.synth = Mock(return_value=np.ones(320, np.float32))
        with patch("home_agent.alarm_audio.RING_INTERVAL", .015), \
                patch("home_agent.home_store.local_now", return_value=dt.datetime(2026, 12, 29, 23, 15)):
            self.assertTrue(self.store.get_state()["in_quiet_hours"])
            self.start()
            self.advance(10)
            self.wait(lambda: self.manager.active_count() == 0)
        self.assertEqual(self.clips, [(17600, .225), (320, .225), (17600, .36), (320, .36), (17600, .5), (320, .5)])
        self.wake.speaker.synth.assert_called_once()

    def test_three_clear_pulses_and_fixed_volume_when_gradual_off(self):
        for rate in (16000, 44100, 48000):
            tone = alarm_tone(rate)
            self.assertEqual(tone.dtype, np.float32)
            self.assertEqual(tone[0], 0)
            self.assertLess(np.max(np.abs(tone)), .3)
            for offset in (0, .3, .6):
                self.assertGreater(np.max(np.abs(tone[round(offset * rate):round((offset + .2) * rate)])), .1)
            self.assertFalse(tone[round(rate * .9):].any())
        self.store.update_output_settings({"alarm_gradual": False, "alarm_volume": .35})
        self.wake.speaker.synth = Mock(side_effect=RuntimeError("synthetic failure"))
        with patch("home_agent.alarm_audio.RING_INTERVAL", .01), self.assertLogs("home_agent.alarm_audio"):
            self.start()
            self.advance(10)
            self.wait(lambda: not self.manager.active_count())
        self.assertEqual(self.clips, [(17600, .35)] * 3)

    def test_stop_and_snooze_with_or_without_wake_during_the_silent_gap(self):
        task_id = self.start()
        self.advance(10)
        self.wait(lambda: self.player.spoken)
        self.assertIn("5分钟", self.answer("再睡五分钟"))
        item, = self.manager.snapshot()
        self.assertEqual((item["id"], item["remaining_s"], item["status"]), (task_id, 300, "active"))
        self.advance(300)
        self.wait(lambda: len(self.clips) == 2)
        self.assertIn("10分钟", self.answer("麦克，十分钟后再提醒我"))
        self.advance(600)
        self.wait(lambda: len(self.clips) == 3)
        self.say("知道了")
        self.wait(lambda: not self.manager.active_count())
        self.bridge.ask.assert_not_called()

    def test_slow_speech_cannot_delay_or_repeat_the_tones(self):
        release = threading.Event()
        self.addCleanup(release.set)
        self.wake.speaker.synth = Mock(side_effect=lambda *_: release.wait(5))
        with patch("home_agent.alarm_audio.RING_INTERVAL", .01), patch("home_agent.alarm_audio.SPEECH_WAIT", .02):
            self.start()
            self.advance(10)
            self.wait(lambda: self.manager.active_count() == 0)
            self.assertEqual(len(self.clips), 3)
            self.wake.speaker.synth.assert_called_once()

    def test_two_due_tasks_rotate_and_voice_stops_only_the_audible_one(self):
        first = self.start("炖汤")
        second = self.start("煮蛋")
        self.advance(10)
        self.wait(lambda: len(self.player.spoken) >= 2)
        self.assertIn("炖汤", self.player.spoken[0])
        self.assertIn("煮蛋", self.player.spoken[1])
        self.assertEqual(self.wake._ringing.id, second)
        self.say("麦克，关掉闹钟")
        self.wait(lambda: self.manager.active_count() == 1)
        self.assertEqual(self.manager.snapshot()[0]["id"], first)
        self.manager.apply({"action": "cancel", "id": first})
        self.wait(lambda: self.wake._ringing is None)
        self.assertEqual(len(self.clips), 2)

    def test_cancel_during_tone_suppresses_speech_and_next_round(self):
        def interrupt(samples, rate, cancel, **kwargs):
            self.say("停")
            return True

        self.player.play_pcm.side_effect = interrupt
        self.start()
        self.advance(10)
        self.wait(lambda: not self.manager.active_count())
        self.player.play_pcm.assert_called_once()
        self.assertFalse(self.player.spoken)

    def test_guest_or_paused_never_reveals_timer_labels(self):
        self.start("取件")
        self.store.set_guest_mode(True)
        self.assertIn("访客", self.answer("麦克，倒计时还有多久"))
        self.advance(10)
        self.wait(lambda: not self.manager.active_count())
        self.store.set_guest_mode(False)
        self.wake.suspended = lambda: True
        self.start()
        self.advance(10)
        self.wait(lambda: not self.manager.active_count())
        self.assertFalse(self.clips)
        self.assertNotIn("取件", "".join(self.player.spoken))
        self.assertFalse(self.receipts())

    def test_state_checked_again_after_synthesis(self):
        def switch(text, rate, cancelled):
            self.store.set_guest_mode(True)
            return np.ones(320, np.float32)

        self.wake.speaker.synth = switch
        self.start()
        self.advance(10)
        self.wait(lambda: not self.manager.active_count())
        self.assertEqual(self.clips, [(17600, .85 * .45)])
        self.assertFalse(self.player.spoken)
