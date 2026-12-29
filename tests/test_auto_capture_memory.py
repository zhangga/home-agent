"""Run without model, audio, server or UI dependencies in the memory regression suite."""

import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

from family_ov_fixture import FamilyOV
from home_agent.auto_capture import AutoCaptureWorker, OpenVikingAutoMemoryClient, empty_extraction
from home_agent.home_store import HouseholdStore


class AutoCaptureMemoryTest(unittest.TestCase):
    def setUp(self):
        self.td = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = HouseholdStore(self.td / "household.db")
        self.settings_path = self.td / "auto-capture.json"
        self.family = FamilyOV(self, self.td)
        self.ov = OpenVikingAutoMemoryClient(ovsa_dir=self.td)
        self.router = Mock(return_value={"runtimeSource": "live", "runtime": "codex", "model": "test-model"})

    def _prepare_memory(self):
        entry = dict(category="entities", title="雪松的花期", summary="三月开花",
                     details="第一朵在庭院里", about_member="小树苗", reason="园艺观察")
        worker = AutoCaptureWorker(
            self.store, self.settings_path, router=self.router, ov_client=self.ov,
            extractor=Mock(extract=Mock(return_value=dict(empty_extraction(), soft_memories=[entry]))),
        )
        worker.set_enabled(True)
        self.assertTrue(worker.observe_ambient("记下院子里树木的生长情况"))
        return worker

    def _capture_memory(self):
        worker = self._prepare_memory()
        return worker, worker.flush_now(force=True)

    def test_lost_write_response_uses_confirmed_ov_content_and_remains_revocable(self):
        def lose_response(method, path, **kwargs):
            self.family._request(method, path, **kwargs)
            if path.endswith("/content/write"):
                raise TimeoutError("lost reply")

        self.family.http.return_value.request.side_effect = lose_response
        worker, result = self._capture_memory()
        self.assertEqual(result["applied"], 1)
        record, = worker.snapshot()["records"]
        self.assertEqual(record["title"], "雪松的花期")
        self.assertTrue(worker.revert_record(record["id"])["ov_deleted"])
        self.assertFalse(self.family.files)

    def test_disable_or_guest_during_write_cancels_the_entry_and_stops_the_batch(self):
        for action in ("guest", "disable"):
            with self.subTest(action=action):
                self.store.set_guest_mode(False)
                worker = self._prepare_memory()
                worker.extractor.extract.return_value["soft_memories"] *= 2
                self.family.requests.clear()

                def interrupt(method, path, **kwargs):
                    self.family._request(method, path, **kwargs)
                    if path.endswith("/content/write"):
                        if action == "guest":
                            self.store.set_guest_mode(True)
                        else:
                            worker.clear_records(scope="today", disable=True)

                self.family.http.return_value.request.side_effect = interrupt
                result = worker.flush_now()
                self.assertEqual(result["applied"], 0)
                self.assertFalse(self.family.files)
                self.assertFalse(self.store.list_auto_capture_records(status="applied"))
                self.assertEqual(sum(route == "content/write" for _, route, _ in self.family.requests), 1)

    def test_guest_activated_during_preview_hides_the_result(self):
        worker, _ = self._capture_memory()

        def interrupt(method, path, **kwargs):
            self.family._request(method, path, **kwargs)
            if "/content/read?" in path:
                self.store.set_guest_mode(True)

        self.family.http.return_value.request.side_effect = interrupt
        preview = worker.snapshot()
        self.assertTrue(preview["guestMode"])
        self.assertNotIn("雪松", str(preview))

    @patch.dict("os.environ", HOME_AGENT_OV_URL="http://wrong.invalid", HOME_AGENT_OV_API_KEY="wrong")
    def test_only_family_ov_holds_text_even_after_preview_or_offline(self):
        worker, result = self._capture_memory()
        self.assertEqual(result["applied"], 1, result)
        rec, = self.store.list_auto_capture_records()
        uri = rec["target_id"]
        self.assertEqual(uri, f'{self.family.memory_root}entities/auto-capture/{rec["id"]}.md')
        self.assertIn("第一朵在庭院里", self.family.files[uri])
        self.assertEqual(rec["payload"], {"category": "entities"})
        preview, = worker.snapshot()["records"]
        self.assertEqual((preview["title"], preview["speaker"]), ("雪松的花期", "小树苗"))
        self.family.files[uri] = "# 修订标题\n\n- 摘要：四月开花"
        live, = worker.snapshot()["records"]
        self.assertEqual((live["title"], live["summary"]), ("修订标题", "四月开花"))
        self.family.requests.clear()
        worker.summary_indicator()
        self.store.set_guest_mode(True)
        self.assertNotIn("四月开花", str(worker.snapshot()))
        self.assertFalse(self.family.requests)
        self.store.set_guest_mode(False)
        with patch.object(self.store, "get_state", side_effect=sqlite3.OperationalError):
            self.assertFalse(worker.observe_ambient("此时无法确认访客状态"))
            self.assertNotIn("四月开花", str(worker.snapshot()))
            self.assertFalse(self.family.requests)
        with closing(sqlite3.connect(self.store.db_path)) as db, db:
            dump = "\n".join(db.iterdump())
            for forbidden in ("雪松的花期", "三月开花", "第一朵在庭院里", "小树苗", "园艺观察", "修订标题", "四月开花"):
                self.assertNotIn(forbidden, dump)
            # A pre-upgrade database may contain a stale local copy. Leave it untouched.
            db.execute("""UPDATE auto_capture_records SET title='旧标题', summary='旧摘要',
                       speaker='旧称呼', reason='旧原因', payload_json=?, previous_json=?""",
                       (json.dumps(dict(category="entities", details="旧详情")), '{"text":"旧正文"}'))
        self.family.fail = "content/read"
        offline = worker.snapshot()
        self.assertFalse(offline["ovConnected"])
        self.assertIn("无法", offline["records"][0]["summary"])
        for text in ("四月开花", "旧标题", "旧摘要", "旧称呼", "旧原因", "旧详情", "旧正文"):
            self.assertNotIn(text, str(offline))
        with closing(sqlite3.connect(self.store.db_path)) as db, db:
            self.assertEqual(db.execute("SELECT title FROM auto_capture_records").fetchone(), ("旧标题",))

    def test_unconfirmed_write_is_not_counted_or_saved_locally(self):
        for failure in ("system/status", "content/write", "dropped"):
            with self.subTest(failure=failure):
                self.family.fail = failure
                self.family.drop = failure == "dropped"
                worker, result = self._capture_memory()
                self.assertFalse(result["ok"])
                self.assertEqual(result["applied"], 0)
                self.assertFalse(worker.snapshot()["ovConnected"])
                self.assertNotIn("无须收录", result["message"])
                self.assertFalse(self.store.list_auto_capture_records())
                self.assertFalse(self.family.files)

    def test_ambiguous_write_and_cleanup_leave_only_a_retryable_reference(self):
        def offline_after_write(method, path, **kwargs):
            if self.family.files:
                raise TimeoutError("offline")
            self.family._request(method, path, **kwargs)
            if path.endswith("/content/write"):
                raise TimeoutError("lost reply")

        self.family.http.return_value.request.side_effect = offline_after_write
        worker, result = self._capture_memory()
        self.assertFalse(result["ok"])
        self.assertEqual(result["applied"], 0)
        snapshot = worker.snapshot()
        rec, = snapshot["records"]
        self.assertEqual((rec["status"], snapshot["unconfirmedCount"]), ("unconfirmed", 1))
        self.assertIn(rec["target_id"], self.family.files)
        self.assertNotIn("雪松", str(rec))
        self.assertEqual(snapshot["activeAppliedCount"], 0)
        self.family.http.return_value.request.side_effect = self.family._request
        self.assertEqual(worker.clear_records(scope="all")["reverted"], 1)
        self.assertEqual(worker.snapshot()["unconfirmedCount"], 0)
        self.assertFalse(self.family.files)

    def test_failed_readback_and_unverified_cleanup_allow_individual_retry(self):
        self.family.fail = "content/read"
        worker, result = self._capture_memory()
        self.assertFalse(result["ok"])
        self.assertFalse(self.family.files)
        rec, = self.store.list_auto_capture_records()
        self.assertEqual(rec["status"], "unconfirmed")
        self.family.fail = None
        self.assertEqual(worker.revert_record(rec["id"])["status"], "reverted")

    def test_default_router_uses_the_same_instance_directory_as_the_memory_client(self):
        with patch.dict("os.environ", HOME_AGENT_OVSA_DIR=str(self.td)):
            worker = AutoCaptureWorker(self.store, self.settings_path)
        with patch("home_agent.auto_capture.current_mike_router", return_value={}) as router:
            worker.snapshot()
        self.assertEqual(worker.ov_client.ovsa_dir, self.td)
        router.assert_called_once_with(self.td)

    def test_audit_error_removes_untracked_new_memory(self):
        with patch.object(self.store, "record_auto_capture_soft_memory", side_effect=sqlite3.OperationalError):
            _, result = self._capture_memory()
        self.assertFalse(result["ok"])
        self.assertFalse(self.family.files)
        self.assertFalse(self.store.list_auto_capture_records())

    def test_revert_requires_remote_confirmation_and_allows_retry(self):
        worker, _ = self._capture_memory()
        rec, = self.store.list_auto_capture_records()
        self.family.fail = "fs"
        with self.assertRaisesRegex(RuntimeError, "撤回未确认"):
            worker.revert_record(rec["id"])
        self.assertEqual(self.store.list_auto_capture_records()[0]["status"], "applied")
        self.family.fail = None
        self.family.drop = True
        failed = worker.clear_records(scope="all", disable=True)
        self.assertEqual((failed["reverted"], failed["ov_failed"]), (0, 1))
        self.assertEqual(worker.summary_indicator()["activeAppliedCount"], 1)
        self.family.drop = False
        self.family.fail = "content/read"  # DELETE worked, but confirmation timed out.
        with self.assertRaises(RuntimeError):
            worker.revert_record(rec["id"])
        self.assertFalse(self.family.files)
        self.family.fail = None
        retried = worker.clear_records(scope="all")
        self.assertEqual((retried["reverted"], retried["ov_failed"]), (1, 0))
        self.assertEqual(worker.snapshot()["records"][0]["status"], "reverted")
        self.assertEqual(worker.clear_records(scope="all")["reverted"], 0)
        self.assertIsNone(self.store.confirm_soft_memory_reverted(rec["target_id"]))

    def test_foreign_memory_never_read_or_deleted(self):
        worker, _ = self._capture_memory()
        rec, = self.store.list_auto_capture_records()
        uri = rec["target_id"]
        self.family.requests.clear()
        for path in (uri.replace("family.test", "default"), uri.replace("entities", "../entities"),
                     uri.replace("/auto-capture/", "/other/"), self.family.root + "/not-a-memory.md"):
            with self.subTest(path=path):
                self.assertEqual(self.ov.read_memories([path]), {})
                with self.assertRaises(RuntimeError):
                    self.ov.delete_memory(path)
        self.family.user = "someone.else"
        self.assertFalse(worker.snapshot()["ovConnected"])
        with self.assertRaises(RuntimeError):
            worker.revert_record(rec["id"])
        self.assertTrue(all(route == "system/status" for _, route, _ in self.family.requests))
        self.assertIn(uri, self.family.files)
        self.family.user = "family.test"
        self.assertEqual(worker.revert_record(rec["id"])["status"], "reverted")
        self.assertFalse(self.family.files)
