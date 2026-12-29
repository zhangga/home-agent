"""Photo-derived fields only. No temporary drafts, messages, remote memory or live devices."""
import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock

from home_agent.home_mcp import HomeMcpService
from home_agent.home_store import HouseholdStore
from home_agent.household_intake import HouseholdIntake


class IntakeTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = HouseholdStore(self.root / "home.db")
        self.now = datetime.fromisoformat("2027-02-02T15:20:00+08:00")
        self.service = HouseholdIntake(self.store, source="weixin", clock=lambda: self.now)
        self.item = dict(kind="item", item_name="备用电池", aliases=["干电池"])
        self.box = dict(kind="medicine", item_name="测试药盒", specification="5g×10袋",
                        expires_on="2028-08", location="药箱")
        self.package = dict(kind="pickup", station="东门驿站", code="A-01-0002")

    def save(self, *entries, **kw):
        return self.service.intake(dict(action="save", confirmed=True, entries=list(entries), **kw))

    def test_ordinal_correction_skip_and_same_photo_replay(self):
        entries = [self.item, dict(kind="item", item_name="玩具"), dict(kind="item", item_name="耳机")]
        data = self.service.intake(dict(action="preview", entries=entries, location="阳台高柜"))
        self.assertFalse(data["saved"])
        self.assertEqual([r["number"] for r in data["entries"]], [1, 2, 3])
        self.assertFalse(self.store.find_item_locations())
        entries[2].update(item_name="充电线", location="抽屉")
        saved = self.save(*entries, location="阳台高柜", omit=[2])
        self.assertEqual(saved["counts"]["new"], 2)
        self.assertEqual(saved["entries"][1], {"number": 2, "status": "omitted"})
        self.assertEqual(saved["entries"][2]["number"], 3)
        self.assertFalse(self.store.find_item_locations("玩具"))
        self.assertEqual(self.store.find_item_locations("干电池")[0]["location"], "阳台高柜")
        self.assertEqual(self.store.find_item_locations("充电线")[0]["location"], "抽屉")
        self.assertEqual(self.save(*entries, location="阳台高柜", omit=[2])["counts"]["unchanged"], 2)

    def test_preview_and_failed_atomic_save_no_partial_data(self):
        entries = [self.package, self.box, self.item]
        data = self.service.intake(dict(action="preview", entries=entries))
        self.assertIn("存放位置", data["entries"][-1]["issue"])
        self.assertEqual(data["counts"]["review"], 1)
        with self.assertRaisesRegex(ValueError, "第 3 项"):
            self.save(*entries)
        self.assertEqual(self.service.pickups({})["count"], 0)
        self.assertEqual(self.service.medicines({})["batches"], [])
        self.assertFalse(self.store.find_item_locations())

    def test_no_blind_overwrite_and_alias_preserves_manual_metadata(self):
        self.store.set_item_location("备用电池", "大柜", aliases=["干电池"], note="新旧分放")
        item = dict(kind="item", item_name="干电池", location="抽屉", aliases=["备用电源"])
        row, = self.service.intake(dict(action="preview", entries=[item]))["entries"]
        self.assertEqual((row["status"], row["previous_location"]), ("review", "大柜"))
        with self.assertRaisesRegex(ValueError, "原位置"):
            self.save(item)
        item["previous_location"] = row["previous_location"]
        self.store.set_item_location("备用电池", "别处", note="新旧分放")
        with self.assertRaisesRegex(ValueError, "原位置"):
            self.save(item)
        item["previous_location"] = "别处"
        self.assertEqual(self.save(item)["counts"]["updated"], 1)
        result, = self.store.find_item_locations()
        self.assertEqual(result["note"], "新旧分放")
        self.assertEqual(result["item_name"], "备用电池")
        self.assertEqual(set(result["aliases"]), {"干电池", "备用电源"})
        self.assertEqual(result["location"], "抽屉")
        self.store.delete_item_location("备用电池")
        with self.assertRaisesRegex(ValueError, "已删除"):
            self.save(item)

    def test_conflicting_positions_or_aliases_cannot_merge_unrelated_objects(self):
        with self.assertRaisesRegex(ValueError, "多个位置"):
            self.save(self.item, dict(kind="item", item_name="干电池", location="书桌"), location="抽屉")
        with self.assertRaisesRegex(ValueError, "别名"):
            self.save(self.item, dict(self.item, item_name="电筒"), location="抽屉")
        self.assertFalse(self.store.find_item_locations())

    def test_reject_unconfirmed_unstructured_or_malformed_values(self):
        for extra in ({}, {"confirmed": 1}, {"confirmed": True, "photo": "private"}):
            with self.assertRaises(ValueError):
                self.service.intake(dict(action="save", entries=[self.box], **extra))
        for omit in ([0], [2], [True], [1, 1], None):
            with self.assertRaises(ValueError):
                self.save(self.box, omit=omit)
        for bad in [dict(self.box, dosage="私人说明"), dict(self.box, expires_on="2027-02-29"),
                    dict(self.box, expires_on="2027-13"), dict(self.box, location=""),
                    dict(self.package, message="短信"), dict(self.package, deadline="周六"),
                    dict(self.package, code=123456), dict(self.package, station=" "),
                    dict(self.package, code="Q---00"), dict(self.package, code="验证码 0000"),
                    dict(self.package, code="ABC"), dict(self.package, code="0\n2"),
                    dict(self.item, note="私人原文"), dict(self.item, aliases="物品")]:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.save(bad, location="客厅")
        for entries in ([], [self.box] * 51):
            with self.assertRaises(ValueError):
                self.save(*entries)

    def test_medicine_expiry_precision_search_and_deletion(self):
        later = dict(self.box, expires_on="2028-12-01")
        other = dict(self.box, specification="10g×5袋", expires_on="")
        entries = [self.box, self.box, later, other]
        preview = self.service.intake(dict(action="preview", entries=entries))
        result = self.save(*entries)
        self.assertEqual(preview["counts"], result["counts"])
        self.assertEqual(result["counts"]["new"], 3)
        self.assertEqual(self.save(*entries)["counts"]["unchanged"], 4)
        self.assertEqual(len(self.store.find_item_locations()), 1)
        self.assertFalse(self.store.list_schedules())
        batches = self.service.medicines(dict(query="药箱"))["batches"]
        self.assertEqual([r["expires_on"] for r in batches], ["2028-08", "2028-12-01", ""])
        self.assertEqual(self.service.medicines(dict(query="10g×5"))["batches"], [batches[-1]])
        for n, row in enumerate(batches):
            delete = dict(action="delete", batch_id=row["batch_id"])
            self.assertTrue(self.service.medicines(delete)["deleted"])
            with self.assertRaises(ValueError):
                self.service.medicines(delete)
            self.assertEqual(bool(self.store.find_item_locations()), n < 2)

    def test_existing_item_survives_last_batch_and_item_removal_clears_labels(self):
        self.store.set_item_location("测试药盒", "药箱")
        box, = self.save(self.box)["entries"]
        self.service.medicines(dict(action="delete", batch_id=box["batch_id"]))
        self.assertEqual(len(self.store.find_item_locations()), 1)
        self.save(self.box)
        self.store.delete_item_location("测试药盒")
        self.assertFalse(self.service.medicines({})["batches"])

    def test_pickups_group_and_retain_zeros_across_channels(self):
        first = dict(self.package, station="东门 驿站", code="ａ－０１－０００２")
        dated = dict(self.package, deadline="2027-02-02T08:00:00Z")
        result = self.save(first, dated, self.package, dict(dated, station="西门驿站"))
        self.assertEqual([r["status"] for r in result["entries"]], ["new", "updated", "unchanged", "new"])
        hidden = self.service.pickups(dict(action="list"))
        self.assertEqual((hidden["count"], len(hidden["groups"])), (2, 2))
        self.assertNotIn("0002", json.dumps(hidden))
        shown = self.service.pickups(dict(action="list", station="东门驿站", include_codes=True))
        row, = shown["groups"][0]["pickups"]
        self.assertEqual((row["code"], row["deadline"]), ("A-01-0002", "2027-02-02T16:00"))
        self.assertEqual(self.service.pickups(dict(station="驿站"))["count"], 0)
        with self.assertRaisesRegex(ValueError, "不同截止"):
            self.save(dict(self.package, deadline="2027-02-03"))
        self.assertEqual(self.service.pickups(dict(station="东门驿站", include_codes=True)), shown)

    def test_today_and_overdue_do_not_drop_old_packages(self):
        self.save(dict(self.package, deadline="2027-02-03"),
                  dict(self.package, code="22", deadline="2027-02-03T09:45"))
        self.now += timedelta(days=1)
        self.save(dict(self.package, code="03"))
        self.assertEqual(self.service.pickups({})["count"], 3)
        self.assertEqual(self.service.pickups(dict(scope="arrived_today"))["count"], 1)
        due = self.service.pickups(dict(scope="due_today"))
        self.assertEqual(due["count"], 2)
        self.assertEqual([e["overdue"] for e in due["groups"][0]["pickups"]], [False, True])

    def test_just_one_station_then_single_and_concurrent_arrival(self):
        self.save(self.package, dict(self.package, code="03"), dict(self.package, station="东门驿站二店"))
        target = self.service.pickups(dict(station="东门驿站"))
        ids = [p["id"] for p in target["groups"][0]["pickups"]]
        new = self.save(dict(self.package, code="0004"))["entries"][0]["pickup_id"]
        result = self.service.pickups(dict(action="collect", pickup_ids=ids))
        self.assertEqual((result["count"], result["remaining"]), (2, 2))
        with self.assertRaisesRegex(ValueError, "未更改"):
            self.service.pickups(dict(action="collect", pickup_ids=[new, ids[0]]))
        self.assertEqual(self.service.pickups(dict(station="东门驿站"))["count"], 1)
        self.assertEqual(self.service.pickups(dict(action="collect", pickup_ids=[new]))["remaining"], 1)
        self.assertEqual(self.service.pickups({})["groups"][0]["station"], "东门驿站二店")
        for args in (dict(station=""), dict(pickup_ids=[]), dict(pickup_ids=[1, 1]), dict(pickup_ids=[True])):
            with self.assertRaises(ValueError):
                self.service.pickups(dict(action="collect", **args))

    def test_receipts_hide_code_and_prevent_replay_without_blocking_new_delivery(self):
        def close(action="collect"):
            row = self.save(self.package)["entries"][0]
            self.service.pickups(dict(action=action, pickup_ids=[row["pickup_id"]]))
            return row["pickup_id"]
        old = close()
        with self.store._connect() as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM household_pickups").fetchone()[0], 0)
            receipt, = conn.execute("SELECT * FROM collected_pickups").fetchall()
            self.assertEqual(set(receipt.keys()), {"fingerprint", "collected_at"})
            self.assertNotIn(self.package["code"], repr(tuple(receipt)))
        result = self.save(self.package)
        self.assertEqual(result["counts"]["collected"], 1)
        self.assertNotIn(self.package["code"], str(result))
        self.assertEqual(self.service.pickups({})["count"], 0)
        fresh = self.save(dict(self.package, new_delivery=True))["entries"][0]["pickup_id"]
        self.assertNotEqual(old, fresh)
        close("delete")
        close()
        self.now += timedelta(days=7)
        self.assertEqual(self.save(self.package)["counts"]["new"], 1)
        with self.store._connect() as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM collected_pickups").fetchone()[0], 0)

    def test_simultaneous_photos_deduplicate_across_wechat_accounts(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda _: self.save(self.box, self.package, self.item, location="抽屉"), range(8)))
        self.assertEqual(sum(r["counts"]["new"] for r in results), 3)
        self.assertEqual(len(self.store.find_item_locations()), 2)
        self.assertEqual(self.service.pickups({})["count"], 1)
        self.assertEqual(len(self.service.medicines({})["batches"]), 1)

    def test_mcp_roundtrip_and_guest_access_without_using_memory(self):
        ov = Mock()
        wx = HomeMcpService(self.store, actor="alice", source="weixin", family_notes=ov)
        mike = HomeMcpService(self.store, source="voice", family_notes=ov)
        args = dict(action="save", entries=[self.package, self.box], confirmed=True)
        self.assertIn("已核对", wx.call_tool("record_household_batch", args))
        self.assertIn("药箱", mike.call_tool("find_item_location", dict(query="测试药盒")))
        self.assertIn("2028-08", mike.call_tool("manage_medicine_batches", dict(action="list")))
        self.assertNotIn("0002", mike.call_tool("manage_pickups", dict(action="list")))
        self.assertIn("取件码 A-01-0002", mike.call_tool("manage_pickups", dict(action="list", include_codes=True)))
        self.store.set_guest_mode(True)
        for name, payload in (("record_household_batch", args), ("manage_pickups", {"action": "list"}),
                              ("manage_medicine_batches", {"action": "list"}), ("find_item_location", {}),
                              ("delete_item_location", {"item_name": "测试药盒"})):
            with self.assertRaisesRegex(ValueError, "访客模式"):
                mike.call_tool(name, payload)
        with self.assertRaisesRegex(ValueError, "访客模式"):
            HouseholdIntake(self.store, source="voice").pickups({})
        self.assertIn("2028-08", wx.call_tool("manage_medicine_batches", dict(action="list")))
        self.assertFalse(ov.mock_calls)
