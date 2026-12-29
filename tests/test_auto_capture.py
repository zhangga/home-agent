"""Unit and API tests for wake-free ambient auto-capture (Plan A guardrails)."""

from __future__ import annotations

import datetime as dt
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np
from fastapi.testclient import TestClient

from family_ov_fixture import FamilyOV
from home_agent.admin_runtime import AdminRuntime
from home_agent.admin_web import create_app, phone_app
from home_agent.auto_capture import (
    AutoCaptureConfig,
    AutoCaptureExtractor,
    AutoCaptureWorker,
    EXTRACTION_SCHEMA,
    OpenVikingAutoMemoryClient,
    _extract_json_payload,
    empty_extraction,
    is_meaningful_ambient_text,
    load_auto_capture_config,
    save_auto_capture_config,
)
from home_agent.auto_capture_codex import extract_codex
from home_agent.home_store import AUTO_CAPTURE_SOURCE, HouseholdStore
from home_agent.phone_access import Pairing
from home_agent.speech_stream import UtteranceJob
from home_agent.standard_wake import StandardVoiceWake
from home_agent.voice_session import VoiceSession
from home_agent.wifi_tls import WifiNetwork
from ipaddress import IPv4Network


class FakeExtractor:
    def __init__(self, payload=None, *, fail_times: int = 0):
        self.payload = payload if payload is not None else empty_extraction()
        self.fail_times = fail_times
        self.calls: list[dict] = []

    def extract(self, utterances, *, members, items, now, runtime, model, effort):
        self.calls.append({
            "utterances": list(utterances),
            "members": list(members),
            "items": list(items),
            "model": model,
            "runtime": runtime,
            "effort": effort,
        })
        if self.fail_times > 0:
            self.fail_times -= 1
            raise RuntimeError('Eligibility check failed: Post "https://example": EOF')
        return self.payload


class AutoCaptureTests(unittest.TestCase):
    def setUp(self):
        self.td = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = HouseholdStore(self.td / "household.db")
        self.store.upsert_member("dad", "小舟", role="parent", aliases=["爸爸"], voice_id="A")
        self.store.upsert_member("kid", "小米", role="child", aliases=["宝宝"], voice_id="B")
        self.settings_path = self.td / "auto-capture.json"
        self.now_mono = 1000.0
        self.family = FamilyOV(self, self.td)
        self.ov = OpenVikingAutoMemoryClient(ovsa_dir=self.td)
        self.route = {"runtimeSource": "live", "runtime": "codex", "model": "test-model", "effort": "low"}
        self.router = Mock(side_effect=lambda: self.route.copy())

    def _clock(self) -> float:
        return self.now_mono

    def test_config_defaults_off_and_persists_safely(self):
        cfg = load_auto_capture_config(self.settings_path)
        self.assertFalse(cfg.enabled)
        self.assertEqual(cfg.idle_flush_s, 90.0)
        self.assertEqual(cfg.max_interval_s, 300.0)
        self.assertEqual(cfg.min_utterances, 3)

        self.settings_path.write_text('{"model":"legacy-model","enabled":false}', encoding="utf-8")
        self.assertEqual(load_auto_capture_config(self.settings_path), cfg)
        save_auto_capture_config(self.settings_path, AutoCaptureConfig(enabled=True))
        reloaded = load_auto_capture_config(self.settings_path)
        self.assertTrue(reloaded.enabled)
        self.assertNotIn("model", json.loads(self.settings_path.read_text()))

        self.settings_path.write_text("{corrupt", encoding="utf-8")
        self.assertFalse(load_auto_capture_config(self.settings_path).enabled)

    def test_follows_live_router_on_each_batch_without_persisting_it(self):
        self.settings_path.write_text('{"enabled":false,"model":"old"}', encoding="utf-8")
        extractor = FakeExtractor()
        worker = AutoCaptureWorker(self.store, self.settings_path, router=self.router, extractor=extractor, ov_client=self.ov)
        self.assertFalse(worker.observe_ambient("明天买两盒牛奶"))
        self.assertEqual(worker.flush_now()["processed"], 0)
        worker.summary_indicator()
        self.router.assert_not_called()
        self.assertFalse(worker.snapshot()["enabled"])
        self.assertTrue(worker.snapshot()["config"]["supported"])
        worker.set_enabled(True)
        self.assertNotIn("model", json.loads(self.settings_path.read_text()))
        self.router.reset_mock()
        for runtime, model in (("codex", "first"), ("codex", "second"), ("agy", "third-low")):
            worker.observe_ambient("明天买两盒牛奶")
            self.route.update(runtime=runtime, model=model)
            self.assertTrue(worker.flush_now()["ok"])
            self.assertEqual((extractor.calls[-1]["runtime"], extractor.calls[-1]["model"]), (runtime, model))
        self.assertEqual(self.router.call_count, 3)
        self.assertEqual(extractor.calls[0]["effort"], "low")
        self.assertEqual(worker.snapshot()["config"]["model"], "third-low")

    def test_offline_unknown_or_unsupported_router_never_sends_transcripts(self):
        for source, runtime, model in (("config", "agy", "saved"), ("unknown", "", ""),
                                       ("live", "codex", ""), ("live", "other", "name")):
            with self.subTest(source=source, runtime=runtime):
                self.route.update(runtimeSource=source, runtime=runtime, model=model)
                extractor = FakeExtractor()
                worker = AutoCaptureWorker(self.store, self.settings_path, router=self.router, extractor=extractor, ov_client=self.ov)
                self.assertFalse(worker.set_enabled(True)["config"]["supported"])
                worker.observe_ambient("明天买两盒牛奶")
                self.assertFalse(worker.flush_now()["ok"])
                self.assertEqual(extractor.calls, [])
                self.assertEqual(worker.snapshot()["buffered"], 1)
                worker.set_enabled(False)
                self.assertEqual(worker.snapshot()["buffered"], 0)

    def test_disable_during_manual_flush_prevents_writes(self):
        extractor = Mock()
        worker = AutoCaptureWorker(self.store, self.settings_path, router=self.router, extractor=extractor, ov_client=self.ov)
        worker.set_enabled(True)
        worker.observe_ambient("明天买两盒牛奶")

        def disable(*args, **kwargs):
            worker.set_enabled(False)
            return {"list_items": [{"content": "牛奶"}]}

        extractor.extract.side_effect = disable
        self.assertEqual(worker.flush_now()["applied"], 0)
        self.assertFalse(worker.enabled)
        self.assertEqual(self.store.get_lists(), {})

    @patch("home_agent.auto_capture_codex.urllib.request.getproxies", return_value={"http": "http://127.0.0.1:7890", "https": "http://127.0.0.1:7890"})
    @patch("home_agent.auto_capture_codex.subprocess.run")
    def test_isolated_codex_extraction_and_incomplete_results(self, run, _proxies):
        result = empty_extraction()
        events = [
            {"type": "item.completed", "item": {"type": "agent_message", "text": json.dumps(result)}},
            {"type": "turn.completed"},
        ]
        def invoke():
            return extract_codex("/bin/codex", "私密测试文本", EXTRACTION_SCHEMA,
                                 model="current", effort="medium", timeout_s=40)
        run.return_value = SimpleNamespace(returncode=0, stdout="\n\n".join(map(json.dumps, events)) + "\n")
        with patch.dict("os.environ", {}, clear=True):
            self.assertEqual(invoke(), result)
        cmd = run.call_args.args[0]
        opts = run.call_args.kwargs
        self.assertEqual(cmd[cmd.index("--model") + 1], "current")
        self.assertEqual(cmd[cmd.index("--effort") + 1], "medium")
        self.assertIn('approval_policy="never"', cmd)
        self.assertEqual(opts["env"]["HTTPS_PROXY"], "http://127.0.0.1:7890")
        self.assertEqual(opts["env"]["HTTP_PROXY"], "http://127.0.0.1:7890")
        self.assertIn("127.0.0.1", opts["env"]["NO_PROXY"])
        self.assertIn("localhost", opts["env"]["NO_PROXY"])
        self.assertEqual(opts["input"], "私密测试文本")
        self.assertNotIn(opts["input"], str(cmd))
        self.assertIn("--ephemeral", cmd)
        self.assertIn("--ignore-user-config", cmd)
        self.assertEqual(opts["stderr"], subprocess.DEVNULL)
        self.assertFalse(Path(opts["cwd"]).exists())

        with patch.dict("os.environ", {"HTTPS_PROXY": "http://127.0.0.1:9999", "NO_PROXY": "internal.local"}, clear=True):
            self.assertEqual(invoke(), result)
        override_env = run.call_args.kwargs["env"]
        self.assertEqual(override_env["HTTPS_PROXY"], "http://127.0.0.1:9999")
        self.assertEqual(override_env["HTTP_PROXY"], "http://127.0.0.1:7890")
        self.assertEqual(override_env["NO_PROXY"], "internal.local,127.0.0.1,localhost")

        fake_codex = self.td / "codex-src"
        fake_codex.mkdir()
        (fake_codex / "auth.json").write_text('{"token":"stub"}', encoding="utf-8")
        (fake_codex / "AGENTS.md").write_text("personal rule", encoding="utf-8")
        seen_home: dict[str, object] = {}

        def inspect_codex_home(*args, **kwargs):
            ch = Path(kwargs["env"]["CODEX_HOME"])
            seen_home["path"] = ch
            seen_home["auth_is_symlink"] = (ch / "auth.json").is_symlink()
            seen_home["auth_target"] = (ch / "auth.json").resolve()
            seen_home["has_agents_md"] = (ch / "AGENTS.md").exists()
            return SimpleNamespace(returncode=0, stdout="\n".join(map(json.dumps, events)))

        run.side_effect = inspect_codex_home
        with patch.dict("os.environ", {"CODEX_HOME": str(fake_codex)}, clear=True):
            self.assertEqual(invoke(), result)
        run.side_effect = None
        self.assertNotEqual(seen_home["path"], fake_codex)
        self.assertTrue(seen_home["auth_is_symlink"])
        self.assertEqual(seen_home["auth_target"], (fake_codex / "auth.json").resolve())
        self.assertFalse(seen_home["has_agents_md"])

        for output in (events[:1], [*events, {"type": "turn.failed"}],
                       [{"type": "item.completed", "item": {"type": "mcp_tool_call"}}, *events]):
            run.return_value = SimpleNamespace(returncode=0, stdout="\n".join(map(json.dumps, output)))
            with self.assertRaisesRegex(RuntimeError, "未返回完整"):
                invoke()

    @patch("home_agent.auto_capture._prepare_isolated_gemini_dir", return_value="/tmp/fake")
    @patch("home_agent.auto_capture._find_cli", side_effect=lambda name: f"/bin/{name}")
    @patch("home_agent.auto_capture.subprocess.run")
    def test_cli_dispatch_preserves_agy_isolation_and_model(self, run, _find, _prepare):
        run.return_value = SimpleNamespace(returncode=0, stdout=json.dumps({"structured_output": empty_extraction()}))
        extractor = AutoCaptureExtractor()
        args = dict(members=[], items=[], now=dt.datetime.now().astimezone())
        extractor.extract([], runtime="agy", model="dynamic-model", **args)
        cmd = run.call_args.args[0]
        self.assertEqual(cmd[0], "/bin/agy")
        self.assertIn("--gemini_dir=/tmp/fake", cmd)
        self.assertEqual(cmd[cmd.index("--model") + 1], "dynamic-model")
        with patch("home_agent.auto_capture.extract_codex", return_value=empty_extraction()) as codex:
            extractor.extract([], runtime="codex", model="different-model", effort="low", **args)
            self.assertEqual(codex.call_args.kwargs["model"], "different-model")
        run.assert_called_once()

    def test_meaningful_filter_and_json_parser(self):
        self.assertFalse(is_meaningful_ambient_text("嗯"))
        self.assertFalse(is_meaningful_ambient_text("好的"))
        self.assertFalse(is_meaningful_ambient_text("..."))
        self.assertTrue(is_meaningful_ambient_text("明天得买两盒牛奶"))

        parsed = _extract_json_payload('{"status":"SUCCESS","structured_output":{"list_items":[],"item_locations":[],"schedules":[],"soft_memories":[]}}')
        self.assertEqual(parsed, empty_extraction())
        with self.assertRaises(RuntimeError):
            _extract_json_payload('{"status":"ERROR","error":"EOF"}')

    def test_plan_a_guardrails_apply_pending_approve_and_revert(self):
        # Seed a manually recorded item location that must NEVER be silently overwritten.
        self.store.set_item_location("车钥匙", "玄关抽屉", updated_by="小舟", source="voice")

        extractor = FakeExtractor({
            "list_items": [
                {"list_name": "买菜清单", "content": "全脂牛奶", "quantity": "2盒", "added_by": "家人", "reason": "客厅提到家里牛奶喝完了"},
            ],
            "item_locations": [
                {"item_name": "备用电池", "location": "电视柜左侧抽屉", "aliases": ["五号电池"], "note": "", "updated_by": "小舟", "reason": "刚放进电视柜"},
                {"item_name": "车钥匙", "location": "餐桌果盘旁", "aliases": [], "note": "", "updated_by": "家人", "reason": "提到车钥匙放餐桌了"},
            ],
            "schedules": [
                {
                    "title": "周六带小米看牙",
                    "kind": "reminder",
                    "due_at": "2026-12-30T10:00:00+08:00",
                    "recurrence": "none",
                    "recurrence_rule": "",
                    "target_member": "kid",
                    "notes": "带上病历本",
                    "created_by": "家人",
                    "reason": "家人商定看牙时间",
                },
            ],
            "soft_memories": [
                {
                    "category": "preferences",
                    "title": "小米对芒果过敏",
                    "summary": "小米吃芒果会过敏，家里买水果需避开芒果。",
                    "details": "客厅对话提到不能给小米买芒果。",
                    "about_member": "小米",
                    "reason": "明确过敏禁忌",
                },
            ],
        })
        worker = AutoCaptureWorker(
            self.store,
            self.settings_path,
            extractor=extractor,
            router=self.router,
            ov_client=self.ov,
            clock=self._clock,
        )
        # Off by default -> ignores ambient speech
        self.assertFalse(worker.observe_ambient("牛奶喝完了得买两盒"))
        worker.set_enabled(True)
        self.assertTrue(worker.observe_ambient("牛奶喝完了得买两盒", voice_matched=False))
        self.assertTrue(worker.observe_ambient("我把备用电池放电视柜左侧抽屉了", speaker_id="dad", speaker_name="小舟", voice_matched=True))
        self.assertTrue(worker.observe_ambient("周六上午十点带小米看牙，还有别买芒果她过敏", voice_matched=False))

        res = worker.flush_now(force=True)
        self.assertTrue(res["ok"])
        self.assertEqual(res["processed"], 3)
        self.assertEqual(res["applied"], 4)  # list_item + new item + silent schedule + soft_memory
        self.assertEqual(res["pending"], 1)  # manual item overwrite queued

        # 1) Manual item location was NOT overwritten yet!
        car_key = self.store.find_item_locations("车钥匙")[0]
        self.assertEqual(car_key["location"], "玄关抽屉")
        self.assertEqual(car_key["source"], "voice")

        # 2) New item location was written with auto_capture source
        battery = self.store.find_item_locations("备用电池")[0]
        self.assertEqual(battery["location"], "电视柜左侧抽屉")
        self.assertEqual(battery["source"], AUTO_CAPTURE_SOURCE)

        # 3) Shared list item was added with auto_capture source
        groceries = self.store.get_lists(list_name="买菜清单")["买菜清单"]
        self.assertEqual(len(groceries), 1)
        self.assertEqual(groceries[0]["content"], "全脂牛奶")
        self.assertEqual(groceries[0]["source"], AUTO_CAPTURE_SOURCE)

        # 4) Auto-captured schedule defaults to silent (channel='none', next_notify_at=None)
        scheds = self.store.list_schedules()
        self.assertEqual(len(scheds), 1)
        self.assertEqual(scheds[0]["source"], AUTO_CAPTURE_SOURCE)
        self.assertEqual(scheds[0]["channel"], "none")
        self.assertIsNone(scheds[0]["next_notify_at"])
        # Enabling reminder activates next_notify_at
        enabled_sched = self.store.update_schedule_channel(scheds[0]["id"], "auto")
        self.assertEqual(enabled_sched["channel"], "auto")
        self.assertEqual(enabled_sched["next_notify_at"], "2026-12-30T10:00:00+08:00")

        # 5) Soft memory written to isolated OpenViking folder
        self.assertEqual(len(self.family.files), 1)
        ov_uri = next(iter(self.family.files))
        self.assertIn("/memories/preferences/auto-capture/", ov_uri)

        # 6) Approve pending overwrite -> updates item location; then revert -> restores manual location!
        snap = worker.snapshot()
        pending = [r for r in snap["records"] if r["status"] == "pending"]
        self.assertEqual(len(pending), 1)
        approved = worker.approve_record(pending[0]["id"])
        self.assertEqual(approved["status"], "applied")
        self.assertEqual(self.store.find_item_locations("车钥匙")[0]["location"], "餐桌果盘旁")

        reverted = worker.revert_record(pending[0]["id"])
        self.assertEqual(reverted["status"], "reverted")
        restored = self.store.find_item_locations("车钥匙")[0]
        self.assertEqual(restored["location"], "玄关抽屉")
        self.assertEqual(restored["source"], "voice")

        # 7) Clear today + disable -> reverts remaining auto items & deletes OV memory
        cleared = worker.clear_records(scope="today", disable=True)
        self.assertFalse(worker.enabled)
        self.assertEqual(cleared["reverted"], 4)
        self.assertEqual(self.store.find_item_locations("备用电池"), [])
        self.assertEqual(self.store.get_lists(list_name="买菜清单"), {})
        self.assertEqual(self.store.list_schedules(), [])
        self.assertEqual(self.family.files, {})
        deletions = [args["uri"] for method, _, args in self.family.requests if method == "DELETE"]
        self.assertEqual(deletions, [ov_uri])

    def test_guest_mode_pause_idle_trigger_and_retry_buffer(self):
        paused = [False]
        extractor = FakeExtractor(fail_times=1)
        worker = AutoCaptureWorker(
            self.store,
            self.settings_path,
            extractor=extractor,
            router=self.router,
            ov_client=self.ov,
            is_paused=lambda: paused[0],
            clock=self._clock,
        )
        worker.set_enabled(True)

        # Guest mode blocks intake and clears buffer
        worker.observe_ambient("明天买点草莓回家吃")
        self.assertEqual(worker.snapshot()["buffered"], 1)
        self.store.set_guest_mode(True)
        self.assertFalse(worker.observe_ambient("把剪刀放书桌上了"))
        self.assertEqual(worker.snapshot()["buffered"], 0)
        self.store.set_guest_mode(False)

        # Pause blocks intake
        paused[0] = True
        self.assertFalse(worker.observe_ambient("把剪刀放书桌上了"))
        paused[0] = False

        # Trigger condition: >= 3 utterances + 90s idle
        worker.observe_ambient("第一句有效家庭聊天")
        self.now_mono += 10.0
        worker.observe_ambient("第二句有效家庭聊天")
        self.now_mono += 10.0
        worker.observe_ambient("第三句有效家庭聊天")
        self.assertFalse(worker._should_auto_flush_locked(self.now_mono))
        self.now_mono += 90.0
        self.assertTrue(worker._should_auto_flush_locked(self.now_mono))

        # First flush fails transiently -> keeps buffer for retry
        failed = worker.flush_now(force=False)
        self.assertFalse(failed["ok"])
        self.assertEqual(worker.snapshot()["buffered"], 3)

        # Second flush succeeds -> empties buffer
        self.now_mono += 90.0
        ok = worker.flush_now(force=False)
        self.assertTrue(ok["ok"])
        self.assertEqual(worker.snapshot()["buffered"], 0)

        # Turning off clears buffered utterances immediately
        worker.observe_ambient("关闭前的一句话")
        self.assertEqual(worker.snapshot()["buffered"], 1)
        worker.set_enabled(False)
        self.assertEqual(worker.snapshot()["buffered"], 0)

    def test_standard_wake_routes_only_ambient_speech_to_on_ambient(self):
        ambient_seen: list[dict] = []
        wake_flag = self.td / "wake-enabled"
        wake_flag.touch()
        (self.td / "wake-names.json").write_text('["麦克"]', encoding="utf-8")
        player = SimpleNamespace(
            ready=True,
            generation=1,
            mode="array",
            observe=lambda _f: None,
            stop_playback=lambda: None,
            acknowledge=lambda *a, **kw: True,
        )
        bridge = SimpleNamespace(connected=True, ask=Mock(return_value=None), cancel=Mock())
        wake = StandardVoiceWake(
            player,
            gate=Mock(),
            store=self.store,
            bridge=bridge,
            path=wake_flag,
            warmup=lambda: None,
            on_ambient=lambda **kw: ambient_seen.append(kw),
        )
        try:
            job = UtteranceJob(np.zeros(16000, np.float32), dt.datetime.now().astimezone(), 1.0, 0.0, 1.0)
            # Non-wake speech -> routed to on_ambient as 家人 when voiceprint unmatched
            handled = wake.consume(job, "今天晚饭想吃西红柿炒鸡蛋", None)
            self.assertFalse(handled)
            self.assertEqual(len(ambient_seen), 1)
            self.assertEqual(ambient_seen[0]["speaker_name"], "家人")
            self.assertFalse(ambient_seen[0]["voice_matched"])

            # Wake command -> NOT routed to on_ambient
            wake_job = UtteranceJob(np.zeros(16000, np.float32), dt.datetime.now().astimezone(), 1.0, 0.0, 1.0)
            handled_wake = wake.consume(wake_job, "麦克，现在几点了", "A")
            self.assertTrue(handled_wake)
            self.assertEqual(len(ambient_seen), 1)
        finally:
            wake.close()

    def test_admin_http_endpoints_and_phone_isolation(self):
        manager = Mock()
        manager.engine.model_name = "current"
        manager.catalog.return_value = [{"id": "current", "available": True}]
        rt = AdminRuntime(
            manager,
            paused_path=self.td / "paused",
            voice_factory=lambda ch: VoiceSession(ch, path=self.td / "profiles.json", engine=Mock()),
        )
        worker = AutoCaptureWorker(
            self.store,
            self.settings_path,
            router=self.router,
            extractor=FakeExtractor({
                "list_items": [{"list_name": "买菜清单", "content": "鸡蛋", "quantity": "1盒", "added_by": "家人", "reason": "缺鸡蛋"}],
                "item_locations": [],
                "schedules": [],
                "soft_memories": [],
            }),
            ov_client=self.ov,
        )
        rt.attach_auto_capture(worker)
        app = create_app(rt, 8765, dist=self.td, store=self.store, ovsa_dir=self.td / "ovsa")
        client = TestClient(app, base_url="http://127.0.0.1:8765")
        headers = {"Origin": "http://127.0.0.1:8765", "Content-Type": "application/json"}

        r = client.get("/api/auto-capture")
        self.assertEqual(r.status_code, 200)
        self.assertFalse(r.json()["enabled"])

        r = client.put("/api/auto-capture", headers=headers, json={"enabled": True})
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json()["enabled"])
        self.assertTrue(rt.snapshot("c1")["autoCapture"])

        worker.observe_ambient("家里鸡蛋吃完了买一盒")
        r = client.post("/api/auto-capture/flush", headers=headers, json={})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["applied"], 1)

        snap = client.get("/api/auto-capture").json()
        self.assertEqual(len(snap["records"]), 1)
        rec_id = snap["records"][0]["id"]
        r = client.post(f"/api/auto-capture/records/{rec_id}/revert", headers=headers, json={})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["status"], "reverted")

        worker.extractor.payload = dict(empty_extraction(), soft_memories=[
            dict(category="preferences", title="周末偏好", summary="喜欢到公园散步"),
        ])
        worker.observe_ambient("我们周末最喜欢到公园散步")
        self.assertTrue(client.post("/api/auto-capture/flush", headers=headers, json={}).json()["ok"])
        records = client.get("/api/auto-capture").json()["records"]
        memory, = [rec for rec in records if rec["kind"] == "soft_memory"]
        self.assertEqual(memory["summary"], "喜欢到公园散步")
        url = f'/api/auto-capture/records/{memory["id"]}/revert'
        self.family.fail = "fs"
        self.assertEqual(client.post(url, headers=headers, json={}).status_code, 503)
        self.assertEqual(client.get("/api/auto-capture").json()["activeAppliedCount"], 1)
        self.family.fail = None
        response = client.post(url, headers=headers, json={}).json()
        self.assertTrue(response["ov_deleted"])
        self.assertEqual(response["status"], "reverted")
        self.assertNotIn("周末偏好", str(client.get("/api/auto-capture").json()))

        # Paired phone listener must NOT expose /api/auto-capture control endpoints
        net = WifiNetwork("test", "192.0.2.1", IPv4Network("192.0.2.0/24"))
        pairing = Pairing(rt, net, "00:11:22:33")
        p_client = TestClient(
            phone_app(pairing, 8766, dist=self.td),
            base_url="https://192.0.2.1:8766",
            client=("192.0.2.10", 50000),
        )
        self.assertEqual(p_client.get("/api/auto-capture").status_code, 404)


if __name__ == "__main__":
    unittest.main()
