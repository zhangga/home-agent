"""Automated tests for Step 2: home-voice connector, bridge, streaming TTS, local timers, and StandardVoiceWake."""

from __future__ import annotations

import datetime as dt
import io
import json
import os
import sqlite3
import tempfile
import threading
import time
import unittest
from dataclasses import dataclass, field, replace
from pathlib import Path
from unittest.mock import Mock, patch

import numpy as np

from home_agent.capture_stats import CaptureStats
from home_agent.family_notes import FamilyNotes
from home_agent.home_mcp_setup import setup_mike_instance
from home_agent.home_store import HouseholdStore
from home_agent.home_voice_bridge import HomeVoiceBridge
from home_agent.home_voice_connector import PROTOCOL_VERSION, SessionResetPolicy, VoiceConnectorBridge
from home_agent.local_timer import LocalTimerManager, parse_duration_seconds
from home_agent.playback_controls import playback_command
from home_agent.room_speech import LOCAL_TRANSITIONS
from home_agent.speaker_match import Match
from home_agent.standard_wake import StandardVoiceWake
from home_agent.stream_tts import PipelinedSpeaker, clean_for_speech, split_sentences
from home_agent.wifi_voice import PlaybackError


@dataclass
class _FakeJob:
    observed_at: dt.datetime = field(default_factory=lambda: dt.datetime.now().astimezone())
    duration_s: float = 1.5
    voiced_s: float = 1.2
    speech_start_at: float | None = None
    speech_end_at: float | None = None
    invalidated: threading.Event = field(default_factory=threading.Event)
    in_followup: bool = False

    def cancelled(self) -> bool:
        return self.invalidated.is_set()


class _FakePlayer:
    def __init__(self) -> None:
        self.ready = True
        self.mode = "mac"
        self.generation = 1
        self.first_output_at: float | None = None
        self.spoken: list[str] = []
        self.pcm_chunks: list[int] = []
        self.cues = 0
        self.stopped = 0
        self._lock = threading.Lock()
        self.speak_event = threading.Event()

    def observe(self, _frame) -> None:
        pass

    def stop_playback(self) -> None:
        with self._lock:
            self.stopped += 1

    def acknowledge(self, cancel: threading.Event, *, generation=None) -> bool:
        if cancel.is_set():
            return False
        with self._lock:
            self.cues += 1
        return True

    def speak(self, text: str, cancel: threading.Event, *, generation=None) -> bool:
        if cancel.is_set():
            return False
        with self._lock:
            self.first_output_at = time.monotonic()
            self.spoken.append(text)
            self.speak_event.set()
        return True

    def output_rate(self) -> int:
        return 16000

    def play_pcm(self, samples: np.ndarray, sample_rate: int, cancel: threading.Event, *, generation=None) -> bool:
        if cancel.is_set():
            return False
        with self._lock:
            self.first_output_at = time.monotonic()
            self.pcm_chunks.append(len(samples))
            self.speak_event.set()
        return True


class _FakeGate:
    def revision(self):
        return 1


class _RoomVoiceCase(unittest.TestCase):
    """Exercise the external action, Unix socket, wake worker and player together."""

    def setUp(self, *, prewarm_followups=False):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        config = json.dumps({"instance": "home-voice", "dataDir": temp.name})
        self.enterContext(patch.dict(os.environ, PERSONAL_AGENT_CONNECTOR_CONFIG=config))
        socket = self.root / "room.sock"
        self.events = io.StringIO()
        self.connector = VoiceConnectorBridge(socket, stdout=self.events, decision_poll_interval_s=0.03)
        self.addCleanup(self.connector.stop_socket_server)
        self.request("start")
        self.bridge = HomeVoiceBridge(socket)
        self.bridge.start()
        self.addCleanup(self.bridge.close)
        flag = self.root / "wake-enabled"
        flag.touch()
        (self.root / "wake-names.json").write_text('["麦克"]', encoding="utf-8")
        self.player = _FakePlayer()
        self.wake = StandardVoiceWake(
            self.player, _FakeGate(), HouseholdStore(self.root / "home.db"), self.bridge, flag,
            warmup=lambda: None, prewarm_followups=prewarm_followups,
        )
        self.wake.family_notes = FamilyNotes(self.root)
        self.addCleanup(self.wake.close)
        self.wait_for(lambda: self.bridge.connected and self.wake.prepared)

    def wait_for(self, condition, timeout=2.0):
        end = time.monotonic() + timeout
        while not condition() and time.monotonic() < end:
            time.sleep(0.01)
        self.assertTrue(condition())

    def request(self, operation, **payload):
        result = self.connector.handle_core_request({
            "protocol_version": PROTOCOL_VERSION, "type": "REQUEST", "id": "1",
            "operation": operation, "payload": payload,
        })
        self.assertTrue(result["ok"], result)
        return result["result"]

    def ask(self):
        self.started = time.monotonic()
        self.wake.consume(_FakeJob(speech_end_at=self.started), "麦克，明天天气怎么样？", None)
        self.wait_for(lambda: self.events.getvalue().strip())
        self.mid = json.loads(self.events.getvalue().splitlines()[-1])["message"]["id"]

    def reply(self, text, **fields):
        return self.request("action", name="message.reply", input={
            "message_id": self.mid, "content": {"type": "markdown", "text": text}, **fields,
        })

    def say(self, text, speaker=None):
        self.assertTrue(self.wake.consume(_FakeJob(speech_end_at=time.monotonic()), text, speaker))
        self.wake.checks.submit(lambda: None).result(timeout=1)

    def say_and_wait(self, text):
        count = len(self.player.spoken)
        self.say(text)
        self.wait_for(lambda: len(self.player.spoken) > count and self.wake.current is None)
        return self.player.spoken[-1]


class ColdFollowupStartupTest(_RoomVoiceCase):
    def setUp(self):
        self.weights = self.enterContext(patch("home_agent.followup._weights", side_effect=[
            TimeoutError("do not log model data"), np.eye(4),
        ]))
        self.review = self.enterContext(patch("home_agent.followup._classify_followup"))
        self.logs = self.enterContext(patch("builtins.print"))
        super().setUp(prewarm_followups=True)

    def test_cold_weights_timeout_retries_once_without_triggering_chat(self):
        self.wait_for(lambda: self.wake._warming is not None)
        self.wake._warming.result(timeout=1)
        self.assertEqual(self.weights.call_count, 2)
        self.review.assert_not_called()
        self.assertTrue(self.wake.prepared)
        self.assertEqual(self.wake._warm_until, 0)
        output = str(self.logs.call_args_list)
        self.assertIn("stage=followup_warmup phase=weights result=ready", output)
        self.assertNotIn("do not log model data", output)


class FollowupPrewarmTest(_RoomVoiceCase):
    def setUp(self):
        weights = self.enterContext(patch("home_agent.followup._weights"))
        self.embed = self.enterContext(patch("home_agent.followup._embed"))
        self.chat = self.enterContext(patch("home_agent.followup._ollama", return_value={
            "done": True, "message": {"content": "1"},
        }))
        super().setUp(prewarm_followups=True)
        self.wait_for(lambda: weights.called)

    def test_slow_prewarm_does_not_block_answer_followup_or_stop(self):
        self.say_and_wait("麦克，几点了")
        self.embed.assert_not_called()
        self.chat.assert_not_called()

        entered, release, finished = threading.Event(), threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def slow_prewarm(*args, **kwargs):
            entered.set()
            release.wait(5)
            finished.set()
            return self.chat.return_value

        self.chat.side_effect = slow_prewarm
        self.wake.judge = Mock(return_value="follow")
        self.ask()
        self.assertTrue(entered.wait(1))
        self.reply("明天有雨。")
        self.wait_for(lambda: "明天有雨。" in self.player.spoken and self.wake.current is None)
        self.say("那后天呢？")
        self.wake.judge.assert_called_once_with("明天天气怎么样？", "明天有雨。", "那后天呢？")
        self.wait_for(lambda: "那后天呢" in self.events.getvalue())
        self.say("停")
        self.assertIsNone(self.wake.current)
        self.assertFalse(finished.is_set())
        self.chat.assert_called_once()

    @patch("builtins.print")
    def test_invalid_chat_does_not_report_ready_or_delay_next_warmup(self, logs):
        self.chat.side_effect = [
            {"done": False, "message": {"content": "1"}},
            {"done": True, "message": {"content": "3"}},
            {"done": True, "message": {"content": "0"}},
        ]
        ready = "stage=followup_warmup phase=models result=ready"
        for count, city in enumerate(("上海", "北京"), start=1):
            self.say(f"麦克，{city}天气怎么样？")
            self.wait_for(lambda: self.chat.call_count == count)
            self.wake._warming.result(timeout=1)
            self.assertEqual(self.wake._warm_until, 0)
            self.assertNotIn(ready, str(logs.call_args_list))

        self.say("麦克，明天天气怎么样？")
        self.wait_for(lambda: self.chat.call_count == 3)
        self.wake._warming.result(timeout=1)
        self.assertGreater(self.wake._warm_until, time.monotonic())
        self.assertEqual(str(logs.call_args_list).count(ready), 1)

    def test_failed_prewarm_retries_on_next_question(self):
        self.embed.side_effect = [TimeoutError(), TimeoutError(), None]
        self.ask()
        self.wait_for(lambda: self.embed.called)
        self.wake._warming.result(timeout=1)
        self.assertEqual(self.embed.call_count, 2)
        self.assertEqual(self.wake._warm_until, 0)
        self.reply("明天有雨。")
        self.wait_for(lambda: self.wake.current is None)
        self.assertEqual(self.player.spoken, ["明天有雨。"])
        self.chat.assert_not_called()
        self.say("麦克，上海天气怎么样？")
        self.wait_for(lambda: self.chat.called)
        self.assertEqual(self.embed.call_count, 3)
        self.assertTrue(self.wake.prepared)
        self.assertFalse(self.wake.failed)

    def test_stop_during_embed_skips_chat_and_allows_next_prewarm(self):
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def hold_embed(texts):
            entered.set()
            release.wait(5)
            if self.embed.call_count == 1:
                raise TimeoutError()

        self.embed.side_effect = hold_embed
        self.ask()
        self.assertTrue(entered.wait(1))
        warming = self.wake._warming
        self.say("停")
        release.set()
        warming.result(timeout=1)
        self.embed.assert_called_once()
        self.chat.assert_not_called()
        self.say("麦克，上海天气怎么样？")
        self.wait_for(lambda: self.chat.called)
        self.assertEqual(self.embed.call_count, 2)

    def test_successful_prewarm_skips_nearby_turns_then_repeats_after_idle(self):
        self.ask()
        self.wait_for(lambda: self.chat.called)
        self.wake._warming.result(timeout=1)
        self.assertGreater(self.wake._warm_until, time.monotonic())
        self.say("麦克，上海天气怎么样？")
        self.wait_for(lambda: self.wake.current and self.wake.current.stream)
        self.wake._warming.result(timeout=1)
        self.embed.assert_called_once()
        self.chat.assert_called_once()

        with self.wake.lock:
            self.wake._warm_until = 0
        self.say("麦克，北京天气怎么样？")
        self.wait_for(lambda: self.chat.call_count == 2)
        self.wake._warming.result(timeout=1)
        self.assertEqual(self.embed.call_count, 2)


class SpokenTransitionTest(_RoomVoiceCase):
    def test_health_probe_reconnects_an_idle_unresponsive_bridge(self):
        self.assertTrue(self.bridge.probe())
        generation = self.bridge.playback_session()[0]
        with patch.object(self.bridge, "_send", return_value=True):
            self.assertFalse(self.bridge.probe(timeout=.1))
        self.assertTrue(self.bridge.recover())
        self.wait_for(lambda: self.bridge.connected and self.bridge.playback_session()[0] > generation, timeout=4)
        self.assertTrue(self.bridge.probe())
        self.assertFalse(self.bridge.recover())

    def test_announcement_send_delay_does_not_disable_wake_or_confirm_failed_audio(self):
        with patch.object(self.player, "speak", side_effect=[PlaybackError("send_late"), True]), \
                patch("builtins.print") as output:
            self.wake.enqueue_announcement("第一条测试", ignore_quiet_hours=True)
            self.wake.enqueue_announcement("第二条测试", ignore_quiet_hours=True)
            self.wait_for(lambda: output.call_count >= 2 or self.wake.failed)
            self.assertTrue(self.wake.prepared)
            self.assertFalse(self.wake.failed)
            logs = [str(call.args[0]) for call in output.call_args_list]
            self.assertIn("stage=announcement reason=send_late", logs[0])
            self.assertIn("stage=announcement result=played", logs[1])
            self.assertNotIn("测试", "".join(logs))

    def test_volume_control_uses_the_same_output_settings_without_model_or_followup_judge(self):
        self.wake.judge = Mock(return_value="ignore")
        store = self.wake.store
        store.update_output_settings({"night_whisper_enabled": False})
        for phrase, target in (("麦克，声音小一点", .75), ("再小一点", .65), ("把音量调大", .75),
                               ("大声点", .85), ("音量调到 60%。", .6),
                               ("把音量调到百分之二十五", .25), ("小声一点", .2), ("音量调到一百", 1),
                               ("声音大一点", 1), ("恢复默认音量", .85), ("现在音量是多少？", .85)):
            with self.subTest(phrase=phrase):
                self.assertIn(f"百分之{round(target * 100)}", self.say_and_wait(phrase))
                self.assertEqual(store.output_gain(), target)
        self.assertIn("二十", self.say_and_wait("音量调到5%"))
        self.assertEqual(store.output_gain(), .85)
        self.assertFalse(self.events.getvalue())
        self.wake.judge.assert_not_called()
        self.say("麦克，把电视音量调到百分之六十")
        self.wait_for(lambda: "电视音量" in self.events.getvalue())
        self.assertEqual(store.output_gain(), .85)

    def test_repeat_replays_only_the_completed_answer_including_late_segments(self):
        self.wake.judge = Mock(return_value="ignore")
        self.ask()
        self.reply("我查查。", interim=True)
        self.reply("明天晴。")
        self.wait_for(lambda: self.wake.last_final_reply)
        self.reply("少云。")
        self.wait_for(lambda: self.wake.last_final_reply and self.wake.last_final_reply.text == "明天晴。少云。")
        expiry = self.wake.last_final_reply.expires
        self.assertEqual(self.say_and_wait("刚才没听清，再说一遍"), "明天晴。少云。")
        self.say_and_wait("小声一点")
        self.assertEqual(self.say_and_wait("麦克"), "我在。")
        self.assertEqual(self.say_and_wait("重复一下"), "明天晴。少云。")
        self.assertEqual(self.wake.last_final_reply.expires, expiry)
        self.assertEqual(len(self.events.getvalue().splitlines()), 1)
        self.wake.judge.assert_not_called()
        self.assertNotIn("明天晴", json.dumps(self.wake.snapshot(False), ensure_ascii=False))

    def test_failed_late_segment_invalidates_partial_replay(self):
        self.ask()
        self.reply("有两件事情。")
        self.wait_for(lambda: self.wake.last_final_reply)
        with patch.object(self.player, "speak", return_value=False) as failed:
            self.reply("第二件没有播完。")
            self.wait_for(lambda: failed.called and self.wake._announcement is None)
        self.assertIn("没有", self.say_and_wait("麦克，再说一遍"))
        self.assertEqual(len(self.events.getvalue().splitlines()), 1)

    def test_repeat_is_local_and_does_not_execute_an_action_twice_or_replay_notices(self):
        self.assertIn("没有", self.say_and_wait("麦克，再说一遍"))
        confirmation = self.say_and_wait("麦克，5分钟后提醒我关火")
        self.assertEqual(self.wake.timers.active_count(), 1)
        self.assertTrue(self.wake.announce("test", "今天有美术课。", ignore_quiet_hours=True))
        self.assertEqual(self.say_and_wait("麦克，再说一遍"), confirmation)
        self.assertEqual(self.wake.timers.active_count(), 1)
        self.assertFalse(self.events.getvalue())

    def test_repeat_expires_and_cannot_cross_guest_toggle_device_reset_or_notes_write(self):
        store = HouseholdStore(self.wake.store.db_path)
        for change in ("guest", "guest_toggle", "device", "reset", "notes", "expired", "unavailable"):
            with self.subTest(change=change):
                self.say_and_wait("麦克，几点了")
                self.assertIsNotNone(self.wake.last_final_reply)
                if change == "guest":
                    store.set_guest_mode(True)
                elif change == "guest_toggle":
                    store.set_guest_mode(True)
                    store.set_guest_mode(False)
                elif change == "device":
                    self.player.generation += 1
                elif change == "reset":
                    self.wake.reset()
                elif change == "notes":
                    with FamilyNotes(self.root).mutation():
                        pass
                elif change == "expired":
                    with patch("home_agent.standard_wake.REPLAY_SECONDS", .01):
                        self.say_and_wait("麦克，几点了")
                        time.sleep(.02)
                elif change == "unavailable":
                    self.enterContext(patch.object(self.wake.store, "replay_scope", side_effect=sqlite3.OperationalError()))
                self.assertIn("没有", self.say_and_wait("麦克，没听清"))
                self.assertIsNone(self.wake.last_final_reply)
                store.set_guest_mode(False)
        self.assertFalse(self.events.getvalue())

    def test_stopped_or_failed_answer_is_not_repeatable(self):
        self.ask()
        self.reply("稍等。", interim=True)
        self.wait_for(lambda: self.player.spoken)
        self.say("停")
        self.assertIn("没有", self.say_and_wait("麦克，再说一遍"))
        with patch.object(self.player, "speak", return_value=False):
            self.say("麦克，几点了")
            self.wait_for(lambda: self.wake.current is None)
        self.assertIn("没有", self.say_and_wait("麦克，再说一遍"))

    def test_family_withdrawal_invalidates_replay_and_never_persists_the_answer(self):
        from family_ov_fixture import FamilyOV

        ov = FamilyOV(self, self.root)
        note = {"category": "general", "title": "车库", "content": "车库的备用钥匙挂在壁橱里。"}
        note_id, = ov.notes.save([note], added_by="家人", source="weixin")
        self.ask()
        self.reply(note["content"])
        self.wait_for(lambda: self.wake.last_final_reply)
        self.assertEqual(self.say_and_wait("麦克，再说一遍"), note["content"])
        current = ov.notes.get(note_id)
        self.assertTrue(ov.notes.delete(note_id, revision=current["revision"]))
        self.assertIn("没有", self.say_and_wait("麦克，再说一遍"))
        self.assertEqual(len(self.events.getvalue().splitlines()), 1)
        with self.wake.store._connect() as conn:
            self.assertNotIn(note["content"], "".join(conn.iterdump()))

    def test_collected_pickup_is_not_replayed_even_if_another_arrives(self):
        from home_agent.household_intake import HouseholdIntake

        intake = HouseholdIntake(self.wake.store)
        entry = dict(kind="pickup", station="北门", code="A-03-0012")
        args = dict(action="save", confirmed=True, entries=[entry])
        row, = intake.intake(args)["entries"]
        self.ask()
        self.reply("北门取件码 A-03-0012。")
        self.wait_for(lambda: self.wake.last_final_reply)
        self.assertIn("A，零、三，零、零、一、二", self.wake.last_final_reply.text)
        intake.pickups(dict(action="collect", pickup_ids=[row["pickup_id"]]))
        intake.intake(dict(args, entries=[dict(entry, code="9955")]))
        self.assertIn("没有", self.say_and_wait("麦克，再说一遍"))
        self.assertNotIn("0012", self.events.getvalue())
        self.assertNotIn("零、零、一、二", self.events.getvalue())

    def test_replay_privacy_is_checked_again_after_audio_synthesis(self):
        self.ask()
        self.reply("这是临时测试的回答。")
        self.wait_for(lambda: self.wake.last_final_reply)

        def synth(text, rate, cancelled):
            self.wake.store.set_guest_mode(True)
            return np.full(320, .4, dtype=np.float32)

        self.wake.speaker.synth = synth
        self.say("麦克，再说一遍")
        self.wait_for(lambda: self.wake.current is None)
        self.assertEqual(self.player.spoken, ["这是临时测试的回答。"])
        self.assertFalse(self.player.pcm_chunks)

    def test_replay_expires_during_synthesis(self):
        self.say_and_wait("麦克，几点了")

        def synth(text, rate, cancelled):
            with self.wake.lock:
                self.wake.last_final_reply = replace(self.wake.last_final_reply, expires=0)
            return np.full(320, .4, dtype=np.float32)

        self.wake.speaker.synth = synth
        self.say("麦克，再说一遍")
        self.wait_for(lambda: self.wake.current is None and self.wake.last_final_reply is None)
        self.assertFalse(self.player.pcm_chunks)

    def test_concurrent_family_write_does_not_block_voice_or_allow_replay(self):
        with FamilyNotes(self.root).mutation():
            self.assertTrue(self.say_and_wait("麦克，几点了"))
            self.assertIsNone(self.wake.last_final_reply)
        self.assertIn("没有", self.say_and_wait("麦克，再说一遍"))
        self.say_and_wait("麦克，几点了")
        self.assertIsNotNone(self.wake.last_final_reply)

    def test_replay_inside_a_reply_waits_for_success_instead_of_interrupting(self):
        started, finish = threading.Event(), threading.Event()
        original = self.player.speak

        def slow(text, cancel, **kwargs):
            started.set()
            finish.wait(1)
            return original(text, cancel, **kwargs)

        self.player.speak = slow
        self.ask()
        self.reply("明天有小雨。")
        self.assertTrue(started.wait(1))
        self.say("再说一遍")
        finish.set()
        self.wait_for(lambda: len(self.player.spoken) == 2)
        self.assertEqual(self.player.spoken, ["明天有小雨。"] * 2)
        self.assertEqual(len(self.events.getvalue().splitlines()), 1)

    def test_stop_during_chime_never_speaks_or_confirms_the_message(self):
        def interrupt(samples, rate, cancel, **kwargs):
            self.wake.interrupt_announcement()
            return True

        with patch.object(self.player, "play_pcm", side_effect=interrupt):
            self.assertIsNone(self.wake.announce("room", "测试传话。", ignore_quiet_hours=True))
        self.assertFalse(self.player.spoken)
        self.assertEqual(self.player.stopped, 1)

    def test_chime_plays_once_before_body_and_rechecks_guest_mode_before_speaking(self):
        self.wake.store.set_state_value("quiet_hours_start", "07:00")
        order = []
        with patch.object(self.player, "play_pcm", side_effect=lambda *a, **kw: order.append("chime") or True), \
                patch.object(self.player, "speak", side_effect=lambda text, *a, **kw: order.append(text) or True):
            self.assertEqual(self.wake.announce("room", "这是第一句话。这是第二句话。"), "room")
            self.assertEqual(order, ["chime", "这是第一句话。", "这是第二句话。"])
            self.wake.store.update_output_settings({"notice_chime_enabled": False})
            self.assertEqual(self.wake.announce("room", "不用提示音。"), "room")
            self.assertEqual(order[3:], ["不用提示音。"])
        self.wake.store.update_output_settings({"notice_chime_enabled": True})
        with patch.object(self.player, "play_pcm", side_effect=lambda *a, **kw: self.wake.store.set_guest_mode(True)):
            self.assertIsNone(self.wake.announce("room", "不能播的内容"))
        self.assertFalse(self.player.spoken)
        self.assertIsNone(self.wake.announce("room", "访客模式下不播"))
        self.assertFalse(self.wake.enqueue_announcement("访客模式下不播", ignore_quiet_hours=True))
        self.assertFalse(self.player.pcm_chunks)

    def test_name_only_answers_locally_then_takes_a_new_question_without_judging(self):
        self.wake.judge = Mock(return_value="ignore")
        self.wake.on_ambient = Mock()
        self.wake.stats = CaptureStats()
        self.wake.store.upsert_member("mom", "小岚", role="parent", voice_id="C")
        self.say("迈克同学！")
        self.wait_for(lambda: self.player.spoken and self.wake.snapshot(False)["state"] == "waiting")
        self.assertEqual(self.player.spoken, ["我在。"])
        self.assertEqual(self.player.cues, 0)
        self.assertEqual(self.wake.recent_turns(), [])
        self.assertEqual(self.wake.stats.snapshot()["wakes"], 0)
        self.say("我在。")  # Speaker echo
        self.say("嗯。")
        self.assertFalse(self.events.getvalue())
        self.say("明天会下雨吗？", "C")
        self.wait_for(lambda: self.events.getvalue().strip())
        event, = self.events.getvalue().splitlines()
        message = json.loads(event)
        self.assertIn("明天会下雨吗？", message["content"]["text"])
        self.assertIn("小岚(家长)", message["content"]["text"])
        self.assertEqual(self.player.cues, 1)
        self.assertEqual(self.wake.stats.snapshot()["wakes"], 1)
        self.wake.judge.assert_not_called()
        self.wake.on_ambient.assert_not_called()
        self.mid = message["message"]["id"]
        self.reply("明天有小雨。")
        self.wait_for(lambda: self.wake.snapshot(False)["state"] == "waiting")
        self.assertEqual(self.player.spoken, ["我在。", "明天有小雨。"])
        self.assertEqual([turn["text"] for turn in self.wake.recent_turns()], ["明天会下雨吗？"])

    def test_question_interrupts_wake_ack_and_takes_local_fast_path(self):
        speak = self.player.speak
        interrupted = threading.Event()

        def block_ack(text, cancel, **kwargs):
            if text != "我在。":
                return speak(text, cancel, **kwargs)
            self.player.speak_event.set()
            if cancel.wait(2):
                interrupted.set()
            return False

        self.player.speak = block_ack
        self.say("麦克")
        self.assertTrue(self.player.speak_event.wait(1))
        self.say("现在几点了？")
        self.assertTrue(interrupted.wait(1))
        self.wait_for(lambda: self.wake.recent_turns())
        self.assertEqual([turn["text"] for turn in self.wake.recent_turns()], ["现在几点了？"])
        self.assertEqual(len(self.player.spoken), 1)
        self.assertIn("点", self.player.spoken[0])
        self.assertFalse(self.events.getvalue())

    def test_name_only_interrupts_old_answer_and_stop_closes_wait(self):
        self.ask()
        self.wake.consume(_FakeJob(speech_end_at=time.monotonic() - 9), "麦克", None)
        self.assertEqual(self.wake.snapshot(False)["state"], "thinking")
        self.say("麦克")
        self.wait_for(lambda: self.player.spoken and self.wake.snapshot(False)["state"] == "waiting")
        # Local acknowledgement can finish before cancel crosses the Unix socket.
        self.wait_for(lambda: self.mid in self.connector._cancelled_ids)
        self.assertTrue(self.reply("迟到的答案。")["dropped"])
        self.say("停")
        self.assertEqual(self.wake.snapshot(False)["state"], "ready")
        now = time.monotonic() + 1
        self.assertFalse(self.wake.consume(_FakeJob(speech_start_at=now, speech_end_at=now + 1),
                                           "明天要带伞吗？", None))
        self.assertEqual(self.player.spoken, ["我在。"])
        self.assertEqual(len(self.events.getvalue().splitlines()), 1)

    def test_late_reply_cannot_play_while_remote_cancel_is_in_flight(self):
        self.ask()
        entered, release = threading.Event(), threading.Event()
        handle = self.connector._handle_client_line

        def hold_cancel(conn, line):
            if json.loads(line).get("type") == "cancel":
                entered.set()
                release.wait(3)
            handle(conn, line)

        with patch.object(self.connector, "_handle_client_line", side_effect=hold_cancel):
            try:
                self.say("麦克")
                self.assertTrue(entered.wait(2))
                self.assertNotIn(self.mid, self.bridge._turns)
                self.assertFalse(self.reply("迟到的答案。").get("dropped"))
                self.wait_for(lambda: self.wake.snapshot(False)["state"] == "waiting")
            finally:
                release.set()
        self.assertTrue(self.bridge.probe())  # read through the reply and cancel frames
        self.assertEqual(self.player.spoken, ["我在。"])

    def test_new_question_can_repeat_previous_answer_but_not_delayed_ack_echo(self):
        self.ask()
        self.reply("明天有雨。")
        self.wait_for(lambda: self.wake.recent_turns())
        self.say("麦克")
        self.wait_for(lambda: "我在。" in self.player.spoken and self.wake.snapshot(False)["state"] == "waiting")
        with self.wake.lock:
            self.wake.echo = None  # Expired while waiting for ASR.
        self.say("我在。")
        self.say("明天有雨？")
        self.wait_for(lambda: len(self.events.getvalue().splitlines()) == 2)
        self.assertIn("明天有雨？", json.loads(self.events.getvalue().splitlines()[-1])["content"]["text"])

    def test_unavailable_or_stale_name_does_not_arm_or_play(self):
        self.player.ready = False
        self.say("麦克")
        self.player.ready = True
        self.assertEqual(self.wake.snapshot(False)["state"], "ready")
        self.wake.consume(_FakeJob(speech_end_at=time.monotonic() - 9), "麦克", None)
        self.assertEqual(self.wake.snapshot(False)["state"], "ready")
        self.assertFalse(self.wake.consume(_FakeJob(), "明天要带伞吗？", None))
        self.assertEqual(self.player.spoken, [])
        self.assertFalse(self.events.getvalue())

    def test_overlapping_wake_echo_with_one_asr_substitution_does_not_restart(self):
        self.ask()
        self.reply("麦克播报测试。")
        self.wait_for(lambda: self.wake.recent_turns())
        until = self.wake._followup_until
        self.wake.consume(_FakeJob(), "麦克播放测试。", None)
        self.assertEqual(self.wake._followup_until, until)
        self.assertIsNone(self.wake.current)
        self.wake.consume(_FakeJob(), "麦克，帮我查天气。", None)
        self.wait_for(lambda: len(self.events.getvalue().splitlines()) == 2)
        self.assertEqual(self.wake.current.request.question, "帮我查天气。")

    def test_unrelated_side_speech_preserves_thinking_tail_and_window(self):
        self.wake.judge = Mock(return_value="ignore")
        self.wake.on_ambient = Mock()
        self.ask()
        self.say("你把桌上的杯子递给我。")
        self.wake.judge.assert_called_once_with("明天天气怎么样？", "", "你把桌上的杯子递给我。")
        self.reply("明天有雨。")
        self.wait_for(lambda: self.wake.recent_turns())
        until = self.wake._followup_until
        self.say("你明天记得锁门。")
        self.wake.judge.assert_called_with("明天天气怎么样？", "明天有雨。", "你明天记得锁门。")
        self.assertEqual(self.wake._followup_until, until)
        self.assertEqual(len(self.events.getvalue().splitlines()), 1)
        self.reply("出门带伞。")
        self.wait_for(lambda: "出门带伞。" in self.player.spoken)
        self.assertEqual(self.player.stopped, 0)
        self.wake.on_ambient.assert_not_called()
        self.wake.judge.return_value = "follow"
        self.say("那后天呢？", "C")
        self.wait_for(lambda: len(self.events.getvalue().splitlines()) == 2)
        self.assertIn("那后天呢", self.events.getvalue())
        self.assertNotIn("锁门", self.events.getvalue())
        self.assertNotIn("杯子", self.events.getvalue())

    def test_short_confirmation_passes_filler_filter_when_assistant_asks_question(self):
        self.wake.judge = Mock(return_value="follow")
        self.ask()
        self.reply("今天晴。")
        self.wait_for(lambda: self.wake.recent_turns())
        self.say("好的")
        self.wake.judge.assert_not_called()
        self.wake.consume(_FakeJob(speech_end_at=time.monotonic()), "麦克，帮我把车里空调打开。", None)
        self.wait_for(lambda: len(self.events.getvalue().splitlines()) == 2)
        self.mid = json.loads(self.events.getvalue().splitlines()[-1])["message"]["id"]
        prompt = "确认要按当前设定温度 19°C 打开理想 i6 前排空调吗？确认请回复「确认」，不想操作请说「取消」。"
        self.reply(prompt)
        self.wait_for(lambda: len(self.wake.recent_turns()) >= 2)
        self.say("好的")
        self.wake.judge.assert_called_once_with("帮我把车里空调打开。", prompt.replace("°C", "度"), "好的")
        self.wait_for(lambda: len(self.events.getvalue().splitlines()) == 3)
        self.assertIn("好的", self.events.getvalue().splitlines()[-1])

    def test_followup_waits_for_playback_and_preserves_speaker(self):
        release = threading.Event()
        self.addCleanup(release.set)
        speak = self.player.speak

        def blocking_speak(*args, **kwargs):
            return speak(*args, **kwargs) and release.wait(2)

        self.player.speak = blocking_speak
        self.wake.judge = Mock(return_value="follow")
        self.ask()
        self.reply("明天有雨。")
        self.assertTrue(self.player.speak_event.wait(1))
        self.say("明天有雨。")  # Echo
        self.say("嗯")
        self.wake.judge.assert_not_called()
        self.say("那适合带孩子去公园吗？", "C")
        self.wake.judge.return_value = "ignore"
        self.say("快去吃饭。")
        self.reply("记得带伞。")
        self.wait_for(lambda: not self.wake.current.stream._queue.empty())
        self.assertEqual(self.player.stopped, 0)
        self.assertEqual(len(self.events.getvalue().splitlines()), 1)
        release.set()
        self.wait_for(lambda: len(self.events.getvalue().splitlines()) == 2)
        self.assertIn("那适合带孩子去公园吗", self.events.getvalue())
        self.assertEqual(self.player.spoken, ["明天有雨。", "记得带伞。"])
        self.assertEqual(self.wake.current.speaker_id, "C")

    def test_judge_failure_expired_window_and_stale_audio_do_not_take_over(self):
        self.wake.judge = Mock(side_effect=[TimeoutError(), "unknown", "follow"])
        self.ask()
        self.reply("明天有雨。")
        self.wait_for(lambda: self.wake.recent_turns())
        until = self.wake._followup_until
        self.say("你吃完了吗")
        self.say("现在要出门吗")
        self.assertEqual(until, self.wake._followup_until)
        with self.wake.lock:
            job = _FakeJob()
            self.wake.consume(job, "那上海呢", None)
            job.invalidated.set()
        self.wake.checks.submit(lambda: None).result(timeout=1)
        self.assertEqual(self.wake.judge.call_count, 2)
        self.assertEqual(self.wake.snapshot(False)["state"], "waiting")
        self.wake.judge.side_effect = self.expire_during_check
        self.say("那后天呢")
        self.assertEqual(self.wake.snapshot(False)["state"], "ready")
        self.assertEqual(len(self.events.getvalue().splitlines()), 1)
        self.assertEqual(self.player.stopped, 0)

    def expire_during_check(self, *args):
        with self.wake.lock:
            self.wake._followup_until = time.monotonic() - 1
        return "follow"

    def test_correction_supersedes_pending_followup(self):
        self.wake.judge = Mock(side_effect=["follow", "correct"])
        self.ask()
        self.say("那后天呢？")
        self.say("不对，我问的是上海。")
        self.wait_for(lambda: len(self.events.getvalue().splitlines()) == 2)
        self.assertTrue(self.reply("迟到的答案。")["dropped"])
        self.assertIn("我问的是上海", self.events.getvalue())
        self.assertNotIn("后天", self.events.getvalue())
        self.assertEqual(self.player.spoken, [])

    def test_correction_during_tail_stops_playback_and_supersedes_old_window(self):
        self.ask()
        self.reply("明天有雨。")
        self.wait_for(lambda: self.wake.recent_turns())
        playing, interrupted = threading.Event(), threading.Event()

        def blocking_tail(text, cancel, **kwargs):
            playing.set()
            if cancel.wait(1.5):
                interrupted.set()
            return False

        self.player.speak = blocking_tail
        self.reply("下午可能有雷阵雨。")
        self.assertTrue(playing.wait(1))
        self.wake.judge = Mock(side_effect=["ignore", "correct"])
        self.say("你先去拿东西。")
        self.assertFalse(interrupted.is_set())
        self.say("不对，我问的是后天。")
        self.assertTrue(interrupted.wait(1))
        self.wake.judge.assert_called_with("明天天气怎么样？", "明天有雨。下午可能有雷阵雨。", "不对，我问的是后天。")
        self.wait_for(lambda: len(self.events.getvalue().splitlines()) == 2)
        self.assertEqual(self.wake.current.request.question, "不对，我问的是后天。")
        self.assertEqual(self.wake._followup_until, 0)

    def test_stop_drops_queued_followup_before_first_reply(self):
        self.wake.judge = Mock(return_value="follow")
        self.ask()
        self.say("那后天呢？")
        turn_id = self.wake.current.stream.turn_id
        self.wake.consume(_FakeJob(), "停", None)
        self.wait_for(lambda: turn_id in self.connector._cancelled_ids)
        self.assertTrue(self.reply("天气不错。")["dropped"])
        self.assertIsNone(self.wake.current)
        self.assertEqual(len(self.events.getvalue().splitlines()), 1)
        self.assertEqual(self.player.spoken, [])

    def test_stop_and_new_wake_win_over_slow_decision(self):
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def slow(*args):
            entered.set()
            release.wait(2)
            return "correct"

        self.wake.judge = slow
        self.ask()
        self.wake.consume(_FakeJob(), "我问的是上海。", None)
        self.assertTrue(entered.wait(1))
        self.wake.consume(_FakeJob(), "停", None)
        self.assertIsNone(self.wake.current)
        self.wake.consume(_FakeJob(), "麦克，车钥匙在哪儿？", None)
        self.wait_for(lambda: len(self.events.getvalue().splitlines()) == 2)
        release.set()
        self.wake.checks.submit(lambda: None).result(timeout=1)
        self.assertEqual(self.wake.current.request.question, "车钥匙在哪儿？")
        self.assertNotIn("上海", self.events.getvalue())

    def test_local_after_silence_suppresses_stock_interim_but_keeps_answer(self):
        # Stock SuperAgent 0.6 records the flag before invoking the action,
        # but forwards only the idempotency key to external connectors.
        db = sqlite3.connect(self.root / "superagent.sqlite3")
        self.addCleanup(db.close)
        db.executescript("""
            CREATE TABLE outbox (id INTEGER, connector TEXT, action TEXT, idempotency_key TEXT);
            CREATE TABLE cognition_journal (dedupe_key TEXT, detail_json TEXT);
            INSERT INTO outbox VALUES (1, 'home-voice', 'message.reply', 'first'),
                                      (2, 'home-voice', 'message.reply', 'answer');
            INSERT INTO cognition_journal VALUES ('outbox:1', '{"interim":true}'), ('outbox:2', '{}');
        """)
        self.ask()
        self.assertTrue(self.player.speak_event.wait(2.5))
        self.assertGreaterEqual(self.player.first_output_at - self.started, 1.49)
        self.assertLess(self.player.first_output_at - self.started, 2.1)
        self.assertIn(self.player.spoken[0], LOCAL_TRANSITIONS)
        self.assertEqual(self.wake.snapshot(False)["state"], "thinking")
        self.assertEqual(self.wake.recent_turns(), [])
        self.reply("我来查查。", idempotency_key="first")
        self.reply("我查到了，明天晴。", idempotency_key="answer")
        self.wait_for(lambda: self.wake.recent_turns())
        self.assertEqual(self.player.spoken[1:], ["我查到了，明天晴。"])
        self.assertEqual(self.wake.snapshot(False)["state"], "waiting")

    def test_early_model_transition_wins_and_does_not_open_followup(self):
        self.ask()
        self.reply("我先看一下天气。", interim=True)
        self.assertTrue(self.player.speak_event.wait(1.0))
        self.wait_for(lambda: self.wake.snapshot(False)["state"] == "thinking")
        self.reply("还在查询。", interim=True)
        self.player.speak_event.clear()
        self.assertFalse(self.player.speak_event.wait(1.6))
        self.reply("明天晴。", interim=False)
        self.wait_for(lambda: self.wake.recent_turns())
        self.assertEqual(self.player.spoken, ["我先看一下天气。", "明天晴。"])

    def test_fast_answer_and_multipart_tail_skip_only_explicit_interims(self):
        self.ask()
        # No journal here. Never discard a real answer based on text alone.
        self.reply("好，我看看。", idempotency_key="unknown")
        self.wait_for(lambda: self.wake.recent_turns())
        self.reply("等一下。", interim=True)
        self.reply("明天晴。")
        self.wait_for(lambda: len(self.player.spoken) >= 2)
        self.assertEqual(self.player.spoken, ["好，我看看。", "明天晴。"])
        self.assertFalse((self.root / "superagent.sqlite3").exists())

    @patch("home_agent.standard_wake.LOCAL_TRANSITION_DELAY", 0.05)
    def test_answer_received_during_local_audio_plays_next_without_overlap(self):
        release = threading.Event()
        speak = self.player.speak

        def blocking_speak(text, *args, **kwargs):
            ok = speak(text, *args, **kwargs)
            if text in LOCAL_TRANSITIONS:
                release.wait(2.0)
            return ok

        self.player.speak = blocking_speak
        self.addCleanup(release.set)
        self.ask()
        self.assertTrue(self.player.speak_event.wait(1.0))
        self.request("action", name="message.send", input={
            "chat_id": "room", "interim": True, "content": {"text": "我查一下。"},
        })
        self.reply("明天多云。")
        self.assertEqual(len(self.player.spoken), 1)
        release.set()
        self.wait_for(lambda: self.wake.recent_turns())
        self.assertEqual(self.player.spoken[1:], ["明天多云。"])

    @patch("home_agent.standard_wake.LOCAL_TRANSITION_DELAY", 0.15)
    def test_stop_before_transition_prevents_both_outputs(self):
        self.ask()
        self.wake.consume(_FakeJob(), "停", None)
        self.assertFalse(self.player.speak_event.wait(0.25))
        self.assertTrue(self.reply("迟到的答案。")["dropped"])
        self.assertEqual(self.player.spoken, [])

    @patch("home_agent.standard_wake.LOCAL_TRANSITION_DELAY", 0.05)
    def test_stop_during_transition_cancels_queued_answer(self):
        playing = threading.Event()
        stopped = threading.Event()

        def speak(text, cancel, **kwargs):
            self.player.spoken.append(text)
            playing.set()
            if cancel.wait(1.0):
                stopped.set()
            return False

        self.player.speak = speak
        self.ask()
        self.assertTrue(playing.wait(1.0))
        self.reply("明天晴。")
        self.wake.consume(_FakeJob(), "停", None)
        self.assertTrue(stopped.wait(1.0))
        self.assertIn(self.player.spoken[0], LOCAL_TRANSITIONS)
        self.assertEqual(len(self.player.spoken), 1)
        self.assertEqual(self.wake.recent_turns()[0]["status"], "已停止播报")

    @patch("home_agent.standard_wake.LOCAL_TRANSITION_DELAY", 0.05)
    def test_late_interims_do_not_extend_the_answer_deadline(self):
        self.wake.engine.timeout_s = 0.35
        self.ask()
        self.assertTrue(self.player.speak_event.wait(1.0))
        self.reply("我先看看。", interim=True)
        self.reply("稍等。", interim=True)
        self.wait_for(lambda: self.wake.recent_turns(), timeout=1.0)
        self.assertEqual(self.player.spoken[1:], ["这次思考超时了，请再问一次吧。"])
        self.assertEqual(self.wake.recent_turns()[0]["status"], "问答超时")

    @patch("home_agent.standard_wake.LOCAL_TRANSITION_DELAY", 0.05)
    def test_failed_transition_still_plays_final_answer(self):
        speak = self.player.speak
        attempted = threading.Event()

        def fail_transition(text, *args, **kwargs):
            if text in LOCAL_TRANSITIONS:
                attempted.set()
                raise OSError()
            return speak(text, *args, **kwargs)

        self.player.speak = fail_transition
        self.ask()
        self.assertTrue(attempted.wait(1.0))
        self.reply("明天多云。")
        self.wait_for(lambda: self.wake.recent_turns())
        self.assertEqual(self.player.spoken, ["明天多云。"])

    @patch("home_agent.standard_wake.LOCAL_TRANSITION_DELAY", 0.05)
    def test_followup_stay_silent_closes_cleanly_without_local_transition_or_timeout(self):
        db = sqlite3.connect(self.root / "superagent.sqlite3")
        self.addCleanup(db.close)
        db.executescript("""
            CREATE TABLE decisions (
                connector_instance TEXT NOT NULL,
                event_id TEXT NOT NULL,
                seq INTEGER NOT NULL,
                scope_key TEXT NOT NULL,
                outcome TEXT NOT NULL,
                decided_at_ms INTEGER NOT NULL,
                covered_by TEXT,
                PRIMARY KEY (connector_instance, event_id)
            );
        """)
        self.ask()
        self.reply("明天有雨。")
        self.wait_for(lambda: self.wake.recent_turns())
        self.assertEqual(self.player.cues, 1)

        # Follow-up keeps the cue, never injects stock local "我想想", and closes
        # silently as soon as SuperAgent records stay_silent.
        self.wake.judge = Mock(return_value="follow")
        self.player.speak_event.clear()
        self.say("旁白误触发测试。")
        self.wait_for(lambda: len(self.events.getvalue().splitlines()) == 2)
        self.assertEqual(self.player.cues, 2)
        self.assertFalse(self.player.speak_event.wait(0.18))
        self.assertEqual(self.player.spoken, ["明天有雨。"])

        follow_ev = json.loads(self.events.getvalue().splitlines()[-1])
        db.execute(
            "INSERT INTO decisions VALUES ('home-voice', ?, 2, 'room', 'silent', 1000, NULL)",
            (follow_ev["id"],),
        )
        db.commit()
        self.wait_for(lambda: len(self.wake.recent_turns()) == 2)
        self.assertEqual(self.wake.recent_turns()[0]["status"], "无关话语，已静默")
        self.assertEqual(self.wake.snapshot(False)["state"], "ready")
        self.assertEqual(self.player.spoken, ["明天有雨。"])

    @patch("home_agent.standard_wake.LOCAL_TRANSITION_DELAY", 0.05)
    def test_followup_keeps_model_interim_without_local_filler(self):
        self.ask()
        self.reply("明天有雨。")
        self.wait_for(lambda: self.wake.recent_turns())

        self.wake.judge = Mock(return_value="follow")
        self.player.speak_event.clear()
        self.say("那后天呢？")
        self.wait_for(lambda: len(self.events.getvalue().splitlines()) == 2)
        follow_mid = json.loads(self.events.getvalue().splitlines()[-1])["message"]["id"]
        # Exceeds LOCAL_TRANSITION_DELAY without stock filler.
        self.assertFalse(self.player.speak_event.wait(0.15))
        self.assertEqual(self.player.spoken, ["明天有雨。"])

        # Model's own meaningful interim still plays before final answer.
        self.request("action", name="message.reply", input={
            "message_id": follow_mid, "interim": True, "content": {"type": "markdown", "text": "好，我查一下后天天气。"},
        })
        self.assertTrue(self.player.speak_event.wait(1.0))
        self.request("action", name="message.reply", input={
            "message_id": follow_mid, "content": {"type": "markdown", "text": "后天晴天。"},
        })
        self.wait_for(lambda: len(self.wake.recent_turns()) == 2)
        self.assertEqual(self.player.spoken, ["明天有雨。", "好，我查一下后天天气。", "后天晴天。"])

    def test_fuzzy_echo_during_overlap_is_dropped_but_post_playback_followup_works(self):
        release = threading.Event()
        self.addCleanup(release.set)
        speak = self.player.speak

        def blocking_speak(*args, **kwargs):
            return speak(*args, **kwargs) and release.wait(2)

        self.player.speak = blocking_speak
        self.wake.judge = Mock(return_value="follow")
        self.ask()
        self.reply("今天晴但挺冷，想玩点新鲜的就来场冬日寻宝，看看谁先找到松果和红叶。")
        self.assertTrue(self.player.speak_event.wait(1))

        # Recaptured speaker echo with ASR substitutions during playback must be dropped.
        self.say("想来点新鲜的，就来长东苑学道，看看谁先找到三宝。")
        self.wake.judge.assert_not_called()
        release.set()
        self.wait_for(lambda: self.wake.recent_turns())
        self.assertEqual(len(self.events.getvalue().splitlines()), 1)

        # After playback + echo tail ends, a real follow-up sharing topic words still passes.
        later = time.monotonic() + 1.0
        self.assertTrue(self.wake.consume(
            _FakeJob(speech_start_at=later, speech_end_at=later + 0.8),
            "冬日寻宝怎么玩？",
            None,
        ))
        self.wake.checks.submit(lambda: None).result(timeout=1)
        self.wake.judge.assert_called_once()
        self.wait_for(lambda: len(self.events.getvalue().splitlines()) == 2)
        self.assertIn("冬日寻宝怎么玩", self.events.getvalue())


class Step2StandardVoiceTest(unittest.TestCase):
    def test_only_unambiguous_playback_requests_are_local(self):
        for phrase in ("复述一下", "请再重复一遍。", "复述一遍", "再读一遍"):
            self.assertEqual(playback_command(phrase).action, "repeat")
        self.assertEqual(playback_command("再小声点").value, -1)
        for phrase in ("让孩子小声一点", "声音大一点会吵到她吗", "音量调到-55%", "音量调到六十再播歌",
                       "把电视音量调到60%", "再说一遍今天的课表", "用英语重复一下", "复述一下这句话", "明天的天气"):
            self.assertIsNone(playback_command(phrase), phrase)

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_clean_for_speech_and_pipelined_tts(self) -> None:
        md = "## 周末安排\n- **周六**：去[公园](https://example.com)玩。\n- `代码` 不念符号！\n第三句很简短，也要正常播报。"
        cleaned = clean_for_speech(md)
        self.assertNotIn("**", cleaned)
        self.assertNotIn("https://", cleaned)
        self.assertNotIn("##", cleaned)
        sentences = split_sentences(md)
        self.assertGreaterEqual(len(sentences), 2)

        player = _FakePlayer()
        synth_calls: list[str] = []

        def synth(sentence: str, rate: int, cancelled) -> np.ndarray:
            synth_calls.append(sentence)
            return np.full(rate // 10, 0.2, dtype=np.float32)

        speaker = PipelinedSpeaker(player, synth=synth)
        ok = speaker.speak_text("第一句先播出来。第二句后台提前合成。第三句紧接着出声。", threading.Event())
        self.assertTrue(ok)
        self.assertEqual(len(synth_calls), 3)
        self.assertEqual(len(player.pcm_chunks), 3)

    def test_local_timer_parse_set_query_cancel_and_fire(self) -> None:
        self.assertEqual(parse_duration_seconds("八分钟"), (480, ""))
        self.assertEqual(parse_duration_seconds("半小时"), (1800, ""))
        self.assertEqual(parse_duration_seconds("一刻钟"), (900, ""))
        self.assertEqual(parse_duration_seconds("一分半"), (90, ""))

        fired: list[str] = []
        done = threading.Event()

        def on_fire(msg: str) -> None:
            fired.append(msg)
            done.set()

        mgr = LocalTimerManager(on_fire=on_fire)
        try:
            r1 = mgr.handle_utterance("倒计时10分钟")
            self.assertIn("10分钟", r1)
            q = mgr.handle_utterance("倒计时还有多久")
            self.assertIn("还剩", q)
            c = mgr.handle_utterance("取消倒计时")
            self.assertIn("已取消", c)
            self.assertEqual(mgr.active_count(), 0)

            r2 = mgr.handle_utterance("1秒后叫我关火")
            self.assertIn("关火", r2)
            self.assertTrue(done.wait(timeout=3.0))
            self.assertIn("关火", fired[0])
        finally:
            mgr.close()

    def test_connector_and_bridge_interim_plus_final_and_cancel(self) -> None:
        sock_path = self.root / "voice.sock"
        core_out = io.StringIO()
        connector = VoiceConnectorBridge(sock_path, stdout=core_out)
        bridge = HomeVoiceBridge(sock_path)
        announced: list[str] = []
        bridge.on_announce = announced.append

        try:
            spec_res = connector.handle_core_request({
                "protocol_version": PROTOCOL_VERSION, "type": "REQUEST", "id": "1", "operation": "spec", "payload": {}
            })
            self.assertTrue(spec_res["ok"])
            self.assertTrue(spec_res["result"]["manifest"]["actions"]["message.reply"]["interim"])

            check_res = connector.handle_core_request({
                "protocol_version": PROTOCOL_VERSION, "type": "REQUEST", "id": "2", "operation": "check", "payload": {}
            })
            self.assertTrue(check_res["ok"])
            self.assertEqual(check_res["result"]["owner"]["id"], "room")

            start_res = connector.handle_core_request({
                "protocol_version": PROTOCOL_VERSION, "type": "REQUEST", "id": "3", "operation": "start", "payload": {}
            })
            self.assertTrue(start_res["ok"])

            bridge.start()
            deadline = time.monotonic() + 3.0
            while not bridge.connected and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(bridge.connected)

            # Submit question from voice bridge
            turn = bridge.ask("周末天气怎么样", speaker_id="dad", speaker_name="小舟", speaker_role="parent")
            self.assertIsNotNone(turn)
            self.assertTrue(turn.accepted.wait(timeout=2.0))

            # Verify connector emitted SuperAgent EVENT with speaker metadata
            emitted = [json.loads(line) for line in core_out.getvalue().splitlines() if line.strip()]
            self.assertEqual(emitted[-1]["kind"], "message.created")
            self.assertIn("小舟(家长)", emitted[-1]["content"]["text"])

            # 1) Interim spoken transition arrives
            r_interim = connector.handle_core_request({
                "protocol_version": PROTOCOL_VERSION, "type": "REQUEST", "id": "4", "operation": "action",
                "payload": {
                    "name": "message.reply",
                    "input": {"message_id": turn.turn_id, "content": {"type": "markdown", "text": "好，我查下周末天气。"}},
                },
            })
            self.assertTrue(r_interim["ok"])
            self.assertEqual(turn.next_reply(timeout=2.0), "好，我查下周末天气。")

            # 2) Final answer arrives on the SAME turn_id!
            r_final = connector.handle_core_request({
                "protocol_version": PROTOCOL_VERSION, "type": "REQUEST", "id": "5", "operation": "action",
                "payload": {
                    "name": "message.reply",
                    "input": {"message_id": turn.turn_id, "content": {"type": "markdown", "text": "周六晴天，适合去公园。"}},
                },
            })
            self.assertTrue(r_final["ok"])
            self.assertEqual(turn.next_reply(timeout=2.0), "周六晴天，适合去公园。")

            # 3) Cancel drops subsequent late replies
            bridge.cancel(turn.turn_id)
            time.sleep(0.05)
            r_late = connector.handle_core_request({
                "protocol_version": PROTOCOL_VERSION, "type": "REQUEST", "id": "6", "operation": "action",
                "payload": {
                    "name": "message.reply",
                    "input": {"message_id": turn.turn_id, "content": {"type": "markdown", "text": "迟到回复"}},
                },
            })
            self.assertTrue(r_late["result"].get("dropped"))

            # 4) Proactive room announcement via message.send
            connector.handle_core_request({
                "protocol_version": PROTOCOL_VERSION, "type": "REQUEST", "id": "7", "operation": "action",
                "payload": {
                    "name": "message.send",
                    "input": {"chat_id": "room", "content": {"type": "markdown", "text": "提醒：九点取快递"}},
                },
            })
            deadline = time.monotonic() + 2.0
            while not announced and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertEqual(announced, ["提醒：九点取快递"])
        finally:
            bridge.close()
            connector.stop_socket_server()

    def test_standard_wake_interim_followup_unrecognized_and_relay_cancel(self) -> None:
        store = HouseholdStore(self.root / "household.db")
        store.upsert_member("dad", "小舟", role="parent", aliases=["爸爸"], instance_id="alice", voice_id="B")
        store.upsert_member("mom", "小岚", role="parent", aliases=["妈妈"], instance_id="bob", voice_id="C")

        sock_path = self.root / "wake.sock"
        core_out = io.StringIO()
        connector = VoiceConnectorBridge(sock_path, stdout=core_out)
        connector.handle_core_request({"protocol_version": PROTOCOL_VERSION, "type": "REQUEST", "id": "1", "operation": "check", "payload": {}})
        connector.handle_core_request({"protocol_version": PROTOCOL_VERSION, "type": "REQUEST", "id": "2", "operation": "start", "payload": {}})

        bridge = HomeVoiceBridge(sock_path)
        bridge.start()
        player = _FakePlayer()
        wake_flag = self.root / "wake-enabled"
        wake_flag.touch()
        (self.root / "wake-names.json").write_text(json.dumps(["麦克"]), encoding="utf-8")

        stats = CaptureStats()
        wake = StandardVoiceWake(player, _FakeGate(), store, bridge, wake_flag, warmup=lambda: None,
                                 stats=stats, judge=Mock(return_value="follow"))
        try:
            deadline = time.monotonic() + 3.0
            while (not bridge.connected or not wake.prepared) and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(bridge.connected and wake.prepared)

            # 1) Unrecognized speaker (speaker=None) asks a question -> NOT rejected!
            job1 = _FakeJob()
            handled = wake.consume(
                job1, "麦克，车钥匙在哪儿？", speaker=None,
                match=Match(None, 0.36, 0.04, "low_score"),
            )
            self.assertTrue(handled)

            deadline = time.monotonic() + 2.0
            events = []
            while time.monotonic() < deadline:
                events = [json.loads(x) for x in core_out.getvalue().splitlines() if x.strip()]
                if events:
                    break
                time.sleep(0.02)
            self.assertEqual(len(events), 1)
            msg_id_1 = events[0]["message"]["id"]
            self.assertIn("家人(成人)", events[0]["content"]["text"])

            # Send interim + final replies for msg_id_1
            connector.handle_core_request({
                "protocol_version": PROTOCOL_VERSION, "type": "REQUEST", "id": "10", "operation": "action",
                "payload": {"name": "message.reply", "input": {"message_id": msg_id_1, "content": {"type": "markdown", "text": "好，我查一下。"}}},
            })
            deadline = time.monotonic() + 2.0
            while len(player.spoken) < 1 and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertEqual(player.spoken[0], "好，我查一下。")

            connector.handle_core_request({
                "protocol_version": PROTOCOL_VERSION, "type": "REQUEST", "id": "11", "operation": "action",
                "payload": {"name": "message.reply", "input": {"message_id": msg_id_1, "content": {"type": "markdown", "text": "在玄关第二个抽屉。"}}},
            })
            deadline = time.monotonic() + 2.0
            while len(player.spoken) < 2 and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertEqual(player.spoken[1], "在玄关第二个抽屉。")

            # 2) Multi-person follow-up within 12s window WITHOUT repeating wake word! (Mom "C" follows up)
            job2 = _FakeJob(speech_start_at=time.monotonic() + 1.0, speech_end_at=time.monotonic() + 2.0)
            self.assertTrue(wake.consume(
                job2, "那备用电池呢？", speaker="C",
                match=Match("C", 0.78, 0.21, "matched"),
            ))
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                events = [json.loads(x) for x in core_out.getvalue().splitlines() if x.strip()]
                if len(events) >= 2:
                    break
                time.sleep(0.02)
            self.assertEqual(len(events), 2)
            self.assertIn("小岚(家长)", events[1]["content"]["text"])
            self.assertIn("备用电池", events[1]["content"]["text"])

            # 3) Pending 5s relay quick-cancel without wake word
            store.create_relay(
                sender_id="dad", sender_name="小舟",
                recipient_id="mom", recipient_name="小岚",
                message="今晚不用做饭了", delay_seconds=5.0,
            )
            job3 = _FakeJob(speech_start_at=time.monotonic() + 5.0, speech_end_at=time.monotonic() + 5.5)
            self.assertTrue(wake.consume(
                job3, "取消", speaker="B",
                match=Match("B", 0.81, 0.25, "matched"),
            ))
            self.assertEqual(store.list_recent_relays(limit=1)[0]["status"], "cancelled")

            deadline = time.monotonic() + 2.0
            while len(wake.recent_turns()) < 2 and time.monotonic() < deadline:
                time.sleep(0.02)
            turns = wake.recent_turns()
            self.assertTrue(any(t.get("speaker") == "家人" and "车钥匙" in (t.get("text") or "") for t in turns))
            self.assertTrue(any(t.get("speaker") == "小岚" and "备用电池" in (t.get("text") or "") for t in turns))
            snap = stats.snapshot()
            self.assertEqual(snap["processed"], 3)
            self.assertEqual(snap["wakes"], 3)
            self.assertEqual(snap["identified"], 2)
            self.assertEqual(snap["unidentified"], 1)
            self.assertEqual(snap["reasons"], {"low_score": 1})
        finally:
            wake.close()
            bridge.close()
            connector.stop_socket_server()

    def test_setup_mike_instance_preserves_existing_agents(self) -> None:
        ovsa_dir = self.root / "ovsa"
        ovsa_dir.mkdir()
        (ovsa_dir / "config.json").write_text(json.dumps({
            "agents": [{"id": "alice", "port": 3738}, {"id": "bob", "port": 3739}],
            "defaultInstance": "alice",
            "env": {},
            "version": 1,
        }), encoding="utf-8")
        repo = Path(__file__).resolve().parents[1]
        family = ovsa_dir / "family.conf"
        family.write_text('{"url":"http://127.0.0.1:1933","account":"house","user":"family"}', encoding="utf-8")
        info = setup_mike_instance(
            ovsa_dir=ovsa_dir,
            ov_config=family,
            db_path=self.root / "household.db",
            socket_path=self.root / "home-voice.sock",
            repo_root=repo,
            runtime="agy",
            model="example-fast-low",
        )
        self.assertEqual(info["port"], 3740)
        cfg = json.loads((ovsa_dir / "config.json").read_text(encoding="utf-8"))
        ids = [a["id"] for a in cfg["agents"]]
        self.assertEqual(ids, ["alice", "bob", "homeagent"])
        mike_cfg = cfg["agents"][2]
        self.assertEqual(mike_cfg["primaryRuntime"], "agy")
        self.assertEqual(mike_cfg["model"], "agy:example-fast-low")
        self.assertEqual(mike_cfg["channel"], "home-voice")
        self.assertEqual(mike_cfg["ovConfig"], str(family))
        self.assertEqual(mike_cfg["externalConnectors"][0]["id"], "home-voice")
        self.assertTrue((ovsa_dir / "workspaces" / "homeagent" / ".agents" / "mcp_config.json").is_file())
        self.assertTrue((ovsa_dir / "souls" / "homeagent.md").is_file())

    def test_session_auto_reset_daily_idle_and_silent(self) -> None:
        tz = dt.timezone(dt.timedelta(hours=8))
        clock = {"dt": dt.datetime(2026, 12, 27, 22, 0, 0, tzinfo=tz), "mono": 1000.0}
        sock_path = self.root / "reset-daily.sock"
        core_out = io.StringIO()
        policy = SessionResetPolicy(
            enabled=True,
            reset_hour=4,
            daily_idle_s=180.0,
            idle_reset_s=1800.0,
            max_turns=20,
            max_tokens=80_000,
            startup_grace_s=0.0,
            check_interval_s=3600.0,
        )
        connector = VoiceConnectorBridge(
            sock_path,
            stdout=core_out,
            reset_policy=policy,
            now_fn=lambda: clock["dt"],
            monotonic_fn=lambda: clock["mono"],
        )
        bridge = HomeVoiceBridge(sock_path)
        announced: list[str] = []
        bridge.on_announce = announced.append
        try:
            connector.handle_core_request({"protocol_version": PROTOCOL_VERSION, "type": "REQUEST", "id": "1", "operation": "check", "payload": {}})
            connector.handle_core_request({"protocol_version": PROTOCOL_VERSION, "type": "REQUEST", "id": "2", "operation": "start", "payload": {}})
            bridge.start()
            deadline = time.monotonic() + 3.0
            while not bridge.connected and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(bridge.connected)

            # 1) One real voice turn at 22:00
            turn = bridge.ask("明天天气怎么样", speaker_name="小舟", speaker_role="parent")
            self.assertIsNotNone(turn)
            self.assertTrue(turn.accepted.wait(timeout=2.0))
            connector.handle_core_request({
                "protocol_version": PROTOCOL_VERSION, "type": "REQUEST", "id": "3", "operation": "action",
                "payload": {"name": "message.reply", "input": {"message_id": turn.turn_id, "content": {"type": "markdown", "text": "明天晴天。"}}},
            })
            self.assertEqual(turn.next_reply(timeout=2.0), "明天晴天。")
            turn.close()

            # 2) At 01:00 next morning (still same logical session day before 04:00) -> no reset
            clock["dt"] = dt.datetime(2026, 12, 28, 1, 0, 0, tzinfo=tz)
            clock["mono"] += 3 * 3600.0
            self.assertIsNone(connector.maybe_auto_reset())

            # 3) At 04:05 while a turn is active -> must NOT interrupt
            clock["dt"] = dt.datetime(2026, 12, 28, 4, 5, 0, tzinfo=tz)
            clock["mono"] += 3 * 3600.0 + 300.0
            active_turn = bridge.ask("现在几点", speaker_name="小舟", speaker_role="parent")
            self.assertIsNotNone(active_turn)
            self.assertTrue(active_turn.accepted.wait(timeout=2.0))
            self.assertIsNone(connector.maybe_auto_reset())
            active_turn.close()

            # 4) After active turn expires and idle >= 180s -> daily silent /new fires
            clock["dt"] = dt.datetime(2026, 12, 28, 4, 10, 0, tzinfo=tz)
            clock["mono"] += 300.0
            reason = connector.maybe_auto_reset()
            self.assertEqual(reason, "daily")

            events = [json.loads(line) for line in core_out.getvalue().splitlines() if line.strip()]
            reset_ev = events[-1]
            self.assertEqual(reset_ev["content"]["text"], "/new")
            self.assertEqual(reset_ev["actor"]["id"], "room")
            reset_mid = reset_ev["message"]["id"]
            self.assertTrue(reset_mid.startswith("sys-reset-"))

            # Core acknowledges /new via message.reply -> MUST be silent (no speaker announce!)
            ack = connector.handle_core_request({
                "protocol_version": PROTOCOL_VERSION, "type": "REQUEST", "id": "4", "operation": "action",
                "payload": {"name": "message.reply", "input": {"message_id": reset_mid, "content": {"type": "markdown", "text": "已开启新会话：thread-abc123"}}},
            })
            self.assertTrue(ack["ok"])
            self.assertTrue(ack["result"].get("silent"))
            time.sleep(0.05)
            self.assertEqual(announced, [])

            snap = connector.session_snapshot()
            self.assertEqual(snap["turns_since_reset"], 0)
            self.assertEqual(snap["last_reset_reason"], "daily")
            self.assertEqual(snap["last_thread_id"], "thread-abc123")
            self.assertEqual(snap["reset_count"], 1)
            self.assertTrue(connector.state_path.is_file())

            # 5) Same day later & next day with 0 turns -> no redundant empty resets
            clock["dt"] = dt.datetime(2026, 12, 28, 4, 20, 0, tzinfo=tz)
            clock["mono"] += 600.0
            self.assertIsNone(connector.maybe_auto_reset())

            clock["dt"] = dt.datetime(2026, 12, 29, 4, 10, 0, tzinfo=tz)
            clock["mono"] += 86400.0
            self.assertIsNone(connector.maybe_auto_reset())
            self.assertEqual(connector.session_snapshot()["session_day"], "2026-12-29")
        finally:
            bridge.close()
            connector.stop_socket_server()

    def test_session_auto_reset_tokens_turns_cooldown_and_manual_wake(self) -> None:
        tz = dt.timezone(dt.timedelta(hours=8))
        clock = {"dt": dt.datetime(2026, 12, 27, 14, 0, 0, tzinfo=tz), "mono": 5000.0}
        telemetry = {"active_turns": 0, "epoch": 1, "input_tokens": 92_000, "session_turns": 15}
        sock_path = self.root / "reset-tokens.sock"
        core_out = io.StringIO()
        policy = SessionResetPolicy(
            enabled=True,
            reset_hour=4,
            daily_idle_s=180.0,
            idle_reset_s=1800.0,
            max_turns=20,
            max_tokens=80_000,
            hard_max_turns=40,
            hard_max_tokens=150_000,
            startup_grace_s=0.0,
            check_interval_s=3600.0,
            retry_cooldown_s=300.0,
        )
        connector = VoiceConnectorBridge(
            sock_path,
            stdout=core_out,
            reset_policy=policy,
            activity_probe=lambda: dict(telemetry),
            now_fn=lambda: clock["dt"],
            monotonic_fn=lambda: clock["mono"],
        )
        bridge = HomeVoiceBridge(sock_path)
        store = HouseholdStore(self.root / "household-reset.db")
        player = _FakePlayer()
        wake_flag = self.root / "wake-reset-enabled"
        wake_flag.touch()
        (self.root / "wake-names.json").write_text(json.dumps(["麦克"]), encoding="utf-8")
        stats = CaptureStats()
        wake = StandardVoiceWake(player, _FakeGate(), store, bridge, wake_flag, warmup=lambda: None, stats=stats)

        try:
            connector.handle_core_request({"protocol_version": PROTOCOL_VERSION, "type": "REQUEST", "id": "1", "operation": "check", "payload": {}})
            connector.handle_core_request({"protocol_version": PROTOCOL_VERSION, "type": "REQUEST", "id": "2", "operation": "start", "payload": {}})
            bridge.start()
            deadline = time.monotonic() + 3.0
            while (not bridge.connected or not wake.prepared) and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(bridge.connected and wake.prepared)

            # 1) Active turn on Core telemetry blocks auto-reset even after 35 min idle
            clock["mono"] += 2100.0
            telemetry["active_turns"] = 1
            self.assertIsNone(connector.maybe_auto_reset())

            # 2) Once Core idle + >= 30 min idle + 92k tokens >= 80k -> triggers idle_tokens
            telemetry["active_turns"] = 0
            self.assertEqual(connector.maybe_auto_reset(), "idle_tokens")
            ev1 = [json.loads(x) for x in core_out.getvalue().splitlines() if x.strip()][-1]
            mid1 = ev1["message"]["id"]

            # Simulate Core failure -> cooldown prevents immediate retry spam
            connector.handle_core_request({
                "protocol_version": PROTOCOL_VERSION, "type": "REQUEST", "id": "3", "operation": "action",
                "payload": {"name": "message.reply", "input": {"message_id": mid1, "content": {"type": "markdown", "text": "命令执行失败：忙"}}},
            })
            self.assertIsNone(connector.maybe_auto_reset())

            # After cooldown + hard token ceiling (160k >= 150k) -> hard_tokens triggers after 3m idle
            clock["mono"] += 305.0
            telemetry["input_tokens"] = 160_000
            self.assertEqual(connector.maybe_auto_reset(), "hard_tokens")
            ev2 = [json.loads(x) for x in core_out.getvalue().splitlines() if x.strip()][-1]
            connector.handle_core_request({
                "protocol_version": PROTOCOL_VERSION, "type": "REQUEST", "id": "4", "operation": "action",
                "payload": {"name": "message.reply", "input": {"message_id": ev2["message"]["id"], "content": {"type": "markdown", "text": "已开启新会话：thread-hard-2"}}},
            })
            self.assertEqual(connector.session_snapshot()["last_reset_reason"], "hard_tokens")
            self.assertEqual(connector.session_snapshot()["current_epoch"], 2)

            # 3) Manual reset via StandardVoiceWake -> bridge -> connector -> Core -> silent confirmation
            result_box: dict = {}

            def run_manual():
                result_box["res"] = wake.reset_agent_session("manual")

            t = threading.Thread(target=run_manual)
            t.start()
            deadline = time.monotonic() + 2.0
            manual_ev = None
            while time.monotonic() < deadline:
                evs = [json.loads(x) for x in core_out.getvalue().splitlines() if x.strip()]
                if len(evs) >= 3:
                    manual_ev = evs[-1]
                    break
                time.sleep(0.02)
            self.assertIsNotNone(manual_ev)
            self.assertEqual(manual_ev["content"]["text"], "/new")
            connector.handle_core_request({
                "protocol_version": PROTOCOL_VERSION, "type": "REQUEST", "id": "5", "operation": "action",
                "payload": {"name": "message.reply", "input": {"message_id": manual_ev["message"]["id"], "content": {"type": "markdown", "text": "已开启新会话：thread-manual-3"}}},
            })
            t.join(timeout=3.0)
            self.assertTrue(result_box["res"]["ok"])
            self.assertEqual(result_box["res"]["thread_id"], "thread-manual-3")
            self.assertEqual(player.spoken, [])
            self.assertEqual(wake.history[0]["status"], "已静默重置麦克会话")

            # 4) Runtime auto-reset switch: defaults ON, toggling OFF blocks auto-reset & persists across restart
            self.assertTrue(connector.session_snapshot()["auto_reset"]["enabled"])
            off_res = wake.set_agent_auto_reset(False)
            self.assertTrue(off_res["ok"])
            self.assertFalse(off_res["enabled"])
            self.assertFalse(connector.session_snapshot()["auto_reset"]["enabled"])

            # Even with high tokens + long idle, auto-reset must stay silent when switched OFF
            telemetry["input_tokens"] = 180_000
            clock["mono"] += 3600.0
            self.assertIsNone(connector.maybe_auto_reset())

            # Persisted state restores auto_reset_enabled=False on fresh connector boot
            reloaded = VoiceConnectorBridge(
                self.root / "reset-tokens-reloaded.sock",
                state_path=connector.state_path,
                reset_policy=SessionResetPolicy(enabled=True, startup_grace_s=0.0, check_interval_s=3600.0),
                activity_probe=lambda: dict(telemetry),
                now_fn=lambda: clock["dt"],
                monotonic_fn=lambda: clock["mono"],
            )
            self.assertFalse(reloaded.session_snapshot()["auto_reset"]["enabled"])

            # Toggling back ON immediately re-enables auto-reset
            on_res = wake.set_agent_auto_reset(True)
            self.assertTrue(on_res["ok"])
            self.assertTrue(on_res["enabled"])
            self.assertEqual(connector.maybe_auto_reset(), "hard_tokens")
        finally:
            wake.close()
            bridge.close()
            connector.stop_socket_server()


if __name__ == "__main__":
    unittest.main()
