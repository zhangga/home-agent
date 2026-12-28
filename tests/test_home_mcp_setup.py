"""Model selection and workspace safety for the home-mcp setup commands."""

import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from home_agent.home_mcp_setup import main, setup_mike_instance


class HomeMcpSetupTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config = self.root / "config.json"
        self.personal = {"id": "alice", "channel": "weixin", "primaryRuntime": "agy", "model": "agy:personal"}
        self.mike = {"id": "homeagent", "port": 3749, "primaryRuntime": "agy", "model": "agy:old"}
        self.live = self.enterContext(patch("home_agent.ovsa_status._live_router", return_value={}))
        self.write_agents(self.personal, self.mike)

    def write_agents(self, *agents):
        self.original = json.dumps({"agents": agents, "defaultInstance": "alice"}).encode()
        self.config.write_bytes(self.original)

    def setup_mike(self, **options):
        return setup_mike_instance(
            ovsa_dir=self.root, db_path=self.root / "household.db",
            socket_path=self.root / "voice.sock", repo_root=self.root, **options,
        )

    def assert_untouched(self):
        self.assertEqual(list(self.root.iterdir()), [self.config])
        self.assertEqual(self.config.read_bytes(), self.original)

    def assert_selection(self, runtime, model):
        saved = json.loads(self.config.read_bytes())
        self.assertEqual(saved["defaultInstance"], "alice")
        personal, mike = saved["agents"]
        self.assertEqual(personal, self.personal)
        self.assertEqual(mike["port"], self.mike["port"])
        self.assertEqual((mike["primaryRuntime"], mike["model"]), (runtime, model))

    def test_first_setup_requires_both_runtime_and_model(self):
        self.write_agents(self.personal)
        for options in (
            {}, {"runtime": "codex"}, {"model": "codex:example"},
            {"runtime": "", "model": "example"}, {"runtime": "codex", "model": "  "},
            {"runtime": "codex", "model": "模型ID"}, {"runtime": "codex", "model": "codex:"},
        ):
            with self.subTest(options=options):
                with self.assertRaises(ValueError):
                    self.setup_mike(**options)
                self.assert_untouched()

    def test_runtime_switch_requires_matching_model_before_any_write(self):
        for options in ({"runtime": "codex"}, {"runtime": "codex", "model": "agy:other"}):
            with self.subTest(options=options):
                with self.assertRaises(ValueError):
                    self.setup_mike(**options)
                self.assert_untouched()

    def test_rerun_prefers_live_router_and_mounts_its_mcp(self):
        self.live.return_value = {"runtime": "codex", "model": "alias", "resolvedModel": "live"}
        self.setup_mike()
        self.live.assert_called_with(self.mike["port"])
        self.assert_selection("codex", "codex:live")
        workspace = self.root / "workspaces" / "homeagent"
        self.assertTrue((workspace / ".codex" / "config.toml").is_file())
        self.assertFalse((workspace / ".agents").exists())

    def test_offline_rerun_preserves_configured_selector(self):
        for model in ("agy:old", "old"):
            with self.subTest(model=model):
                self.write_agents(self.personal, {**self.mike, "model": model})
                self.setup_mike()
                self.assert_selection("agy", model)

    def test_explicit_selection_overrides_live_router(self):
        self.live.return_value = {"runtime": "agy", "model": "current"}
        self.setup_mike(runtime="codex", model="codex:requested")
        self.assert_selection("codex", "codex:requested")

    def test_model_only_keeps_live_runtime(self):
        self.live.return_value = {"runtime": "codex", "model": "current"}
        self.setup_mike(model="provider/new-model")
        self.assert_selection("codex", "codex:provider/new-model")

    def test_incomplete_selection_does_not_guess(self):
        self.live.return_value = {"runtime": "codex"}
        with self.assertRaisesRegex(ValueError, "--model"):
            self.setup_mike()
        self.assert_untouched()

    def test_mount_previews_live_runtime_or_explicit_target_without_writes(self):
        self.live.return_value = {"runtime": "codex", "model": "current"}
        for args in (["homeagent"], ["unknown", "--runtime", "codex"]):
            with self.subTest(args=args), redirect_stdout(io.StringIO()) as out:
                self.assertEqual(main(["--ovsa-dir", str(self.root), "mount", *args, "--dry-run"]), 0)
                self.assertIn(".codex/config.toml", out.getvalue())
                self.assert_untouched()

    def test_dry_run_previews_other_runtime_without_writes(self):
        info = self.setup_mike(runtime="codex", model="requested", dry_run=True)
        self.assertEqual(info["runtime"], "codex")
        self.assert_untouched()

    def test_cli_rejects_missing_selection_without_writes(self):
        self.write_agents(self.personal)
        for args in (["mount", "unknown"], ["setup-mike"]):
            with self.subTest(args=args), redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as error:
                    main(["--ovsa-dir", str(self.root), *args])
                self.assertEqual(error.exception.code, 2)
                self.assert_untouched()
