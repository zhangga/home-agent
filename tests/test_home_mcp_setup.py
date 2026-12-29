"""Model selection and workspace safety for the home-mcp setup commands."""

import io
import json
import tempfile
import tomllib
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from home_agent.home_mcp_setup import MEMBER_RULE_MD, MIKE_RULE_MD, main, mount_instance, setup_mike_instance
from home_agent.weixin_review import ACTION_ENV, REVIEW_ACTIONS


class HomeMcpSetupTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config = self.root / "config.json"
        self.personal = {"id": "alice", "channel": "weixin", "primaryRuntime": "agy", "model": "agy:personal"}
        self.mike = {"id": "homeagent", "port": 3749, "primaryRuntime": "agy", "model": "agy:old",
                     "ovConfig": "data/homeagent/ov.conf"}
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

    def test_setup_never_seeds_family_space_from_global_or_default_credentials(self):
        global_conf = self.root / "ov-connection.json"
        for first_setup in (True, False):
            agents = [self.personal]
            if not first_setup:
                agents.append({k: v for k, v in self.mike.items() if k != "ovConfig"})
            self.write_agents(*agents)
            for has_global in (False, True):
                with self.subTest(first_setup=first_setup, has_global=has_global):
                    if has_global:
                        global_conf.write_text('{"user":"personal"}')
                    before = set(self.root.iterdir())
                    with self.assertRaisesRegex(ValueError, "--ov-config"):
                        self.setup_mike(runtime="codex", model="example")
                    self.assertEqual(set(self.root.iterdir()), before)
                    self.assertEqual(self.config.read_bytes(), self.original)
                    if has_global:
                        self.assertEqual(global_conf.read_text(), '{"user":"personal"}')
                        global_conf.unlink()

    def test_cli_selects_existing_family_credentials_without_copying_or_printing_them(self):
        self.write_agents(self.personal)
        family = self.root / "family.conf"
        content = '{"url":"http://127.0.0.1:1933","account":"house","user":"family","api_key":"family-secret"}'
        family.write_text(content)
        args = ["--ovsa-dir", str(self.root), "setup-mike", "--runtime", "codex",
                "--model", "example", "--ov-config", family.name]
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(main([*args, "--dry-run"]), 0)
            self.assertIn(str(family), output.getvalue())
            self.assertEqual(set(self.root.iterdir()), {self.config, family})
            self.assertEqual(self.config.read_bytes(), self.original)
            self.assertEqual(main(args), 0)
            self.assertNotIn("family-secret", output.getvalue())
        self.setup_mike()
        self.assertEqual(json.loads(self.config.read_bytes())["agents"][1]["ovConfig"], str(family))
        self.assertEqual(family.read_text(), content)
        self.assertFalse((self.root / "data" / "homeagent" / "ov.conf").exists())

    def test_setup_rejects_missing_or_personal_family_target_before_writing(self):
        private = self.root / "private.conf"
        private.write_text('{"url":"http://127.0.0.1:1933","account":"house","user":"alice"}')
        self.write_agents({**self.personal, "ovConfig": private.name})
        duplicate = self.root / "copied.conf"
        duplicate.write_bytes(private.read_bytes())
        for target in (self.root / "missing.conf", private, duplicate):
            with self.subTest(target=target):
                with self.assertRaises(ValueError):
                    self.setup_mike(runtime="codex", model="example", ov_config=target)
                self.assertEqual(set(self.root.iterdir()), {self.config, private, duplicate})
                self.assertEqual(self.config.read_bytes(), self.original)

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

    def test_rerun_preserves_family_connection_and_never_reseeds_a_missing_config(self):
        custom = self.root / "family.conf"
        original = b'{"url":"http://127.0.0.1:1933","account":"house","user":"family"}'
        custom.write_bytes(original)
        (self.root / "ov-connection.json").write_text('{"url":"http://127.0.0.1:1933","account":"house","user":"alice"}')
        default = self.root / "data" / "homeagent" / "ov.conf"
        for path in (custom, self.root / "offline.conf", default):
            with self.subTest(path=path):
                self.write_agents(self.personal, {**self.mike, "ovConfig": str(path)})
                self.setup_mike()
                saved = json.loads(self.config.read_bytes())["agents"][1]
                self.assertEqual(saved["ovConfig"], str(path))
                self.assertEqual(custom.read_bytes(), original)
                self.assertFalse((self.root / "offline.conf").exists())
                self.assertFalse(default.exists())

    def test_rerun_rejects_legacy_identity_collision_before_enabling_auto_recall(self):
        global_conf = self.root / "ov-connection.json"
        global_conf.write_text('{"url":"http://127.0.0.1:1933","account":"house","user":"alice"}')
        copied = self.root / "legacy.conf"
        copied.write_bytes(global_conf.read_bytes())
        self.write_agents(self.personal, {**self.mike, "ovConfig": copied.name, "ovAutoRecall": False})
        with self.assertRaisesRegex(ValueError, "个人"):
            self.setup_mike()
        self.assertEqual(set(self.root.iterdir()), {self.config, global_conf, copied})
        self.assertEqual(self.config.read_bytes(), self.original)

    def test_rerun_cannot_silently_replace_an_existing_family_binding(self):
        another = self.root / "other-family.conf"
        another.write_text('{"url":"http://127.0.0.1:1933","account":"house","user":"other-family"}')
        with self.assertRaisesRegex(ValueError, "切换"):
            self.setup_mike(ov_config=another)
        self.assertEqual(set(self.root.iterdir()), {self.config, another})
        self.assertEqual(self.config.read_bytes(), self.original)

    def test_invalid_connection_does_not_silently_change_spaces(self):
        self.write_agents(self.personal, {**self.mike, "ovConfig": "  "})
        with self.assertRaisesRegex(ValueError, "ovConfig"):
            self.setup_mike()
        self.assert_untouched()

    def test_setup_cannot_repurpose_a_personal_instance_with_its_private_credentials(self):
        self.write_agents({**self.personal, "ovConfig": "private.conf"}, self.mike)
        with self.assertRaisesRegex(ValueError, "个人"):
            self.setup_mike(instance_id="alice", runtime="codex", model="example")
        self.assert_untouched()

    def test_all_voice_instances_must_share_homeagents_config(self):
        other = {**self.mike, "id": "second", "channel": "home-voice", "port": 3750}
        for agents in ((other,), (self.mike, {**other, "ovConfig": "unrelated.conf"})):
            self.write_agents(*agents)
            with self.assertRaisesRegex(ValueError, "homeagent"):
                self.setup_mike(instance_id="second")
            self.assert_untouched()
        self.write_agents(self.mike, other)
        self.assertEqual(self.setup_mike(instance_id="second")["ovConfig"], self.mike["ovConfig"])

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

    def test_remount_upgrades_legacy_rules_and_preserves_other_instructions(self):
        for runtime, relative in (("codex", "AGENTS.md"), ("agy", ".agents/rules/home-agent.md")):
            for actor, template in (("alice", MEMBER_RULE_MD), ("mike", MIKE_RULE_MD)):
                with self.subTest(runtime=runtime, actor=actor):
                    workspace = self.root / runtime / actor
                    rules = workspace / relative
                    rules.parent.mkdir(parents=True)
                    prefix = "# 自定义要求\n这里也提到 home_agent MCP。\n\n"
                    suffix = "7. **额外要求**：不要修改。\n\n## 本地设置\n保留原文。"
                    # Before the course and briefing tools, there were fewer numbered rules.
                    old = template.splitlines()[:7]
                    old.insert(6, "2. **私人偏好**：保留自定义行。")
                    if actor == "alice":
                        old.append("3. **保持私聊边界**：普通个人私聊留在个人空间，不要把与家庭共享无关的私事写入家庭事实库。")
                    else:
                        old[-1] = old[-1].split("禁止凭旧对话猜测。")[0] + "禁止凭旧对话猜测。只有查偏好、习惯、长期背景时再查 OpenViking。"
                    original = prefix + "\n".join(old) + "\n" + suffix
                    rules.write_text(original)
                    options = dict(
                        workspace=workspace, runtime=runtime, actor=actor,
                        source="voice" if actor == "mike" else "weixin",
                        db_path=self.root / "household.db", ovsa_dir=self.root, launcher=self.root / "launcher",
                    )
                    mount_instance(**options, dry_run=True)
                    self.assertEqual(rules.read_text(), original)
                    mount_instance(**options)
                    updated = rules.read_text()
                    self.assertTrue(updated.startswith(prefix))
                    self.assertTrue(updated.endswith(suffix))
                    self.assertIn(template, updated)
                    self.assertEqual(updated.count("get_weather_forecast"), 1)
                    self.assertEqual(updated.count(template.splitlines()[0]), 1)
                    self.assertEqual(updated.count(template.splitlines()[6]), 1)
                    self.assertIn("2. **私人偏好**：保留自定义行。", updated)
                    self.assertNotIn("3. **保持私聊边界**", updated)
                    self.assertNotIn("只有查偏好", updated)
                    mount_instance(**options)
                    self.assertEqual(rules.read_text(), updated)

    def test_household_rules_cover_ordinal_review_and_private_codes(self):
        for rules in (MEMBER_RULE_MD, MIKE_RULE_MD):
            for term in ("record_household_batch", "omit=[2]", "previous_location", "manage_pickups",
                         "manage_medicine_batches", "include_codes=true", "pickup_ids", "bring、wear、payment"):
                self.assertIn(term, rules)
        self.assertIn("微信照片与转发", MEMBER_RULE_MD)
        self.assertNotIn("微信照片与转发", MIKE_RULE_MD)

    def test_weather_rules_distinguish_current_and_maximum_wind(self):
        voice = (Path(__file__).resolve().parents[1] / "docs/home-voice-prompt.md").read_text()
        for rules in (MEMBER_RULE_MD, MIKE_RULE_MD, voice):
            for term in ("get_weather_forecast", "全天最大风力", "wind_max_level", "当前风力", "current_wind_level"):
                self.assertIn(term, rules)

    def test_family_notes_rules_use_mikes_openviking_and_protect_personal_records(self):
        voice = (Path(__file__).resolve().parents[1] / "docs/home-voice-prompt.md").read_text()
        for rules in (MEMBER_RULE_MD, MIKE_RULE_MD, voice):
            for term in (
                "家庭 OpenViking", "save_family_notes", "find_family_notes", "delete_family_note",
                "shareable=true", "只给我记", "非敏感", "dictation", "school_changes", "until_notice=true", "revision",
            ):
                self.assertIn(term, rules)
            self.assertNotIn("默认共享", rules)
        for term in ("本人私聊", "禁止扫描全库", "PDF", "后台", "禁止另存到 SQLite"):
            self.assertIn(term, MEMBER_RULE_MD)
        for rules in (MEMBER_RULE_MD, MIKE_RULE_MD):
            self.assertIn("错题、听写词和本家的正式学校通知无需再次确认共享", rules)

    def test_remount_refreshes_managed_section_beside_custom_mcp_reference(self):
        workspace = self.root / "custom"
        workspace.mkdir()
        rules = workspace / "AGENTS.md"
        prefix = "# 工作空间\n请使用 home_agent MCP。"
        rules.write_text(prefix)
        options = dict(
            workspace=workspace, runtime="codex", actor="alice", source="weixin",
            db_path=self.root / "household.db", ovsa_dir=self.root, launcher=self.root / "launcher",
        )
        with patch("home_agent.home_mcp_setup.MEMBER_RULE_MD", "# 旧版模板\n"):
            mount_instance(**options)
        mount_instance(**options)
        updated = rules.read_text()
        self.assertTrue(updated.startswith(prefix))
        self.assertNotIn("旧版模板", updated)
        self.assertIn(MEMBER_RULE_MD, updated)
        # Don't replace an ambiguous range, or partially update its configuration.
        config = workspace / ".codex/config.toml"
        config.write_text("# untouched\n")
        end = "<!-- END home-agent managed rules -->"
        for broken in (updated.replace(end, ""), updated + end, updated.replace(end, end + "自定义行")):
            rules.write_text(broken)
            with self.assertRaisesRegex(ValueError, "家庭规则标记"):
                mount_instance(**options)
            self.assertEqual(rules.read_text(), broken)
            self.assertEqual(config.read_text(), "# untouched\n")

    def test_review_mount_only_wraps_codex_wechat_and_preserves_custom_entries(self):
        workspace = self.root / "wechat"
        options = dict(workspace=workspace, runtime="codex", actor="alice", source="weixin",
                       db_path=self.root / "db", ovsa_dir=self.root, launcher=self.root / "launcher")
        config, rules = mount_instance(**options, dry_run=True)
        self.assertFalse(config.exists())
        config.parent.mkdir(parents=True)
        config.write_text('[mcp_servers.weather]\ncommand = "weather"\n')
        mount_instance(**options)
        before = config.read_text()
        mount_instance(**options)
        self.assertEqual(config.read_text(), before)
        servers = tomllib.loads(before)["mcp_servers"]
        self.assertEqual(servers["weather"]["command"], "weather")
        self.assertEqual(servers["personal_agent"]["disabled_tools"], list(REVIEW_ACTIONS))
        self.assertEqual(servers["home_agent"]["env_vars"], list(ACTION_ENV))
        self.assertIn("--weixin-review", servers["home_agent"]["args"])
        for term in ("family_review", "event_ids", "task_ids", "share", "private", "ask", "none"):
            self.assertIn(term, rules.read_text())
        mount_instance(**dict(options, actor="mike", source="voice"))
        self.assertNotIn("personal_agent", config.read_text())
        self.assertNotIn("--weixin-review", config.read_text())
        self.assertNotIn("family_review", rules.read_text())
        config.write_text('[mcp_servers.personal_agent]\ncommand = "mine"\n')
        with self.assertRaisesRegex(ValueError, "personal_agent"):
            mount_instance(**options)
        self.assertIn('command = "mine"', config.read_text())
        self.assertNotIn("family_review", rules.read_text())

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
