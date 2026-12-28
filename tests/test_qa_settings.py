"""Wake-name validation and safe atomic JSON storage tests."""

import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from home_agent import qa_settings


class QASettingsTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / ".local" / "wake-names.json"

    def test_load_defaults_save_and_reload_wake_names(self):
        self.assertEqual(qa_settings.load_wake_names(self.path), ("小维同学",))
        names = qa_settings.validate_wake_names(["麦克", "Mike", "小满"])
        self.assertEqual(names, ("麦克", "Mike", "小满"))
        qa_settings.save_wake_names(self.path, names)
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        self.assertEqual(qa_settings.load_wake_names(self.path), ("麦克", "Mike", "小满"))

    def test_validate_rejects_empty_duplicates_and_reserved_words(self):
        for bad in ([], [""], ["麦克", "麦克"], ["不要"], ["取消"], ["x" * 25], [f"n{i}" for i in range(9)]):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                qa_settings.validate_wake_names(bad)

    def test_corrupt_or_symlink_file_never_silently_reactivates_default(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_text("{not-json", encoding="utf-8")
        self.assertEqual(qa_settings.load_wake_names(self.path), ())

        real = self.root / "real.json"
        real.write_text('["麦克"]', encoding="utf-8")
        link = self.root / "link.json"
        link.symlink_to(real)
        self.assertEqual(qa_settings.load_wake_names(link), ())

    def test_failed_atomic_replace_leaves_no_temp_file(self):
        qa_settings.save_wake_names(self.path, ("麦克",))
        with patch.object(qa_settings.os, "replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                qa_settings.save_wake_names(self.path, ("小满",))
        self.assertEqual(qa_settings.load_wake_names(self.path), ("麦克",))
        self.assertEqual([p.name for p in self.path.parent.iterdir()], ["wake-names.json"])


if __name__ == "__main__":
    unittest.main()
