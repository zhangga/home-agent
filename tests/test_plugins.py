"""Plugin switches, instance boundaries and old MCP processes. No real workspaces."""

import json
import select
import stat
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from home_agent.home_mcp import handle_rpc_message
from home_agent.home_mcp_setup import _home_mounted, mount_instance
from home_agent.home_store import HouseholdStore
from home_agent.mcp_config import config_path, entry, mounted
from home_agent.plugins import PluginError
from home_agent.plugins.manager import LAUNCHER, PluginManager
from home_agent.plugins.mcp import PluginService


class PluginTests(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(temp).resolve()
        self.db = self.root / "household.db"
        self.ovsa = self.root / "ovsa"
        self.ovsa.mkdir()
        self.agents = [
            dict(id="alice", channel="weixin", primaryRuntime="codex", displayName="小舟"),
            dict(id="homeagent", channel="home-voice", primaryRuntime="agy"),
        ]
        self.save_agents()
        self.manager = PluginManager("home_assistant", self.db, self.ovsa)
        self.run_action = self.manager.perform

    def save_agents(self):
        (self.ovsa / "config.json").write_text(json.dumps({"agents": self.agents}))

    def workspace(self, aid):
        return self.ovsa / "workspaces" / aid

    def grant(self, aid="alice"):
        self.run_action("enable", {})
        self.run_action("grant", {"instance": aid})
        key = self.manager.read()["grants"][aid]["id"]
        return self.enterContext(closing(PluginService(self.manager, aid, key)))

    def test_mounted_and_live_tools_are_distinct_without_polling(self):
        def alice():
            return self.manager.status()["instances"][0]
        service = self.grant()
        self.assertTrue(alice()["mounted"])
        self.assertFalse(alice()["connected"])
        self.assertTrue(service.list_tools())
        self.assertTrue(alice()["connected"])
        second = self.grant()
        self.assertTrue(second.list_tools())
        service.close()
        self.assertTrue(alice()["connected"])
        second.close()
        self.assertFalse(alice()["connected"])
        self.assertTrue(alice()["mounted"])
        self.run_action("disable", {})
        self.assertFalse(list(self.manager.directory.glob(".session-*")))

    def test_default_is_inert_and_does_not_import_ha(self):
        with patch("home_agent.plugins.manager.admin_agents", side_effect=AssertionError):
            self.assertFalse(self.manager.status()["enabled"])
            with self.assertRaises(PluginError):
                self.run_action("check", {})
        self.assertFalse(self.manager.directory.exists())
        self.assertFalse(self.db.exists())
        with self.assertRaises(PluginError):
            PluginManager("../custom", self.db, self.ovsa)
        source = (
            "import sys; from pathlib import Path; from home_agent.plugins.manager import PluginManager; "
            "PluginManager('home_assistant',Path(sys.argv[1]),Path(sys.argv[2])).status(); "
            "assert 'home_agent.plugins.home_assistant' not in sys.modules"
        )
        subprocess.run([sys.executable, "-B", "-c", source, str(self.db), str(self.ovsa)], check=True)

    def test_config_permissions_and_no_token_in_launch_status_or_errors(self):
        self.run_action("enable", {})
        self.run_action("configure", dict(mode="existing", url="https://ha.example", token="secret-token"))
        service = self.grant()
        for item, mode in [(self.manager.path, 0o600), (self.manager.directory, 0o700)]:
            self.assertEqual(stat.S_IMODE(item.stat().st_mode), mode)
        spec = entry(self.workspace("alice"), "codex", "home_assistant")
        self.assertNotIn("secret-token", str((self.manager.status(), spec)))
        with patch("home_agent.plugins.home_assistant.client.check", side_effect=ValueError("secret-token")):
            result = self.call(service)
        self.assertTrue(result["isError"])
        self.assertNotIn("secret-token", str(result))
        self.assertFalse(self.db.exists())

    def test_both_runtimes_coexist_with_family_review_and_user_entries(self):
        for aid, runtime, actor, source in (("alice", "codex", "alice", "weixin"),
                                            ("homeagent", "agy", "mike", "voice")):
            with self.subTest(runtime=runtime):
                ws = self.workspace(aid)
                config = config_path(ws, runtime)
                config.parent.mkdir(parents=True)
                if runtime == "codex":
                    config.write_text('# original\n[mcp_servers.weather]\ncommand = "weather"\n')
                else:
                    config.write_text('{"custom": true, "mcpServers":{"weather":{"command":"weather"}}}')
                self.assertFalse(_home_mounted(self.ovsa, aid, {"primaryRuntime": runtime}))
                options = dict(workspace=ws, runtime=runtime, actor=actor, source=source,
                               db_path=self.db, ovsa_dir=self.ovsa, launcher=self.root / "family")
                _, rules = mount_instance(**options)
                original_rules = rules.read_bytes()
                self.assertTrue(_home_mounted(self.ovsa, aid, {"primaryRuntime": runtime}))
                self.grant(aid)
                first = config.read_bytes()
                self.grant(aid)
                self.assertEqual(config.read_bytes(), first)
                mount_instance(**options)
                self.assertTrue(mounted(ws, runtime, "home_assistant"))
                self.run_action("revoke", {"instance": aid})
                self.assertFalse(mounted(ws, runtime, "home_assistant"))
                self.assertTrue(mounted(ws, runtime, "home_agent"))
                self.assertTrue(mounted(ws, runtime, "weather"))
                self.assertEqual(rules.read_bytes(), original_rules)
                if runtime == "codex":
                    self.assertIn("# original", config.read_text())
                    self.assertIn("disabled_tools", entry(ws, runtime, "personal_agent"))
                else:
                    self.assertTrue(json.loads(config.read_text())["custom"])

    def call(self, service, name="ha_status", arguments=None):
        return handle_rpc_message(service, dict(
            jsonrpc="2.0", id=1, method="tools/call", params=dict(name=name, arguments=arguments),
        ))["result"]

    @patch("home_agent.plugins.home_assistant.client.check")
    def test_only_status_and_immediate_revocation_in_existing_session(self, check):
        store = HouseholdStore(self.db)
        self.run_action("enable", {})
        self.run_action("configure", dict(mode="existing", url="https://ha.example", token="fake"))
        alice = self.grant()
        room = self.grant("homeagent")
        self.assertEqual([t["name"] for t in alice.list_tools()], ["ha_status"])
        self.assertIn("已就绪", self.call(alice)["content"][0]["text"])
        for name in ("call_service", "restart", "discover", "car_status", "ha_status"):
            self.assertTrue(self.call(alice, name, {"url": "https://other.example"})["isError"])
        self.assertEqual(check.call_count, 1)
        store.set_guest_mode(True)
        self.assertEqual(room.list_tools(), [])
        self.assertTrue(self.call(room)["isError"])
        self.assertTrue(alice.list_tools())
        store.set_guest_mode(False)
        self.run_action("revoke", {"instance": "alice"})
        self.assertEqual(alice.list_tools(), [])
        self.assertTrue(self.call(alice)["isError"])
        self.assertTrue(room.list_tools())
        self.run_action("disable", {})
        self.assertTrue(self.call(room)["isError"])
        self.assertFalse(self.manager.status()["instances"])
        self.assertFalse(mounted(self.workspace("homeagent"), "agy", "home_assistant"))
        self.run_action("enable", {})
        self.assertFalse(any(i["authorized"] for i in self.manager.status()["instances"]))
        fresh = self.grant()
        self.assertTrue(fresh.list_tools())
        self.assertTrue(self.call(alice)["isError"])
        self.assertEqual(check.call_count, 1)

    def test_invalid_target_shared_workspace_and_runtime_changes_fail_closed(self):
        alice = self.grant()
        for aid in ("not-in-roster", "../../alice", "", 123):
            with self.assertRaises(PluginError):
                self.run_action("grant", {"instance": aid})
        self.agents[1]["workspace"] = str(self.workspace("alice"))
        self.save_agents()
        self.assertFalse(alice.list_tools())
        with self.assertRaises(PluginError):
            self.grant("homeagent")
        self.agents[1].pop("workspace")
        self.agents[0]["primaryRuntime"] = "agy"
        self.save_agents()
        self.assertFalse(alice.list_tools())
        self.agents.clear()
        self.save_agents()
        self.run_action("disable", {})
        self.assertFalse(mounted(self.workspace("alice"), "codex", "home_assistant"))

    def test_revoke_during_authentication_prevents_the_second_ha_request(self):
        self.run_action("enable", {})
        self.run_action("configure", dict(mode="existing", url="https://ha.example", token="fake"))
        service = self.grant()

        def revoke(*args):
            self.run_action("revoke", {"instance": "alice"})
            return {"message": "API running."}

        with patch("home_agent.plugins.home_assistant.client._get", side_effect=revoke) as get:
            self.assertTrue(self.call(service)["isError"])
            get.assert_called_once_with("https://ha.example", "fake", "/api/")

    def test_edited_and_malformed_configs_are_never_clobbered(self):
        path = config_path(self.workspace("alice"), "codex")
        path.parent.mkdir(parents=True)
        for initial in ('[mcp_servers.home_assistant]\ncommand="mine"\n', "[broken"):
            path.write_text(initial)
            with self.assertRaises(PluginError):
                self.grant()
            self.assertEqual(path.read_text(), initial)
        path.write_text("")
        old = self.grant()
        initial = path.read_text()
        path.write_text(initial + "enabled = false\n")
        self.assertFalse(old.list_tools())
        result = self.run_action("disable", {})
        self.assertTrue(result["instances"][0]["cleanup"])
        self.assertFalse(self.manager.read()["grants"]["alice"]["active"])
        self.assertEqual(path.read_text(), initial + "enabled = false\n")
        path.write_text(initial)
        self.assertTrue(self.call(old)["isError"])
        self.assertFalse(self.run_action("disable", {})["instances"])

    def test_invalid_plugin_settings_and_missing_guest_state_deny_mcp(self):
        room = self.grant("homeagent")
        self.assertFalse(room.list_tools())
        self.assertFalse(self.db.exists())
        self.manager.path.write_text('{"enabled": "true"}')
        self.assertTrue(self.call(room)["isError"])
        with self.assertRaises(PluginError):
            self.run_action("enable", {})
        self.assertEqual(self.manager.path.read_text(), '{"enabled": "true"}')

    def test_cli_and_launched_stdio_use_only_the_selected_instance(self):
        if not (LAUNCHER.parents[1] / ".venv" / "bin" / "python").exists():
            self.skipTest("requires project virtualenv")
        grant = self.grant()
        config = entry(self.workspace("alice"), "codex", "home_assistant")
        self.assertIn(grant.grant_id, config["args"])
        cli = [str(LAUNCHER), "--db", str(self.db), "--ovsa-dir", str(self.ovsa), "home_assistant"]
        with subprocess.Popen([config["command"], *config["args"]], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, text=True) as proc:
            def rpc(method, **params):
                proc.stdin.write(json.dumps(dict(jsonrpc="2.0", id=1, method=method, params=params)) + "\n")
                proc.stdin.flush()
                self.assertTrue(select.select([proc.stdout], [], [], 5)[0])
                return json.loads(proc.stdout.readline())["result"]

            self.assertEqual(rpc("initialize")["serverInfo"]["name"], "home_assistant")
            self.assertEqual([t["name"] for t in rpc("tools/list")["tools"]], ["ha_status"])
            status = subprocess.run([*cli, "status"], check=True, timeout=10, capture_output=True, text=True)
            self.assertTrue(json.loads(status.stdout)["instances"][0]["connected"])
            subprocess.run([*cli, "disable"], check=True, timeout=10, capture_output=True)
            self.assertFalse(rpc("tools/list")["tools"])
            self.assertTrue(rpc("tools/call", name="ha_status", arguments={})["isError"])
            proc.stdin.close()
            self.assertEqual(proc.wait(timeout=5), 0)
