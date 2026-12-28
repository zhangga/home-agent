"""Only temporary plists, a fake launchd, and mocked loopback endpoints."""

import io
import itertools
import os
import plistlib
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from home_agent import admin_service as service


class AdminServiceTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = self.home / "home & agent"
        self.path = self.home / "Library/LaunchAgents" / f"{service.LABEL}.plist"
        self.path.parent.mkdir(parents=True)
        self.enterContext(patch.dict(os.environ, HOME_AGENT_UDP_PORT="41234"))
        self.original = service._install_config(self.root, self.home)
        self.original["ProgramArguments"].extend(["--no-ov", "--require-speakers"])
        self.original["EnvironmentVariables"]["CUSTOM"] = "keep this"
        self.original["Nice"] = 3
        self.path.write_bytes(plistlib.dumps(self.original, fmt=plistlib.FMT_BINARY))
        self.old = self.path.read_bytes()
        self.loaded = True
        self.fail_boots = 0
        self.changes = []
        self.live = f"\tpath = {self.path}\n\tworking directory = {self.root}\n\tpid = 555\n"
        self.dist = self.root / "web/dist"
        (self.dist / "assets").mkdir(parents=True)
        (self.dist / "index.html").write_text('<script src="/assets/app.js"></script>')
        (self.dist / "assets/app.js").write_text("void 0")
        self.enterContext(patch.object(sys, "stderr", io.StringIO()))
        self.run = self.enterContext(patch.object(subprocess, "run", side_effect=self.fake_process))
        self.sock = self.enterContext(patch.object(service.socket, "socket"))
        self.conn = self.enterContext(patch.object(service.http.client, "HTTPConnection"))
        self.response = self.conn.return_value.getresponse.return_value
        self.response.status = 200
        self.response.read.return_value = b'{"ok":true}'
        self.enterContext(patch.object(service.time, "sleep"))
        self.enterContext(patch.object(service.time, "monotonic", side_effect=itertools.count(0, 4)))

    def fake_process(self, args, **kwargs):
        if args[0] == "/usr/sbin/lsof":
            self.assertIn("555", args)
            self.assertTrue("-iUDP:41234" in args or "-iTCP:8765" in args)
            return subprocess.CompletedProcess(args, 0)
        self.assertEqual(args[0], "launchctl")
        if args[1] == "print":
            self.assertEqual(args[2:], [service.TARGET])
            return subprocess.CompletedProcess(args, 0 if self.loaded else 113, self.live)
        self.changes.append(args[1])
        if args[1] == "bootout":
            self.assertEqual(args[2:], [service.TARGET])
            self.loaded = False
        else:
            self.assertEqual(args[1:], ["bootstrap", service.DOMAIN, str(self.path)])
            if self.fail_boots:
                self.fail_boots -= 1
                return subprocess.CompletedProcess(args, 5)
            self.loaded = True
        return subprocess.CompletedProcess(args, 0)

    def manage(self, action):
        return service.manage(action, root=self.root, home=self.home)

    def test_enable_and_disable_are_reversible_and_idempotent(self):
        self.assertIn(service.URL, self.manage("admin"))
        updated = plistlib.loads(self.path.read_bytes())
        self.assertEqual(updated["ProgramArguments"][-2:], ["--admin-port", "8765"])
        del updated["ProgramArguments"][-2:]
        self.assertEqual(updated, self.original)
        self.conn.assert_called_once_with("127.0.0.1", 8765, timeout=1)
        self.conn.return_value.request.assert_called_once_with("GET", "/api/health")
        self.manage("admin")
        self.assertEqual(self.conn.call_count, 2)
        self.assertEqual(self.changes, ["bootout", "bootstrap"])
        (self.dist / "index.html").unlink()
        self.manage("no-admin")
        self.manage("no-admin")
        self.assertEqual(self.changes, ["bootout", "bootstrap"] * 2)
        self.assertEqual(plistlib.loads(self.path.read_bytes()), self.original)

    def test_admin_upgrades_legacy_audio_scheduling_once_without_changing_arguments(self):
        legacy = self.original.copy()
        legacy.pop("ProcessType", None)
        legacy["ProgramArguments"] = [*legacy["ProgramArguments"], "--admin-port", "8765"]
        self.path.write_bytes(plistlib.dumps(legacy))
        self.manage("admin")
        self.assertEqual(plistlib.loads(self.path.read_bytes()), {**legacy, "ProcessType": "Interactive"})
        self.manage("admin")
        self.assertEqual(self.changes, ["bootout", "bootstrap"])

    def test_admin_preserves_explicit_launch_policy(self):
        self.original["ProcessType"] = "Adaptive"
        self.path.write_bytes(plistlib.dumps(self.original))
        self.manage("admin")
        self.assertEqual(plistlib.loads(self.path.read_bytes())["ProcessType"], "Adaptive")

    def test_missing_assets_dependencies_or_busy_port_never_stop_audio(self):
        self.sock.return_value.__enter__.return_value.bind.side_effect = OSError("busy")
        with self.assertRaisesRegex(RuntimeError, "8765"):
            self.manage("admin")
        with patch.dict(sys.modules, websockets=None), self.assertRaisesRegex(RuntimeError, "依赖"):
            self.manage("admin")
        (self.dist / "assets/app.js").unlink()
        with self.assertRaisesRegex(RuntimeError, "资源"):
            self.manage("admin")
        self.assertFalse(self.changes)
        self.assertEqual(self.path.read_bytes(), self.old)

    def test_uninstalled_or_foreign_agent_is_untouched(self):
        self.loaded = False
        with self.assertRaisesRegex(RuntimeError, "service.sh install"):
            self.manage("admin")
        self.loaded = True
        self.live = self.live.replace("working directory = ", "working directory = /elsewhere")
        with self.assertRaisesRegex(RuntimeError, "当前项目"):
            self.manage("admin")
        self.assertFalse(self.changes)
        self.assertEqual(self.path.read_bytes(), self.old)

    def test_unhealthy_admin_rolls_back_original_plist_and_restarts_audio(self):
        self.response.read.return_value = b'{"ok": false}'
        with self.assertRaisesRegex(RuntimeError, "健康检查超时.*已恢复"):
            self.manage("admin")
        self.assertEqual(self.changes, ["bootout", "bootstrap"] * 2)
        self.assertEqual(self.path.read_bytes(), self.old)
        self.assertTrue(self.loaded)

    def test_bootstrap_failure_and_rollback_failure_are_reported(self):
        self.fail_boots = 1
        with self.assertRaisesRegex(RuntimeError, "bootstrap.*已恢复"):
            self.manage("admin")
        self.assertTrue(self.loaded)
        self.assertEqual(self.path.read_bytes(), self.old)
        self.fail_boots = 2
        with self.assertRaisesRegex(RuntimeError, "恢复失败"):
            self.manage("admin")
        self.assertFalse(self.loaded)
        self.assertEqual(self.path.read_bytes(), self.old)

    def test_interrupted_health_check_restores_original(self):
        self.response.read.side_effect = KeyboardInterrupt()
        with self.assertRaisesRegex(RuntimeError, "已恢复"):
            self.manage("admin")
        self.assertEqual(self.path.read_bytes(), self.old)
        self.assertTrue(self.loaded)

    def test_first_install_supports_built_dashboard_or_audio_only(self):
        self.loaded = False
        self.path.unlink()
        self.manage("install")
        cfg = plistlib.loads(self.path.read_bytes())
        self.assertEqual(cfg["ProgramArguments"][-2:], ["--admin-port", "8765"])
        self.assertEqual(cfg.get("ProcessType"), "Interactive")
        self.assertNotIn("--commit-idle", cfg["ProgramArguments"])
        (self.dist / "index.html").unlink()
        self.manage("install")
        self.assertNotIn("--admin-port", plistlib.loads(self.path.read_bytes())["ProgramArguments"])
        self.assertTrue(self.loaded)

    def test_first_install_health_failure_leaves_no_job_or_plist(self):
        self.loaded = False
        self.path.unlink()
        self.response.status = 503
        with self.assertRaisesRegex(RuntimeError, "健康检查超时"):
            self.manage("install")
        self.assertFalse(self.loaded)
        self.assertFalse(self.path.exists())


if __name__ == "__main__":
    unittest.main()
