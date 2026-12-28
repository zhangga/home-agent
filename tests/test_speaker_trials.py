"""Deterministic tests for on-site, manually scored reading trials."""

from __future__ import annotations

import unittest
from unittest.mock import Mock

from home_agent.speaker_trials import run_trials


class SpeakerTrialTests(unittest.TestCase):
    def _run(self, results, replies):
        capture = Mock(side_effect=results)
        output = []
        scores = run_trials(capture, input_fn=Mock(side_effect=replies), output=output.append)
        return capture.call_count, scores, "\n".join(output)

    def test_all_48_trials_and_exact_cutoffs(self):
        readers = [s for s in "ABCD" for _ in range(12)]
        for fail in (False, True):
            with self.subTest(fail=fail):
                results = [(None if i < 4 + fail else s, "虚构转写") for i, s in enumerate(readers)]
                grades = ["0000"] * 4 + ["0000" if fail else "0001"] + ["1111"] * 43
                count, scores, log = self._run(results, [v for g in grades for v in ("", g)])
                self.assertEqual(count, 48)
                self.assertEqual(len({(s.reader, s.condition, s.card) for s in scores}), 48)
                self.assertEqual([s.condition for s in scores[::12]], ["近静", "远静"] * 2)
                self.assertIn("远开电视  字段 48/48  认人 12/12", log)
                self.assertIn("合计  字段 172/192  认人 43/48" if fail else "合计  字段 173/192  认人 44/48", log)
                self.assertIn("未达标" if fail else "44/48 达标", log)
                self.assertNotIn("虚构转写", repr(scores))

    def test_timeout_split_and_rejection(self):
        results = [
            TimeoutError(), (None, ""), [("A", "上半句"), ("B", "下半句")],
            (None, "拒认"), [("A", "上"), ("A", "下")], ("A", "无关"),
        ]
        count, scores, log = self._run(results, ["", "", "", "1111", "", "0111", "", "1111", "", "m", "q"])
        self.assertEqual(count, 6)
        self.assertEqual([s.correct_speaker for s in scores], [False] * 4 + [True, False])
        self.assertEqual([s.fields for s in scores], ["0000", "0000", "1111", "0111", "1111", "0000"])
        self.assertEqual([s.cuts for s in scores], [0, 0, 1, 0, 1, 0])
        self.assertIn("上半句下半句", log)
        self.assertIn("完成 6/48", log)
        self.assertNotIn("合计", log)

    def test_retry_requires_a_reason_bad_grades_do_not_recapture(self):
        count, scores, log = self._run([("A", "测试")] * 3, ["", "r", "", "i", "", "xyz", "1010", "q"])
        self.assertEqual(count, 3)
        self.assertEqual(len(scores), 1)
        self.assertEqual(scores[0].fields, "1010")
        self.assertEqual(scores[0].card, "S1")
        self.assertIn("请输入四位评分", log)

    def test_all_cards_count_invalid_attempts_misses_and_split_readings(self):
        results = [("A", "测试"), ("A", "测试"), [("A", "上半句"), ("A", "下半句")],
                   TimeoutError(), ("A", ""), ("A", "无关")]
        replies = ["", "r", "", "i", "", "1111", "", "", "", "m"]
        for reader in "A" * 8 + "B" * 12 + "C" * 12 + "D" * 12:
            results.append((reader, "测试"))
            replies.extend(["", "1111"])
        count, scores, log = self._run(results, replies)
        self.assertEqual(count, 50)
        self.assertEqual(len(scores), 48)
        self.assertEqual([s.fields for s in scores[:4]], ["1111", "0000", "0000", "0000"])
        self.assertEqual([s.cuts for s in scores[:4]], [1, 0, 0, 0])
        self.assertFalse(any(s.correct_speaker for s in scores[1:4]))
        self.assertTrue(scores[0].correct_speaker)
        self.assertIn("认人 A、A", log)
        self.assertEqual(log.count("整句原文  上半句下半句"), 1)
        self.assertIn("漏听 3 次，切断 1 次，读错作废 1 次，闯入作废 1 次", log)
        self.assertIn("合计  字段 180/192  认人 45/48  两项全对 45/48", log)
        self.assertNotIn("上半句", repr(scores))

    def test_cancel_at_grade_keeps_only_completed_cards(self):
        _, scores, log = self._run([("A", "测试")] * 2, ["", "1010", "", "q"])
        self.assertEqual(len(scores), 1)
        self.assertIn("完成 1/48", log)
        self.assertNotIn("合计", log)
