"""Synthetic unit vectors only. No recordings or model downloads."""

import unittest

import numpy as np

from home_agent.speaker_match import Thresholds, build_template, calibrate, identify


def _probe(*cosines: float) -> np.ndarray:
    """Add a residual coordinate so scores against the first axes are known."""
    residual = np.sqrt(1 - sum(x * x for x in cosines))
    return np.array([*cosines, residual])


class SpeakerMatchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.members = dict(zip("ABCD", np.eye(5)))

    def test_equal_weight_template_and_input_preservation(self) -> None:
        raw = np.array([[100.0, 0.0]], dtype=np.float32)
        center = build_template([raw, np.array([0, 1])])
        np.testing.assert_allclose(center, [1 / np.sqrt(2)] * 2)
        np.testing.assert_array_equal(raw, [[100.0, 0.0]])

    def test_invalid_vectors_and_thresholds(self) -> None:
        for values in ([], [[1], [-1]], [[0, 0]], [[1, np.nan]], [[np.inf]], [[1], [1, 2]],
                       [[[1, 0], [0, 1]]], [["1"]]):
            with self.subTest(values=values), self.assertRaises(ValueError):
                build_template([np.asarray(v) for v in values])
        for score, margin in ((np.nan, 0.1), (1.1, 0.0), (0.5, np.inf), (0.5, -0.1), (True, 0.1)):
            with self.subTest(score=score, margin=margin), self.assertRaises(ValueError):
                Thresholds(score, margin)
        with self.assertRaises(ValueError):
            identify(np.ones(4), self.members)
        with self.assertRaises(ValueError):
            identify(np.ones(5), {"": np.ones(5)})

    def test_acceptance_and_independent_rejection_gates(self) -> None:
        for name, vector in self.members.items():
            match = identify(vector * 0.7, self.members)
            self.assertEqual(match.speaker, name)
            self.assertAlmostEqual(match.score, 1.0)
        self.assertEqual(identify(_probe(.4, 0, 0, 0), self.members).reason, "low_score")
        self.assertEqual(identify(_probe(.72, .66, 0, 0), self.members).reason, "ambiguous")
        self.assertIsNone(identify(_probe(.7, .7, 0, 0), self.members, Thresholds(0, 0)).speaker)
        self.assertIsNone(identify(np.ones(5), {}).speaker)

    def test_single_template_only_uses_score(self) -> None:
        single = {"A": np.array([1, 0])}
        self.assertEqual(identify(_probe(.7), single, Thresholds(.6, 2)).speaker, "A")
        self.assertIsNone(identify(_probe(.45), single).speaker)
        with self.assertRaises(ValueError):
            calibrate(single, {"A": [_probe(.8)] * 3})

    def test_masked_two_member_trials_raise_score(self) -> None:
        members = dict(zip("AB", np.eye(3)))
        trials = {"A": [_probe(.78, .58)] * 3, "B": [_probe(0, .9)] * 3}
        thresholds = calibrate(members, trials)
        self.assertGreater(thresholds.score, .58)
        self.assertEqual(thresholds.margin, .1)
        self.assertIsNone(identify(trials["A"][0], {"B": members["B"]}, thresholds).speaker)
        for name, probes in trials.items():
            self.assertEqual(identify(probes[0], members, thresholds).speaker, name)

    def test_masked_margin_cut_preserves_all_twelve_trials(self) -> None:
        trials = {name: [v] * 3 for name, v in self.members.items()}
        trials["A"] = [_probe(.82, .51, .24, 0)] * 3
        trials["B"] = [_probe(0, .505, 0, 0)] * 3
        thresholds = calibrate(self.members, trials)
        self.assertGreater(thresholds.margin, .27)
        self.assertEqual(thresholds.score, .5)
        for owner, samples in trials.items():
            masked = {name: v for name, v in self.members.items() if name != owner}
            for sample in samples:
                self.assertEqual(identify(sample, self.members, thresholds).speaker, owner)
                self.assertIsNone(identify(sample, masked, thresholds).speaker)

    def test_never_relaxes_floors_or_accepts_mislabeled_samples(self) -> None:
        floors = Thresholds(.65, .23)
        trials = {name: [v] * 3 for name, v in self.members.items()}
        self.assertEqual(calibrate(self.members, trials, floors), floors)
        trials["A"][0] = _probe(0, .83, 0, 0)
        thresholds = calibrate(self.members, trials, floors)
        self.assertIsNone(identify(trials["A"][0], self.members, thresholds).speaker)
        self.assertGreaterEqual(thresholds.score, floors.score)
        self.assertGreaterEqual(thresholds.margin, floors.margin)

    def test_incomplete_or_unsafe_calibration_fails(self) -> None:
        trials = {name: [v] * 3 for name, v in self.members.items()}
        with self.assertRaises(ValueError):
            calibrate(self.members, {"A": trials["A"]})
        with self.assertRaises(ValueError):
            calibrate(self.members, {**trials, "A": trials["A"][:2]})
        with self.assertRaises(ValueError):
            calibrate(self.members, {**trials, "A": trials["B"]})
        duplicate = {**self.members, "B": self.members["A"] * 3}
        self.assertIsNone(identify(self.members["A"], duplicate).speaker)
        with self.assertRaises(ValueError):
            calibrate(duplicate, trials)


if __name__ == "__main__":
    unittest.main()
