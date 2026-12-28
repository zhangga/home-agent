"""WeChat -> shared family store -> living-room playback (no live devices)."""

from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from home_agent.home_delivery import HouseholdDispatcher, play_next_room_relay
from home_agent.home_mcp import HomeMcpService
from home_agent.home_store import HouseholdStore, parse_iso
from home_agent.home_voice_bridge import HomeVoiceBridge
from home_agent.standard_wake import StandardVoiceWake
from home_agent.stream_tts import PipelinedSpeaker


class RoomPlayer:
    ready = True
    generation = 1
    mode = "array"

    def __init__(self):
        self.spoken = []
        self.started = threading.Event()
        self.finish = threading.Event()

    def speak(self, text, cancel, *, generation):
        self.spoken.append(text)
        self.started.set()
        return self.finish.wait(3) and not cancel.is_set()

    def stop_playback(self):
        self.finish.set()


class RoomRelayTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db = self.root / "family.db"
        self.sender = HouseholdStore(self.db)
        self.sender.upsert_member("dad", "爸爸", role="parent", instance_id="alice")
        self.sender.set_state_value("quiet_hours_start", "00:00")
        self.sender.set_state_value("quiet_hours_end", "00:00")
        self.room = HouseholdStore(self.db)

    def send(self, wait_s=0, message="开饭啦！"):
        mcp = HomeMcpService(
            self.sender, HouseholdDispatcher(self.sender, ovsa_dir=self.root, weather_fetcher=None),
            actor="alice", source="weixin", room_wait_s=wait_s,
        )
        response = mcp.call_tool("send_family_message", {
            "recipient": "客厅", "message": message,
        })
        return json.loads(response.split("\n", 1)[1])

    def start_room(self):
        flag = self.root / "wake-enabled"
        flag.touch()
        self.player = RoomPlayer()
        self.wake = StandardVoiceWake(
            self.player, None, self.room, HomeVoiceBridge(self.root / "voice.sock"),
            flag, warmup=lambda: None,
        )
        self.addCleanup(self.wake.close)

    def wait_for_status(self, expected):
        deadline = time.monotonic() + 3
        while True:
            relay = self.sender.list_recent_relays()[0]
            if relay["status"] == expected or time.monotonic() > deadline:
                self.assertEqual(relay["status"], expected)
                return relay
            time.sleep(0.01)

    def test_no_speaker_ack_no_delivery_claim(self):
        result = self.send()
        self.assertEqual(result["status"], "queued_room")
        self.assertIn("等待", result["detail"])
        self.assertEqual(self.room.list_recent_relays()[0]["status"], "queued_room")

    def test_room_worker_reports_success_only_after_speaking(self):
        self.send()
        self.start_room()
        self.assertTrue(self.player.started.wait(2))
        self.assertEqual(self.player.spoken, ["爸爸说：开饭啦！"])
        self.assertEqual(self.sender.list_recent_relays()[0]["status"], "playing_room")
        self.player.finish.set()
        self.wait_for_status("played_room")

    def test_guest_mode_enabled_while_queued_prevents_playback(self):
        self.send()
        self.sender.set_guest_mode(True)
        self.start_room()
        self.player.finish.set()
        self.assertIn("访客", self.wait_for_status("failed")["detail"])
        self.assertEqual(self.player.spoken, [])

    def test_quiet_hours_are_checked_again_before_playback(self):
        self.sender.set_state_value("quiet_hours_start", "22:00")
        self.sender.set_state_value("quiet_hours_end", "07:00")
        start = datetime(2026, 12, 28, 21, 59, 55, tzinfo=timezone(timedelta(hours=8)))
        self.sender.create_relay(
            sender_id="dad", sender_name="爸爸", recipient_id="room", recipient_name="客厅",
            message="睡觉啦", channel="room", delay_seconds=0, now=start,
        )
        dispatcher = HouseholdDispatcher(self.sender, ovsa_dir=self.root, weather_fetcher=None)
        dispatcher.tick(start)
        self.assertEqual(self.room.list_recent_relays()[0]["status"], "queued_room")
        spoken = []
        play_next_room_relay(self.room, spoken.append, now=start + timedelta(seconds=5))
        self.assertIn("免打扰", self.sender.list_recent_relays()[0]["detail"])
        self.assertEqual(spoken, [])

    def test_unavailable_output_returns_failure_to_weixin(self):
        self.start_room()
        self.player.ready = False
        result = self.send(wait_s=3)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(self.player.spoken, [])

    def test_offline_room_never_reads_stale_messages_on_restart(self):
        relay = self.send()
        later = parse_iso(relay["updated_at"]) + timedelta(minutes=2)
        spoken = []
        play_next_room_relay(self.room, spoken.append, now=later)
        self.assertEqual(spoken, [])
        self.assertIn("超时", self.sender.list_recent_relays()[0]["detail"])

    def test_stopped_room_relay_is_not_replayed(self):
        self.send()
        self.start_room()
        self.assertTrue(self.player.started.wait(2))
        self.wake.interrupt_announcement()
        self.wait_for_status("failed")
        play_next_room_relay(self.room, self.player.spoken.append)
        self.assertEqual(self.player.spoken, ["爸爸说：开饭啦！"])

    def test_weixin_gets_playback_result_for_this_message(self):
        self.start_room()
        self.player.finish.set()
        result = self.send(wait_s=3)
        self.assertEqual(result["status"], "played_room")
        self.assertIn("播放完成", result["detail"])
        self.assertEqual(self.player.spoken, ["爸爸说：开饭啦！"])

    def test_mac_test_output_is_identified_in_playback_receipt(self):
        self.start_room()
        self.player.mode = "mac"
        self.player.finish.set()
        result = self.send(wait_s=3)
        self.assertIn("Mac", result["detail"])
        self.assertNotIn("客厅音箱播放完成", result["detail"])

    def test_partial_multisentence_audio_is_not_a_success(self):
        class PcmPlayer:
            def output_rate(self):
                return 16000

            def play_pcm(self, samples, sample_rate, cancel, *, generation):
                return True

        speaker = PipelinedSpeaker(
            PcmPlayer(), synth=lambda text, rate, cancelled: None if "第二句" in text else [0.5],
        )
        self.assertFalse(speaker.speak_text("这是第一句话。这是第二句话。", threading.Event()))

    def test_link_alone_cannot_be_confirmed_by_reading_only_the_sender(self):
        self.start_room()
        self.player.finish.set()
        result = self.send(wait_s=3, message="https://example.org/")
        self.assertEqual(result["status"], "failed")
        self.assertIn("正文", result["detail"])
        self.assertEqual(self.player.spoken, [])

    def test_transcript_without_punctuation_fits_the_synthesizer(self):
        self.start_room()
        self.player.finish.set()
        message = "回家记得带钥匙" * 40
        result = self.send(wait_s=3, message=message)
        self.assertEqual(result["status"], "played_room")
        self.assertEqual("".join(self.player.spoken), "爸爸说：" + message)
        self.assertLessEqual(max(map(len, self.player.spoken)), 240)

    def test_other_dispatcher_cannot_confirm_a_timed_out_notice_as_consumed(self):
        (self.root / "data" / "alice").mkdir(parents=True)
        first = HouseholdDispatcher(self.sender, ovsa_dir=self.root, weather_fetcher=None)
        second = HouseholdDispatcher(self.room, ovsa_dir=self.root, weather_fetcher=None)
        relay = self.sender.create_relay(
            sender_id="family", sender_name="家人", recipient_id="dad", recipient_name="爸爸",
            message="电话响了", delay_seconds=0,
        )
        start = parse_iso(relay["send_after"])
        first.tick(start)
        later = start + timedelta(seconds=26)
        observed = []
        unlink = Path.unlink

        def on_delete(path, **kwargs):
            unlink(path, **kwargs)
            observed.append(second.tick(later)["weixin_confirmed"])

        with patch.object(Path, "unlink", on_delete):
            first.tick(later)
        self.assertEqual(observed, [0])
        self.assertEqual(self.sender.get_relay(relay["id"])["status"], "queued_room")
