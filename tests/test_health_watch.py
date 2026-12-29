"""Fault injection with synthetic time, temporary data and a private outbox."""
import datetime as dt
import json
from pathlib import Path
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from home_agent.admin_runtime import AdminRuntime
from home_agent.health_watch import CHECKS, HealthWatch
from home_agent.home_store import HouseholdStore
from home_agent.home_voice_bridge import HomeVoiceBridge
from home_agent.ovsa_status import connector_ready


class HealthTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = HouseholdStore(self.root / "home.db")
        self.now = dt.datetime(2026, 5, 15, 12, 30).timestamp()
        self.ovsa = self.root / "ovsa"
        self.outbox = self.ovsa / "data" / "alice" / "owner-notices"
        self.outbox.mkdir(parents=True)
        (self.ovsa / "data" / "bob").mkdir()
        (self.ovsa / "config.json").write_text(json.dumps({"agents": [
            {"id": "alice", "channel": "weixin"}, {"id": "bob", "channel": "weixin"},
            {"id": "homeagent", "channel": "home-voice"},
        ]}))
        self.store.upsert_member("parent", "小舟", role="parent", instance_id="alice", notes="私有备注")
        self.store.upsert_member("adult", "小岚", instance_id="bob")
        self.store.upsert_member("kid", "小米", role="child")
        self.ready = self.enterContext(patch("home_agent.health_delivery.connector_ready", return_value=True))
        self.enterContext(patch("home_agent.home_store.local_now",
                                side_effect=lambda: dt.datetime.fromtimestamp(self.now).astimezone()))
        self.enabled = True
        self.repair = Mock(return_value=True)
        self.room = Mock(return_value=True)
        self.parts = dict.fromkeys(CHECKS, True)
        self.watch = self.new_watch()

    def new_watch(self):
        return HealthWatch(self.store, lambda: dict(self.parts), enabled=lambda: self.enabled, room=self.room,
                           repair=self.repair, clock=lambda: self.now, ovsa_dir=self.ovsa)

    def advance(self, seconds=0):
        self.now += seconds
        self.watch.check()

    def sustain(self, *, start=True):
        if start:
            self.advance()
        for _ in range(5):
            self.advance(60)

    def messages(self):
        return [json.loads(p.read_text()) for p in sorted(self.outbox.glob("*.json"))]

    def consume(self):
        for p in self.outbox.glob("*.json"):
            p.unlink()

    def test_expired_pickup_receipts_removed_without_new_parcels(self):
        with self.store._connect() as conn:
            conn.executemany("INSERT INTO collected_pickups VALUES(?,?)",
                             [("old", self.now - 7 * 86400), ("recent", self.now)])
        self.advance()
        with self.store._connect() as conn:
            self.assertEqual([r[0] for r in conn.execute("SELECT fingerprint FROM collected_pickups")], ["recent"])
        self.assertFalse(self.messages())

    def test_five_minutes_one_fault_then_recovery_in_order_across_restarts(self):
        self.watch.delivery.configure("parent")
        self.parts.update(speaker=False, microphone=False)
        self.advance()
        self.repair.assert_not_called()
        self.advance(10)
        self.repair.assert_called_once_with({"speaker", "microphone"})
        self.advance(10)
        self.repair.assert_called_once()
        for seconds in (80, 100, 99):
            self.advance(seconds)
        self.assertEqual(self.messages(), [])
        self.watch = self.new_watch()
        self.advance(1)
        alert, = self.messages()
        self.assertIn("5 分钟", alert["text"])
        self.assertIn("音箱", alert["text"])
        self.assertIn("收音", alert["text"])
        self.assertNotIn("私有备注", str(self.watch.snapshot()))
        self.parts["microphone"] = True
        self.advance(10)
        self.assertEqual(len(self.messages()), 1)
        self.parts["speaker"] = True
        self.advance(10)
        self.assertEqual(self.messages(), [alert])  # recovery can't overtake an unconsumed alert
        self.consume()
        self.watch = self.new_watch()
        self.advance(60)
        recovery, = self.messages()
        self.assertIn("恢复在线", recovery["text"])
        self.consume()
        self.watch = self.new_watch()
        self.advance(60)
        self.assertFalse(self.messages())
        state = self.watch.snapshot()
        self.assertEqual(state["status"], "healthy")
        incident, = state["incidents"]
        self.assertEqual((incident["alert"], incident["recovery"]), ("queued", "queued"))
        self.assertTrue(incident["repaired_at"] and incident["recovered_at"])
        self.assertNotIn("binding", str(state))
        self.parts["speaker"] = False
        self.sustain()
        self.assertEqual(self.messages(), [])  # cooldown across incidents

    def test_short_fault_sleep_and_pause_do_not_send_or_report_false_recovery(self):
        self.watch.delivery.configure("parent")
        self.parts["bridge"] = False
        self.advance()
        self.advance(3600)
        self.assertFalse(self.messages())
        self.assertEqual(self.watch.snapshot()["incidents"][0]["started_at"], self.now)
        self.enabled = False
        self.advance(600)
        self.assertEqual(self.watch.snapshot()["status"], "paused")
        self.assertFalse(self.messages())
        self.enabled = True
        self.parts["bridge"] = True
        self.advance()
        self.assertFalse(self.messages())
        self.now += 180
        self.assertEqual(self.watch.snapshot()["status"], "stale")

    def test_stopped_owner_or_notice_write_error_may_retry_only_while_down(self):
        self.watch.delivery.configure("parent")
        self.parts["mike"] = False
        self.ready.return_value = False
        self.sustain()
        self.assertFalse(self.messages())
        self.ready.return_value = True
        with patch("home_agent.health_delivery.leave_owner_notice", side_effect=OSError()):
            self.advance(10)
        self.assertFalse(self.messages())
        self.advance(10)
        self.assertEqual(len(self.messages()), 1)
        self.consume()
        self.watch = self.new_watch()
        self.advance(30)
        self.assertFalse(self.messages())
        self.ready.return_value = False
        self.parts["mike"] = True
        self.advance(30)
        self.assertFalse(self.messages())
        self.ready.return_value = True
        self.advance(60)
        self.assertIn("恢复在线", self.messages()[0]["text"])

    def test_pause_and_unrelated_fault_restart_the_alert_clock(self):
        self.watch.delivery.configure("parent")
        self.parts["mike"] = False
        for delay in (0, 90, 90, 100):
            self.advance(delay)
        self.enabled = False
        self.advance(10)
        self.enabled = True
        self.advance(20)
        self.assertFalse(self.messages())
        self.assertEqual(self.watch.snapshot()["incidents"][0]["started_at"], self.now)
        for delay in (90, 90, 100):
            self.advance(delay)
        self.parts.update(mike=True, speaker=False)
        self.advance(30)
        self.assertEqual(self.watch.snapshot()["incidents"][0]["started_at"], self.now)
        self.assertFalse(self.messages())

    def test_repair_at_threshold_gets_a_fresh_probe_before_alerting(self):
        self.watch.delivery.configure("parent")
        self.parts["bridge"] = False
        for delay in (0, 60, 60, 60, 60):
            self.advance(delay)

        def repair(_faults):
            self.parts["bridge"] = True
            return True

        self.repair.side_effect = repair
        self.advance(60)
        self.assertEqual(self.watch.snapshot()["status"], "healthy")
        self.assertFalse(self.messages())

    def test_unnotified_incident_never_sends_recovery_or_late_alert(self):
        self.watch.delivery.configure("parent")
        self.ready.return_value = False
        self.parts["asr"] = False
        self.sustain()
        self.parts["asr"] = True
        self.ready.return_value = True
        self.advance()
        self.assertFalse(self.messages())

    def test_target_is_explicit_and_revoked_on_rebinding_or_deletion(self):
        d = self.watch.delivery
        self.assertEqual(d.settings()["status"], "off")
        self.parts["wake"] = False
        self.sustain()
        self.assertFalse(self.messages())
        for bad in ("小舟", "../alice", "kid", "homeagent", "alice", True):
            with self.assertRaises(ValueError):
                d.configure(bad)
        d.configure("parent")
        binding = d.ready()
        d.configure("parent")
        self.assertEqual(binding, d.ready())
        self.store.upsert_member("parent", "小舟", role="adult", instance_id="bob")
        self.assertEqual(d.settings()["status"], "off")
        self.assertFalse(d.queue(binding, "test", "不应投递", self.now))
        with self.assertRaises(ValueError):
            d.configure("adult")  # now ambiguous
        self.store.upsert_member("parent", "小舟", instance_id="alice")
        self.assertFalse(d.ready())
        d.configure("parent")
        self.assertNotEqual(binding, d.ready())
        self.store.delete_member("parent")
        self.assertEqual(d.settings()["status"], "off")

    def test_switching_target_does_not_forward_recovery_to_someone_else(self):
        d = self.watch.delivery
        d.configure("parent")
        self.parts["microphone"] = False
        self.sustain()
        self.assertEqual(len(self.messages()), 1)
        self.consume()
        d.configure("adult")
        self.parts["microphone"] = True
        self.advance()
        self.assertEqual(list(self.ovsa.rglob("owner-notices/*.json")), [])

    def test_voice_is_fresh_and_has_no_notice_or_history_side_effect(self):
        self.watch.delivery.configure("parent")
        self.advance()
        self.assertIn("都在线", self.watch.spoken())
        self.parts["bridge"] = False
        self.assertIn("语音连接", self.watch.spoken())
        self.assertNotIn("小舟", self.watch.spoken())
        self.assertFalse(self.watch.snapshot()["incidents"])
        self.assertFalse(self.messages())

    def missed(self, age=0, timer_id=1, reason="output"):
        with self.store._connect() as conn:
            conn.execute("INSERT INTO ring_receipts(timer_id,fire_at,kind,reason) VALUES(?,?,'alarm',?)",
                         (timer_id, self.now - age, reason))

    def compensate(self):
        self.watch.delivery.compensate(self.now, self.room, lambda: self.enabled)

    def test_missed_playback_batches_and_busy_retries_then_stops(self):
        self.missed()
        self.missed(timer_id=2)
        self.missed(timer_id=3, reason="ringing")
        self.missed(timer_id=4, age=86401)
        self.room.return_value = None
        self.compensate()
        self.assertIn("2个", self.room.call_args.args[0])
        self.room.return_value = True
        self.compensate()
        self.watch = self.new_watch()
        self.compensate()
        self.assertEqual(self.room.call_count, 2)
        self.assertEqual([r["result"] for r in self.watch.snapshot()["missed"][:2]], ["room", "room"])
        self.assertFalse(self.messages())

    def test_quiet_and_offline_fallback_once_excludes_guest_and_disabled(self):
        self.watch.delivery.configure("parent")
        self.now += 11 * 3600
        self.missed()
        self.compensate()
        self.assertFalse(self.messages())
        self.now += 31
        self.enabled = False
        self.compensate()
        self.enabled = True
        self.store.set_guest_mode(True)
        self.compensate()
        self.store.set_guest_mode(False)
        self.ready.return_value = False
        self.compensate()
        self.assertFalse(self.messages())
        self.ready.return_value = True
        self.compensate()
        self.room.assert_not_called()
        notice, = self.messages()
        self.assertIn("23:30", notice["text"])
        self.consume()
        self.now += 12 * 3600
        self.watch = self.new_watch()
        self.compensate()
        self.assertFalse(self.messages())
        self.room.assert_not_called()
        self.assertEqual(self.watch.snapshot()["missed"][0]["result"], "weixin")

    def test_cancelled_summary_cannot_be_repeated_or_sent_elsewhere(self):
        self.watch.delivery.configure("parent")
        self.missed(60)
        self.room.return_value = False
        self.compensate()
        self.compensate()
        self.room.assert_called_once()
        self.assertFalse(self.messages())
        self.assertEqual(self.watch.snapshot()["missed"][0]["result"], "unconfirmed")

    def test_status_requires_live_matching_channel_and_loopback_port(self):
        with patch("home_agent.ovsa_status._read_ready") as read:
            for port in (None, 80, True, 65536, "8765"):
                self.assertFalse(connector_ready({"port": port}, "home-voice"))
            read.assert_not_called()
            for data in ({}, {"status": "ready", "connectors": {"weixin": {"running": True}}},
                         {"status": "starting", "connectors": {"home-voice": {"running": True}}},
                         {"status": "ready", "connectors": {"home-voice": {"running": False}}}):
                read.return_value = data
                self.assertFalse(connector_ready({"port": 4444}, "home-voice"))
            read.return_value = {"status": "ready", "connectors": {"home-voice": {"running": True}}}
            self.assertTrue(connector_ready({"port": 4444}, "home-voice"))

    def test_probe_rejects_cached_session_and_does_not_reset_new_or_busy_bridge(self):
        bridge = HomeVoiceBridge(self.root / "fake.sock")
        bridge._connected = bridge._ready = True
        bridge._session_info = {"cached": True}
        bridge._thread = Mock()
        bridge._sock = Mock()
        with patch.object(bridge, "_send", return_value=False):
            self.assertTrue(bridge.get_session_status())
            self.assertFalse(bridge.probe())
            bridge._connection_id += 1
            self.assertFalse(bridge.recover())
            self.assertFalse(bridge.probe())
            bridge._turns["test"] = Mock()
            self.assertFalse(bridge.recover())
            bridge._turns.clear()
            self.assertTrue(bridge.recover())
            bridge._sock.shutdown.assert_called_once()

    def test_runtime_checks_live_devices_and_only_restarts_dead_workers(self):
        wake = SimpleNamespace(
            enabled=True, stopping=False, store=self.store, worker=Mock(), prepared=True, failed=False,
            player=SimpleNamespace(ready=True), bridge=Mock(), recover_worker=Mock(return_value=True),
            announce_missed=Mock(),
        )
        wake.bridge.probe.return_value = True
        wake.bridge.recover.return_value = True
        wake.worker.is_alive.return_value = True
        mic = Mock()
        mic.recover.return_value = True
        runtime = SimpleNamespace(
            resident=wake, _wake_suspended=Mock(return_value=False), _connected=Mock(return_value=True),
            asr_heartbeat=time.monotonic(), audio=SimpleNamespace(input_mux=mic),
        )
        alive, restart = Mock(return_value=True), Mock(return_value=True)
        with patch("home_agent.admin_runtime.connector_ready", return_value=True), patch.object(HealthWatch, "start"):
            watch = AdminRuntime.start_health(runtime, alive, restart, ovsa_dir=self.ovsa)
            self.assertIn("都在线", wake.health_check())
            runtime.asr_heartbeat -= 125
            self.assertIn("语音识别", wake.health_check())
            watch.repair({"asr"})
            restart.assert_not_called()
            alive.return_value = False
            runtime._connected.return_value = False
            wake.worker.is_alive.return_value = False
            wake.bridge.probe.return_value = False
            watch.check()
            self.assertEqual(watch.snapshot()["status"], "fault")
            self.assertTrue(watch.repair({"microphone", "wake", "bridge", "asr"}))
            restart.assert_called_once()
            wake.recover_worker.assert_called_once()
            wake.bridge.recover.assert_called_once()
            mic.recover.assert_called_once()
            runtime._wake_suspended.return_value = True
            self.assertFalse(watch.repair(set(CHECKS)))
            self.assertEqual(watch.snapshot()["status"], "paused")
