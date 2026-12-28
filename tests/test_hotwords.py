"""Unit tests for HotwordStore parsing, OOV filtering, and mtime hot-reloading."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from home_agent.hotwords import HotwordStore, parse_hotword_lines


class HotwordTests(unittest.TestCase):
    def test_parse_comments_dedup_and_short_guard(self) -> None:
        raw = """
        # comment line
        东门
        东门  # duplicate with inline comment
        取快递
        单
          open   viking  # multi-word english
        """
        valid, skipped = parse_hotword_lines(raw)
        self.assertEqual(valid, ["东门", "取快递", "open viking"])
        self.assertEqual(len(skipped), 1)
        self.assertIn("单", skipped[0])

    def test_oov_filtering_against_seg_dict(self) -> None:
        seg_keys = {"东", "门", "bot", "open", "viking"}
        raw = "\n".join(["东门", "bot", "open viking", "openviking", "wechat"])
        valid, skipped = parse_hotword_lines(raw, seg_keys=seg_keys)
        self.assertEqual(valid, ["东门", "bot", "open viking"])
        self.assertEqual(len(skipped), 2)

    def test_hot_reload_on_file_edit_and_delete(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            hw_file = Path(td) / "hotwords.txt"
            store = HotwordStore(hw_file)
            self.assertIsNone(store.get_funasr_arg())

            hw_file.write_text("东门\n取快递\n", encoding="utf-8")
            arg1 = store.get_funasr_arg()
            self.assertIsNotNone(arg1)
            self.assertEqual(store.version, 1)
            self.assertEqual(store.terms, ["东门", "取快递"])
            self.assertEqual(Path(arg1).read_text(encoding="utf-8"), "东门\n取快递\n")

            # Unchanged file does not bump version
            self.assertEqual(store.get_funasr_arg(), arg1)
            self.assertEqual(store.version, 1)

            # Modify file (bump mtime explicitly to avoid filesystem timestamp granularity)
            hw_file.write_text("东门\n小舟\nbot\n", encoding="utf-8")
            st = hw_file.stat()
            os.utime(hw_file, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
            arg2 = store.get_funasr_arg()
            self.assertEqual(store.version, 2)
            self.assertEqual(store.terms, ["东门", "小舟", "bot"])
            self.assertEqual(Path(arg2).read_text(encoding="utf-8"), "东门\n小舟\nbot\n")

            # Deleting file cleanly disables hotwords and removes runtime cache
            hw_file.unlink()
            self.assertIsNone(store.get_funasr_arg())
            self.assertFalse(Path(arg2).exists())

    def test_mlx_mode_get_terms_without_runtime_file_or_seg_dict(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            hw_file = Path(td) / "hotwords.txt"
            hw_file.write_text("OpenViking\nLaunchAgent\n东门\n", encoding="utf-8")
            store = HotwordStore(hw_file, seg_dict_path=None, write_runtime_file=False)
            self.assertEqual(store.get_terms(), ["OpenViking", "LaunchAgent", "东门"])
            self.assertIsNone(store.get_funasr_arg())
            self.assertFalse((Path(td) / ".hotwords.runtime.txt").exists())


if __name__ == "__main__":
    unittest.main()
