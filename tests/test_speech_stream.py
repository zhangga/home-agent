"""Deterministic synthetic frames. No model, hardware or network needed."""

import unittest
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np

from home_agent.speech_stream import utterances
from home_agent.udp_audio import AudioFrame


def frame(i, value, host="mic"):
    return AudioFrame(i, 16000, 2, 3, i * 32, 0.0, host, np.full((512, 2), value, dtype=np.float32))


def split(frames, **opts):
    vad = Mock(side_effect=lambda chunk, rate: chunk[0])
    return list(utterances(SimpleNamespace(frames=lambda: iter(frames), stats=None), vad, **opts))


class SegmentationTests(unittest.TestCase):
    def test_only_a_live_followup_shortens_the_wait_after_a_short_question(self):
        epoch = SimpleNamespace(wake_enabled=True, followup_until=float("inf"))
        frames = [frame(i, int(i < 25)) for i in range(39)]
        job, = split(frames, observe=lambda *_: epoch)
        self.assertTrue(job.in_followup)
        self.assertAlmostEqual(job.duration_s - job.voiced_s, .448)
        epoch.followup_until = 0
        self.assertEqual(split(frames, observe=lambda *_: epoch), [])

    def test_trial_waits_after_short_name_and_ends_full_question_early(self):
        # 0.96 s name, 0.8 s pause, 0.64 s question, 0.384 s quiet.
        frames = [frame(i, int(i < 30 or 55 <= i < 75)) for i in range(87)]
        frames[74].received_at = 123.45
        self.assertEqual(split(frames, silence_sec=1.1), [])
        job, = split(frames, silence_sec=1.1, fast_endpoint=(1.4, 0.4))
        self.assertAlmostEqual(job.voiced_s, 1.6)
        self.assertAlmostEqual(job.speech_end_at, 123.45)
        self.assertEqual(job.audio_16k.size, 87 * 512)
        self.assertFalse(job.truncated)

    def test_fast_endpoint_never_counts_pre_roll_or_quiet_as_voice(self):
        frames = [frame(i, int(8 <= i < 43)) for i in range(70)]
        self.assertEqual(split(frames, silence_sec=1.1, fast_endpoint=(1.4, 0.4)), [])
        self.assertEqual(len(split(frames)), 1)

    def test_return_from_test_discards_both_partial_speech_and_its_tail(self):
        trial = object()
        normal = SimpleNamespace(wait_for_silence=True)
        frames = [frame(i, .75 if i < 50 else int(80 <= i < 120)) for i in range(150)]
        job, = split(frames, observe=lambda f, _: trial if f.seq < 20 else normal)
        self.assertIs(job.invalidated, normal)
        self.assertFalse(np.any(job.audio_16k == .75))
        self.assertAlmostEqual(job.voiced_s, 1.28)

    def test_pausing_clears_pre_roll_and_skips_speech_until_resumed(self):
        before, after = object(), object()
        frames = [frame(i, .25 if i < 10 else .75 if i < 48 else int(i < 80)) for i in range(110)]
        job, = split(frames, observe=lambda f, _: before if f.seq < 10 else None if f.seq < 48 else after)
        self.assertIs(job.invalidated, after)
        self.assertFalse(np.any((job.audio_16k == .25) | (job.audio_16k == .75)))
        self.assertAlmostEqual(job.voiced_s, 1.024)

    def test_voiced_duration_excludes_leading_and_trailing_silence(self):
        frames = [frame(i, int(10 <= i < 50)) for i in range(80)]
        job, = split(frames)
        self.assertAlmostEqual(job.voiced_s, 1.28)
        self.assertFalse(job.truncated)
        self.assertEqual(job.dropped_packets, 0)
        self.assertEqual(job.audio_16k.size, (8 + 40 + 22) * 512)

    def test_disconnect_or_source_change_discards_pending_voice(self):
        for boundary in (None, frame(24, 1, "other"), frame(0, 1)):
            frames = [frame(i, .75) for i in range(24)] + [boundary]
            frames.extend(frame(i, int(i < 65)) for i in range(25, 91))
            jobs = split(frames)
            self.assertIsNone(jobs[0])
            self.assertFalse(np.any(jobs[-1].audio_16k == .75))

    def test_silence_or_timeout_never_stitches_two_trials(self):
        self.assertEqual(split([frame(i, 0) for i in range(50)]), [])
        frames = [frame(i, int(i < 32)) for i in range(60)] + [None]
        job, disconnect = split(frames, finish_after_pause=True)
        self.assertIsNone(disconnect)
        self.assertTrue(job.voiced_s > 1)

    def test_packet_loss_and_hard_split_mark_bad_samples(self):
        frames = [frame(i, 1) for i in range(50) if i != 16]
        job, = split(frames, max_speech_sec=1)
        self.assertEqual(job.dropped_packets, 1)
        self.assertTrue(job.truncated)
