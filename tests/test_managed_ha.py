"""Controlled fake Docker engine. Never execute Docker or bind a host port."""

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from home_agent.plugins import PluginError
from home_agent.plugins.home_assistant import managed
from home_agent.plugins.manager import PluginManager


class ManagedTests(unittest.TestCase):
    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.manager = PluginManager("home_assistant", base / "household.db", base / "ovsa")
        self.act = self.manager.perform
        self.commands = []
        self.running = "absent"
        self.cid = "a" * 64
        self.endpoint = "unix:///var/run/docker.sock"
        self.owner = None
        self.binding = "127.0.0.1"
        self.enterContext(patch.object(managed.shutil, "which", return_value="/fake/docker"))
        self.enterContext(patch.object(managed.subprocess, "run", side_effect=self.fake_docker))
        self.port = self.enterContext(patch.object(managed.socket, "socket"))
        self.enterContext(patch.dict(os.environ, DOCKER_HOST="tcp://other-host", COMPOSE_FILE="/elsewhere",
                                     HOME_AGENT_HA_PORT="9999", TEST_SECRET="private-value"))
        self.act("enable", {})
        self.target = dict(mode="managed", port=28123, token="fake-token")
        self.act("configure", self.target)
        self.config = self.manager.read()["config"]
        self.ha = managed.ManagedHA(self.manager.directory, self.config)

    def fake_docker(self, argv, *, env, cwd, timeout, **options):
        self.assertEqual(argv[:3], ["/fake/docker", "--context", managed.CONTEXT])
        self.assertNotIn("DOCKER_HOST", env)
        self.assertNotIn("COMPOSE_FILE", env)
        self.assertNotIn("TEST_SECRET", env)
        self.assertNotIn("fake-token", str((argv, env)))
        self.assertEqual(env["HOME_AGENT_HA_PORT"], "28123")
        self.assertEqual(cwd, managed.COMPOSE.parent)
        self.assertIs(options["stdin"], subprocess.DEVNULL)
        args = argv[3:]
        self.commands.append(args)
        out = ""
        if args[0] == "context":
            out = self.endpoint
        elif args[0] == "ps":
            self.assertIn("label=com.docker.compose.project=" + self.ha.project, args)
            out = "" if self.running == "absent" else self.cid
        elif args[0] == "compose":
            self.assertEqual(args[1:7], ["--env-file", os.devnull, "-p", self.ha.project, "-f", str(managed.COMPOSE)])
            self.assertEqual(args[7:], ["up", "-d", "--no-recreate", "homeassistant"])
            self.assertTrue(self.ha.volume.is_dir())
            self.assertEqual(str(self.ha.volume), env["HOME_AGENT_HA_CONFIG"])
            self.running = "running"
        elif args[:2] == ["container", "inspect"]:
            self.assertEqual(args[-1], self.cid)
            out = "\n".join([self.running, self.owner or self.ha.owner, self.ha.project,
                             "homeassistant", managed.IMAGE,
                             json.dumps({"8123/tcp": [{"HostIp": self.binding, "HostPort": "28123"}]}),
                             json.dumps([{"Type": "bind", "Destination": "/config", "Source": str(self.ha.volume)}])])
        elif args[0] == "container" and args[1] in ("start", "stop", "restart"):
            self.assertEqual(args[-1], self.cid)
            if args[1] != "start":
                self.assertEqual(args[2:4], ["--time", "60"])
                self.assertGreater(timeout, 60)
            self.running = "exited" if args[1] == "stop" else "running"
        else:
            self.fail(f"Unexpected Docker action {args!r}")
        return SimpleNamespace(returncode=0, stdout=out)

    def test_only_explicit_start_creates_dedicated_instance_disable_does_not_stop_it(self):
        self.assertEqual(self.manager.status()["settings"]["url"], "http://127.0.0.1:28123")
        self.assertEqual(self.commands, [])
        self.assertEqual(self.act("inspect", {})["container"], "absent")
        self.assertFalse(self.ha.volume.exists())
        self.assertEqual(self.act("start", {})["container"], "running")
        self.assertEqual(self.act("start", {})["container"], "running")
        marker = self.ha.volume / "marker"
        marker.write_text("keep")
        for action in ("restart", "stop"):
            with self.assertRaises(PluginError):
                self.act(action, {"confirm": "false"})
        self.act("restart", {"confirm": True})
        with self.assertRaises(PluginError):
            self.act("configure", {"mode": "existing", "url": "http://localhost:8123"})
        count = len(self.commands)
        self.act("disable", {})
        self.assertEqual(len(self.commands), count)
        self.assertEqual(self.running, "running")
        for action in ("start", "restart", "check", "discover"):
            with self.assertRaises(PluginError):
                self.act(action, {"confirm": True})
        self.assertEqual(self.act("stop", {"confirm": True})["container"], "exited")
        self.act("enable", {})
        self.assertEqual(self.running, "exited")
        self.act("start", {})
        self.assertEqual(self.running, "running")
        self.assertEqual(marker.read_text(), "keep")
        self.assertEqual(sum(c[0] == "compose" for c in self.commands), 1)
        self.assertFalse(any("down" in cmd or "rm" in cmd for cmd in self.commands))

    def test_switch_after_stop_preserves_owner_and_does_not_reuse_token(self):
        self.act("start", {})
        self.act("stop", {"confirm": True})
        original = self.ha.owner
        external = self.act("configure", {"mode": "existing", "url": "https://home.example"})
        self.assertFalse(external["settings"]["hasToken"])
        with self.assertRaises(PluginError):
            self.act("start", {})
        with self.assertRaises(PluginError):
            self.act("configure", {"mode": "managed", "port": 21111})
        self.act("configure", {"mode": "managed", "port": 28123})
        self.assertEqual(self.manager.read()["config"]["owner"], original)
        self.assertEqual(self.act("inspect", {})["container"], "exited")

    def test_fail_closed_for_foreign_containers_ambiguous_ids_and_remote_engines(self):
        self.running = "running"
        with patch("home_agent.plugins.home_assistant.client.check") as check:
            for attr, value in (("owner", "unrelated"), ("binding", "0.0.0.0"),
                                ("cid", "f" * 64 + "\n" + self.cid), ("endpoint", "tcp://remote:2376")):
                with self.subTest(attr=attr), patch.object(self, attr, value):
                    for action in ("start", "stop", "restart", "check"):
                        with self.assertRaises(PluginError):
                            self.act(action, {"confirm": True})
            check.assert_not_called()
        self.assertFalse(any(c[0] == "compose" or c[0] == "container" and c[1] != "inspect" for c in self.commands))

    def test_busy_port_or_missing_engine_never_launches_or_probes_ha(self):
        with patch("home_agent.plugins.home_assistant.client.check") as check:
            with self.assertRaises(PluginError):
                self.act("check", {})
            check.assert_not_called()
        self.port.return_value.__enter__.return_value.bind.side_effect = OSError("busy")
        with self.assertRaisesRegex(PluginError, "端口"):
            self.act("start", {})
        self.assertFalse(self.ha.volume.exists())
        with patch.object(managed.shutil, "which", return_value=None), self.assertRaisesRegex(PluginError, "Docker"):
            self.act("start", {})
        self.assertFalse(any(c[0] == "compose" for c in self.commands))
        with patch.object(managed.subprocess, "run", side_effect=subprocess.TimeoutExpired(["private"], 1)):
            with self.assertRaisesRegex(PluginError, "超时"):
                self.act("start", {})

    def test_no_port_or_project_injection_or_unconfirmed_shutdown(self):
        for port in (False, 8765, 8766, 12345, 65536, 22, "8123:9999"):
            with self.assertRaises(PluginError):
                self.act("configure", {"mode": "managed", "port": port})
        with self.assertRaises(PluginError):
            managed.ManagedHA(self.manager.directory, dict(self.config, owner="../../elsewhere"))
        self.assertIn("image: " + managed.IMAGE, managed.COMPOSE.read_text())
        self.assertEqual(self.commands, [])

    def test_existing_ha_can_be_selected_after_a_port_conflict(self):
        self.port.return_value.__enter__.return_value.bind.side_effect = OSError("busy")
        with self.assertRaises(PluginError):
            self.act("start", {})
        result = self.act("configure", {"mode": "existing", "url": "http://127.0.0.1:28123"})
        self.assertEqual(result["settings"]["mode"], "existing")
        self.assertFalse(result["settings"]["hasToken"])
        self.assertNotIn("owner", self.manager.read()["config"])

    def test_provisioning_lock_does_not_block_revocation(self):
        with self.manager._edit(".service.lock"):
            with self.assertRaisesRegex(PluginError, "更新"):
                self.act("start", {})
            self.assertFalse(self.act("disable", {})["enabled"])
