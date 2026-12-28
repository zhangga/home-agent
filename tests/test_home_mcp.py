"""Tests for the deterministic household store, delivery dispatcher, and home-mcp."""

from __future__ import annotations

import io
import json
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from home_agent.home_delivery import HouseholdDispatcher, leave_owner_notice, play_next_room_relay
from home_agent.home_mcp import HomeMcpService, handle_rpc_message, serve_stdio
from home_agent.home_mcp_setup import mount_instance
from home_agent.home_store import HouseholdStore, compute_next_occurrence, is_in_quiet_hours

TZ8 = timezone(timedelta(hours=8))


class HomeMcpTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.db = self.root / "household.db"
        self.ovsa = self.root / "ovsa"
        (self.ovsa / "data" / "alice").mkdir(parents=True)
        (self.ovsa / "data" / "bob").mkdir(parents=True)
        self.store = HouseholdStore(self.db)
        self.store.upsert_member("dad", "爸爸", role="parent", aliases=["老公", "小舟"], instance_id="alice", voice_id="A")
        self.store.upsert_member("mom", "妈妈", role="parent", aliases=["老婆", "小岚"], instance_id="bob", voice_id="B")
        self.store.upsert_member("kid", "小明", role="child", aliases=["宝宝", "孩子"], instance_id=None, voice_id=None)
        self.spoken: list[str] = []
        self.dispatcher = HouseholdDispatcher(
            self.store,
            ovsa_dir=self.ovsa,
            weixin_timeout_s=20.0,
            on_room_announce=self.spoken.append,
        )

    def tearDown(self) -> None:
        self.dispatcher.stop()
        self._tmp.cleanup()

    def test_arbitrary_item_locations_overwrite_and_delete(self) -> None:
        mike = HomeMcpService(self.store, self.dispatcher, actor="mike", source="voice")
        dad = HomeMcpService(self.store, self.dispatcher, actor="alice", source="weixin")

        mike.call_tool("set_item_location", {
            "item_name": "孩子医保卡",
            "location": "书房抽屉",
            "aliases": ["医保卡", "社保卡"],
            "note": "蓝色卡套",
        })
        res = dad.call_tool("find_item_location", {"query": "医保卡"})
        self.assertIn("书房抽屉", res)

        # Updating by alias overwrites the same item and clears stale note if omitted
        dad.call_tool("set_item_location", {"item_name": "医保卡", "location": "主卧床头柜"})
        items = self.store.find_item_locations("孩子医保卡")
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["location"], "主卧床头柜")
        self.assertEqual(items[0]["note"], "")
        self.assertNotIn("书房抽屉", mike.call_tool("find_item_location", {"query": "医保卡"}))

        # Deleting removes completely without falling back to an older location
        mike.call_tool("delete_item_location", {"item_name": "医保卡"})
        self.assertEqual(self.store.find_item_locations("医保卡"), [])

    def test_shared_lists_add_dedup_check_and_clear(self) -> None:
        mike = HomeMcpService(self.store, self.dispatcher, actor="mike", source="voice")
        mom = HomeMcpService(self.store, self.dispatcher, actor="bob", source="weixin")

        mike.call_tool("add_list_items", {"items": ["鸡蛋", {"content": "牛奶", "quantity": "2盒"}]})
        # Duplicate unchecked item updates quantity rather than duplicating
        mom.call_tool("add_list_items", {"items": [{"content": "牛奶", "quantity": "3盒"}, "西红柿"]})
        lists = self.store.get_lists(list_name="买菜清单")
        self.assertEqual(len(lists["买菜清单"]), 3)
        milk = [x for x in lists["买菜清单"] if x["content"] == "牛奶"][0]
        self.assertEqual(milk["quantity"], "3盒")

        mom.call_tool("update_list_items", {"action": "check", "list_name": "买菜清单", "contents": ["鸡蛋", "牛奶"]})
        remaining = self.store.get_lists(list_name="买菜清单", include_checked=False)
        self.assertEqual([x["content"] for x in remaining["买菜清单"]], ["西红柿"])

        mom.call_tool("update_list_items", {"action": "clear_checked", "list_name": "买菜清单"})
        all_items = self.store.get_lists(list_name="买菜清单", include_checked=True)
        self.assertEqual([x["content"] for x in all_items["买菜清单"]], ["西红柿"])

    def test_recurring_schedule_fires_and_advances(self) -> None:
        base = datetime(2026, 12, 28, 9, 0, 0, tzinfo=TZ8)  # Monday
        sched = self.store.upsert_schedule(
            "带孩子上编程课",
            kind="reminder",
            due_at=base.isoformat(),
            recurrence="weekly",
            recurrence_rule="MON,WED",
            target_member="妈妈",
            channel="auto",
        )
        self.assertEqual(sched["target_member_id"], "mom")

        # Tick before due -> nothing fires
        c0 = self.dispatcher.tick(base - timedelta(minutes=1))
        self.assertEqual(c0["schedules_fired"], 0)

        # Tick at due -> fires and advances to Wednesday 2026-12-30 09:00
        c1 = self.dispatcher.tick(base)
        self.assertEqual(c1["schedules_fired"], 1)
        self.assertEqual(c1["relays_dispatched"], 1)

        updated = self.store.list_schedules(query="编程课")[0]
        self.assertEqual(updated["next_notify_at"], datetime(2026, 12, 30, 9, 0, 0, tzinfo=TZ8).isoformat())

        # Check owner-notice file was written to mom's standard SuperAgent instance
        notices = list((self.ovsa / "data" / "bob" / "owner-notices").glob("*.json"))
        self.assertEqual(len(notices), 1)
        payload = json.loads(notices[0].read_text(encoding="utf-8"))
        self.assertEqual(payload["version"], 1)
        self.assertIn("带孩子上编程课", payload["text"])

        # Simulate SuperAgent OwnerNoticeInbox consuming & deleting the file
        notices[0].unlink()
        c2 = self.dispatcher.tick(base + timedelta(seconds=10))
        self.assertEqual(c2["weixin_confirmed"], 1)
        self.assertEqual(self.store.list_recent_relays(limit=1)[0]["status"], "delivered_weixin")

    def test_five_second_cancelable_voice_relay(self) -> None:
        t0 = datetime(2026, 12, 28, 18, 0, 0, tzinfo=TZ8)
        relay = self.store.create_relay(
            sender_id="dad",
            sender_name="爸爸",
            recipient_id="mom",
            recipient_name="妈妈",
            message="今晚不用做饭了",
            delay_seconds=5.0,
            now=t0,
        )
        # 2 seconds later: still pending, not dispatched
        self.dispatcher.tick(t0 + timedelta(seconds=2))
        self.assertEqual(list((self.ovsa / "data" / "bob").rglob("*.json")), [])

        # Cancelled within 5 seconds -> never sent
        cancelled = self.store.cancel_relay(sender_id="dad")
        self.assertEqual(cancelled["id"], relay["id"])
        self.assertEqual(cancelled["status"], "cancelled")

        self.dispatcher.tick(t0 + timedelta(seconds=10))
        self.assertEqual(list((self.ovsa / "data" / "bob").rglob("*.json")), [])

        # Second relay not cancelled -> dispatched after 5 seconds
        relay2 = self.store.create_relay(
            sender_id="dad",
            sender_name="爸爸",
            recipient_id="mom",
            recipient_name="妈妈",
            message="买点水果回来",
            delay_seconds=5.0,
            now=t0,
        )
        self.dispatcher.tick(t0 + timedelta(seconds=5))
        notices = list((self.ovsa / "data" / "bob" / "owner-notices").glob("*.json"))
        self.assertEqual(len(notices), 1)
        data = json.loads(notices[0].read_text(encoding="utf-8"))
        self.assertIn("爸爸说：买点水果回来", data["text"])
        self.assertEqual(self.store.list_recent_relays(limit=1)[0]["id"], relay2["id"])

    def test_weixin_timeout_falls_back_to_room_and_respects_quiet_hours(self) -> None:
        daytime = datetime(2026, 12, 28, 15, 0, 0, tzinfo=TZ8)
        relay = self.store.create_relay(
            sender_id="dad",
            sender_name="爸爸",
            recipient_id="mom",
            recipient_name="妈妈",
            message="门禁卡放玄关了",
            delay_seconds=0.0,
            fallback_to_room=True,
            now=daytime,
        )
        self.dispatcher.tick(daytime)
        notices = list((self.ovsa / "data" / "bob" / "owner-notices").glob("*.json"))
        self.assertEqual(len(notices), 1)

        # Notice file not consumed after 25s -> cleaned up & announced in living room
        res = self.dispatcher.tick(daytime + timedelta(seconds=25))
        self.assertEqual(res["room_fallbacks"], 1)
        self.assertFalse(notices[0].exists())
        self.assertEqual(self.spoken, [])
        self.assertEqual(self.store.list_recent_relays(limit=1)[0]["status"], "queued_room")

        def play(text):
            self.spoken.append(text)
            return "客厅音箱"

        play_next_room_relay(self.store, play, now=daytime + timedelta(seconds=26))
        self.assertEqual(len(self.spoken), 1)
        self.assertIn("提醒妈妈", self.spoken[0])
        self.assertEqual(self.store.list_recent_relays(limit=1)[0]["status"], "played_room")

        # Quiet hours (23:00): child without WeChat instance should NOT trigger room announcement
        night = datetime(2026, 12, 28, 23, 0, 0, tzinfo=TZ8)
        self.assertTrue(is_in_quiet_hours(night))
        self.store.create_relay(
            sender_id="dad",
            sender_name="爸爸",
            recipient_id="kid",
            recipient_name="小明",
            message="早点睡",
            delay_seconds=0.0,
            fallback_to_room=True,
            now=night,
        )
        self.dispatcher.tick(night)
        latest = self.store.list_recent_relays(limit=1)[0]
        self.assertEqual(latest["status"], "failed")
        self.assertIn("免打扰", latest["detail"])
        self.assertEqual(len(self.spoken), 1)

    def test_send_self_card_from_voice(self) -> None:
        mike = HomeMcpService(self.store, self.dispatcher, actor="mike", source="voice")
        out = mike.call_tool("send_family_message", {
            "recipient": "self",
            "sender": "爸爸",
            "message": "买菜清单：牛奶、鸡蛋",
        })
        self.assertIn("queued_weixin", out)
        notices = list((self.ovsa / "data" / "alice" / "owner-notices").glob("*.json"))
        self.assertEqual(len(notices), 1)
        payload = json.loads(notices[0].read_text(encoding="utf-8"))
        # Self card should not add "家庭传话 · 爸爸说：" prefix
        self.assertEqual(payload["text"], "买菜清单：牛奶、鸡蛋")

    def test_mcp_jsonrpc_protocol_including_stringified_arguments(self) -> None:
        service = HomeMcpService(self.store, self.dispatcher, actor="alice", source="weixin")
        req_lines = "\n".join([
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}}),
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}),
            # Antigravity-style stringified JSON arguments
            json.dumps({
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "set_item_location",
                    "arguments": json.dumps({"item_name": "备用电池", "location": "电视柜左抽屉"}),
                },
            }),
            json.dumps({
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "find_item_location", "arguments": {"query": "电池"}},
            }),
        ]) + "\n"
        out = io.StringIO()
        serve_stdio(service, stdin=io.StringIO(req_lines), stdout=out)
        responses = [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]
        self.assertEqual([r["id"] for r in responses], [1, 2, 3, 4])
        self.assertEqual(responses[0]["result"]["serverInfo"]["name"], "home-mcp")
        self.assertGreaterEqual(len(responses[1]["result"]["tools"]), 14)
        self.assertIn("电视柜左抽屉", responses[3]["result"]["content"][0]["text"])

    def test_launcher_script_stdio_smoke(self) -> None:
        repo = Path(__file__).resolve().parents[1]
        launcher = repo / "scripts" / "home-mcp.sh"
        proc = subprocess.run(
            [str(launcher), "--db", str(self.db), "--ovsa-dir", str(self.ovsa), "--actor", "alice", "--no-dispatcher"],
            input=json.dumps({"jsonrpc": "2.0", "id": 9, "method": "ping"}) + "\n",
            text=True,
            capture_output=True,
            check=True,
            timeout=10,
        )
        reply = json.loads(proc.stdout.strip())
        self.assertEqual(reply, {"jsonrpc": "2.0", "id": 9, "result": {}})

    def test_monthly_and_weekdays_recurrence(self) -> None:
        jan31 = datetime(2026, 1, 31, 10, 0, tzinfo=TZ8)
        feb = compute_next_occurrence(jan31, "monthly", "day=31")
        self.assertEqual(feb, datetime(2026, 2, 28, 10, 0, tzinfo=TZ8))
        fri = datetime(2026, 12, 25, 8, 0, tzinfo=TZ8)
        mon = compute_next_occurrence(fri, "weekdays")
        self.assertEqual(mon.weekday(), 0)
        self.assertEqual(mon.date().isoformat(), "2026-12-28")

    def test_mount_instance_agy_and_codex(self) -> None:
        launcher = Path(__file__).resolve().parents[1] / "scripts" / "home-mcp.sh"
        agy_ws = self.root / "ws-agy"
        (agy_ws / ".agents").mkdir(parents=True)
        (agy_ws / ".agents" / "mcp_config.json").write_text(
            json.dumps({"mcpServers": {"other": {"command": "echo"}}}), encoding="utf-8"
        )
        mount_instance(
            workspace=agy_ws,
            runtime="agy",
            actor="alice",
            source="weixin",
            db_path=self.db,
            ovsa_dir=self.ovsa,
            launcher=launcher,
        )
        merged = json.loads((agy_ws / ".agents" / "mcp_config.json").read_text(encoding="utf-8"))
        self.assertIn("other", merged["mcpServers"])
        self.assertIn("home_agent", merged["mcpServers"])
        self.assertTrue((agy_ws / ".agents" / "rules" / "home-agent.md").is_file())

        codex_ws = self.root / "ws-codex"
        codex_ws.mkdir()
        mount_instance(
            workspace=codex_ws,
            runtime="codex",
            actor="mike",
            source="voice",
            db_path=self.db,
            ovsa_dir=self.ovsa,
            launcher=launcher,
        )
        # Re-running is idempotent and does not duplicate [mcp_servers.home_agent]
        mount_instance(
            workspace=codex_ws,
            runtime="codex",
            actor="mike",
            source="voice",
            db_path=self.db,
            ovsa_dir=self.ovsa,
            launcher=launcher,
        )
        toml_text = (codex_ws / ".codex" / "config.toml").read_text(encoding="utf-8")
        self.assertEqual(toml_text.count("[mcp_servers.home_agent]"), 1)
        self.assertIn("interim=true", (codex_ws / "AGENTS.md").read_text(encoding="utf-8"))

    def test_stock_superagent_owner_notice_inbox_consumes_notice(self) -> None:
        owner_notices_mjs = Path.home() / ".ov-superagent/current/packages/daemon/src/owner-notices.mjs"
        node_bin = Path.home() / ".ov-superagent/current/bin/node"
        if not owner_notices_mjs.is_file():
            self.skipTest("SuperAgent 0.6.0 not installed locally")
        node = str(node_bin) if node_bin.is_file() else "node"

        notice_path = leave_owner_notice(
            self.ovsa,
            "bob",
            notice_id="home-relay-rl_1234abcd",
            kind="family_relay",
            text="家庭传话 · 爸爸说：今晚不用做饭了",
        )
        self.assertTrue(notice_path.is_file())

        script = f"""
import {{ pathToFileURL }} from 'node:url';
const {{ OwnerNoticeInbox }} = await import(pathToFileURL({json.dumps(str(owner_notices_mjs))}).href);
const delivered = [];
const inbox = new OwnerNoticeInbox({{
  dir: {json.dumps(str(notice_path.parent))},
  actions: {{ async notifyOwnerOf(id, text, purpose) {{ delivered.push({{ id, text, purpose }}); return {{ ok: true }}; }} }},
  logger: {{ info(){{}}, warn(){{}}, error(){{}}, debug(){{}} }},
}});
await inbox.deliver();
console.log(JSON.stringify(delivered));
"""
        proc = subprocess.run([node, "--input-type=module", "-e", script], text=True, capture_output=True, check=True)
        delivered = json.loads(proc.stdout.strip())
        self.assertEqual(len(delivered), 1)
        self.assertEqual(delivered[0]["id"], "home-relay-rl_1234abcd")
        self.assertEqual(delivered[0]["text"], "家庭传话 · 爸爸说：今晚不用做饭了")
        self.assertEqual(delivered[0]["purpose"], "owner-notice:family_relay")
        self.assertFalse(notice_path.exists())


if __name__ == "__main__":
    unittest.main()
