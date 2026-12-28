"""Exercise the interactive CLI with synthetic vectors and a simulated launch agent."""

import datetime as dt
import io
import os
import plistlib
import subprocess
import sys
import tempfile
import unittest
from contextlib import chdir, nullcontext
from pathlib import Path
from unittest.mock import Mock, call, patch

import numpy as np

from home_agent import speaker_setup as setup
from home_agent.speakers import MEMBERS, PROFILE_PATH, SpeakerGate, load_profiles
from home_agent.speech_stream import UtteranceJob


def _job(seconds=2, drops=0):
    wave = np.zeros(16000 * seconds, dtype=np.float32)
    return UtteranceJob(wave, dt.datetime.now(), seconds, drops, seconds)


class EnrollmentTests(unittest.TestCase):
    def setUp(self):
        # All relative profile paths and launch agent lookups stay in the sandbox.
        self.enterContext(chdir(self.enterContext(tempfile.TemporaryDirectory())))
        self.assertTrue(PROFILE_PATH.resolve().parent.parent.is_relative_to(Path.cwd()))
        self.enterContext(patch.object(Path, "home", return_value=Path.cwd()))
        self.enterContext(patch.object(setup, "UdpAudioReceiver", side_effect=AssertionError("unexpected UDP")))
        self.enterContext(patch.object(setup.models, "load_engine", side_effect=AssertionError("unexpected model")))
        self.enterContext(patch.object(subprocess, "run", side_effect=AssertionError("unexpected subprocess")))
        self.pause = self.enterContext(patch.object(setup, "pause_service", side_effect=nullcontext))
        self.enterContext(patch.object(sys, "stdin", io.StringIO()))
        self.enterContext(patch.object(sys, "stdout", io.StringIO()))
        self.enterContext(patch.object(sys, "stderr", io.StringIO()))
        self.tty = self.enterContext(patch.object(sys.stdin, "isatty", return_value=True))
        self.enterContext(patch.object(sys.stdout, "isatty", return_value=True))
        self.vectors = dict(zip(MEMBERS, np.eye(4, 192)))
        self.room = Mock(channel=0)
        self.room.engine.model_id = setup.models.Encoder.model_id
        self.room.register.side_effect = self.vectors.__getitem__
        self.room.calibration.side_effect = lambda name: [self.vectors[name].copy() for _ in range(3)]

    def cli(self, command, answers=()):
        with (
            patch.object(sys, "argv", ["speakers", *command.split()]),
            patch.object(setup, "Room", return_value=self.room),
            patch("builtins.input", side_effect=answers),
        ):
            setup.main()

    def test_noninteractive_or_invalid_group_never_pauses_service(self):
        for command in ("trial E", "enroll a A", "enroll A E"):
            with self.subTest(command=command), self.assertRaises(SystemExit):
                self.cli(command)
        self.tty.return_value = False
        with self.assertRaises(SystemExit):
            self.cli("enroll A B")
        self.pause.assert_not_called()
        self.room.register.assert_not_called()

    def test_each_member_consents_before_their_own_recording(self):
        self.cli("enroll A B", ["a", "A"])
        self.assertEqual(self.room.method_calls, [call.register("A"), call.calibration("A")])
        self.assertFalse(PROFILE_PATH.parent.exists())

    def test_trial_one_member_does_not_load_or_save_a_household(self):
        self.room.listen.side_effect = [[_job()], [_job()]]
        self.room.engine.embed.side_effect = [self.vectors["A"], self.vectors["B"]]
        with patch("home_agent.individual.read_existing", side_effect=AssertionError("unexpected profile read")):
            self.cli("trial a", ["A", "", "", "q"])
        self.assertEqual(self.room.engine.embed.call_count, 2)
        self.assertIn("A  相似度", sys.stdout.getvalue())
        self.assertIn("未知  相似度", sys.stdout.getvalue())
        self.assertNotIn("分差", sys.stdout.getvalue())
        self.assertFalse(list(Path.cwd().iterdir()))

    def test_enroll_one_at_a_time_reuses_calibration_and_preserves_others(self):
        self.cli("enroll A", ["B"])
        self.room.register.assert_not_called()
        self.cli("enroll A", ["A", ""])
        self.assertFalse(PROFILE_PATH.parent.exists())
        self.cli("enroll A", ["A", "SAVE"])
        first = load_profiles()
        self.assertEqual(set(first.combined), {"A"})
        self.assertEqual(len(first.probes["A"]), 3)
        self.assertFalse(first.calibrated)
        self.assertIsNone(SpeakerGate(0).match(_job()).speaker)
        self.cli("enroll B", ["B", "SAVE"])
        pair = load_profiles()
        self.assertTrue(pair.calibrated)
        self.assertEqual(set(pair.templates), {"A", "B"})
        self.assertEqual(set(pair.probes), {"A", "B"})
        self.vectors["A"] = self.vectors["C"]
        self.cli("enroll A", ["A", "SAVE"])
        updated = load_profiles()
        self.assertTrue(updated.calibrated)
        np.testing.assert_array_equal(updated.templates["A"], self.vectors["C"])
        np.testing.assert_array_equal(updated.templates["B"], pair.templates["B"])
        np.testing.assert_array_equal(updated.probes["B"], pair.probes["B"])
        self.assertEqual(self.room.register.call_args_list, [call("A"), call("A"), call("B"), call("A")])
        self.assertEqual(self.room.calibration.call_args_list, self.room.register.call_args_list)
        self.assertIn("三句校准特征", sys.stdout.getvalue())

    def test_individual_rerecording_keeps_existing_aliases(self):
        self.cli("enroll A B", ["A", "B", "SAVE"])
        previous = load_profiles()
        previous.names = {"A": "小舟", "B": "阿禾"}
        setup.save_profiles(previous)
        self.vectors["A"] = self.vectors["C"]
        self.cli("enroll A", ["A", "SAVE"])
        updated = load_profiles()
        self.assertEqual(updated.names, previous.names)
        self.assertTrue(updated.calibrated)
        np.testing.assert_array_equal(updated.templates["A"], self.vectors["C"])
        np.testing.assert_array_equal(updated.templates["B"], previous.templates["B"])

    def test_forget_during_enrollment_does_not_restore_another_members_voiceprint(self):
        self.cli("enroll A", ["A", "SAVE"])

        def answer(prompt):
            if "SAVE" not in prompt:
                return "B"
            profile = load_profiles()
            profile.forget("A")
            setup.save_profiles(profile)
            return "SAVE"

        with self.assertRaises(SystemExit):
            self.cli("enroll B", answer)
        self.assertFalse(load_profiles().combined)
        self.assertFalse(load_profiles().probes)
        self.assertIn("档案已变更", sys.stderr.getvalue())

    def test_forget_first_member_clears_unpublished_voiceprint(self):
        self.cli("enroll A", ["A", "SAVE"])
        self.cli("forget A")
        profile = load_profiles()
        self.assertFalse(profile.combined or profile.probes or profile.names or profile.calibrated)

    def test_legacy_profiles_remain_active_until_all_members_have_calibration(self):
        self.cli("enroll A B", ["A", "B", "SAVE"])
        old = load_profiles()
        old.probes.clear()
        setup.save_profiles(old)
        self.cli("enroll C", ["C", "SAVE"])
        staged = load_profiles()
        self.assertEqual(set(staged.combined), {"A", "B", "C"})
        self.assertEqual(set(staged.templates), {"A", "B"})
        self.assertTrue(staged.calibrated)
        self.assertIn("待补录校准特征的成员为 A、B", sys.stdout.getvalue())
        self.cli("enroll A", ["A", "SAVE"])
        self.assertEqual(set(load_profiles().templates), {"A", "B"})
        self.cli("enroll B", ["B", "SAVE"])
        ready = load_profiles()
        self.assertTrue(ready.calibrated)
        self.assertFalse(ready.pending)
        self.assertEqual(set(ready.templates), {"A", "B", "C"})

    def test_status_is_read_only_even_if_profiles_were_lost(self):
        self.cli("status")
        self.assertFalse(list(Path.cwd().iterdir()))
        self.cli("enroll A B", ["A", "B", "SAVE"])
        PROFILE_PATH.unlink()
        PROFILE_PATH.parent.rmdir()
        self.assertTrue(SpeakerGate(0).required)  # Opt-in marker survives profile loss.
        with self.assertRaises(SystemExit):
            self.cli("status")
        self.assertFalse(PROFILE_PATH.parent.exists())
        self.pause.assert_called_once()

    def test_enroll_requires_explicit_save_and_keeps_previous_group_on_cancel(self):
        self.cli("enroll a b", ["A", "B", "SAVE"])
        self.assertEqual(set(load_profiles().templates), {"A", "B"})
        before = PROFILE_PATH.read_bytes()
        for refusal in ("", "save", EOFError(), KeyboardInterrupt()):
            with self.subTest(refusal=refusal):
                self.cli("enroll C D", ["C", "D", refusal])
                self.assertEqual(PROFILE_PATH.read_bytes(), before)
        self.vectors["D"] = self.vectors["C"]
        with self.assertRaises(SystemExit):  # Calibration must reject duplicate speakers.
            self.cli("enroll C D", ["C", "D", "SAVE"])
        self.assertEqual(PROFILE_PATH.read_bytes(), before)

    def test_forget_clears_only_requested_members_and_keeps_gate_enabled(self):
        self.cli("enroll A B C", ["A", "B", "C", "SAVE"])
        self.assertTrue(load_profiles().calibrated)
        self.cli("forget B")
        self.assertEqual(set(load_profiles().templates), {"A", "C"})
        self.assertEqual(set(load_profiles().probes), {"A", "C"})
        self.assertFalse(load_profiles().calibrated)
        self.assertIsNone(SpeakerGate(0).match(_job()).speaker)
        with self.assertRaises(SystemExit):
            self.cli("forget B")
        self.cli("forget C")
        self.assertEqual(set(load_profiles().templates), {"A"})
        self.assertIsNone(SpeakerGate(0).match(_job()).speaker)
        self.cli("forget all")
        self.assertFalse(load_profiles().templates)
        self.assertFalse(load_profiles().probes)
        self.assertTrue(SpeakerGate(0).required)
        self.pause.assert_called_once()  # enrollment only

    def test_cli_uses_only_the_enhanced_eres2net_profile(self):
        self.cli("enroll A B", ["A", "B", "SAVE"])
        self.assertEqual(PROFILE_PATH.name, "profiles-eres2netv2.json")
        self.assertEqual(list(PROFILE_PATH.parent.iterdir()), [PROFILE_PATH])
        self.cli("status")
        self.assertIn("ERes2NetV2 加强版", sys.stdout.getvalue())
        self.assertIn("日常认人使用 A、B", sys.stdout.getvalue())
        self.cli("forget all")
        self.assertFalse(load_profiles().combined)

    def test_trial_in_memory_only_and_unknown_probe_gets_no_hotwords(self):
        self.room.listen.side_effect = [[_job()], [_job()]]
        self.room.engine.embed.side_effect = [self.vectors["B"], np.ones(192)]
        with (
            patch.object(setup, "save_profiles") as save,
            patch.object(setup, "load_profiles") as load,
            patch("home_agent.asr_engines.create_asr_engine") as factory,
            patch.object(setup, "run_trials", side_effect=lambda read: [read(), read()]) as cards,
        ):
            factory.return_value.transcribe.return_value = "虚构句"
            self.cli("trial", ["A", "B", "C", "D", "48", "q"])
        cards.assert_called_once()
        calls = factory.return_value.transcribe.call_args_list
        self.assertEqual([c.kwargs["hotwords"] for c in calls], [setup._TEST_TERMS, None])
        load.assert_not_called()
        save.assert_not_called()
        self.assertFalse(list(Path.cwd().iterdir()))

    def test_group_trial_releases_waveform_and_shows_margin(self):
        job = _job()
        wave = job.audio_16k
        self.room.listen.return_value = [job]
        self.room.engine.embed.return_value = self.vectors["B"]
        self.cli("trial A B", ["A", "B", "", "q"])
        self.room.listen.assert_called_once_with()
        self.room.engine.embed.assert_called_once_with(wave)
        self.assertEqual(job.audio_16k.size, 0)
        self.assertIn("B  相似度", sys.stdout.getvalue())
        self.assertIn("分差", sys.stdout.getvalue())
        self.assertFalse(list(Path.cwd().iterdir()))

    def test_cards_match_and_transcribe_each_segment_once(self):
        jobs = [_job(), _job()]
        self.room.listen.return_value = jobs
        self.room.engine.embed.side_effect = [np.ones(192), self.vectors["D"]]
        captured = []
        with (
            patch("home_agent.asr_engines.create_asr_engine") as factory,
            patch.object(setup, "run_trials", side_effect=lambda read: captured.extend(read())) as cards,
        ):
            factory.return_value.transcribe.side_effect = ["上半句", "下半句"]
            self.cli("trial", ["A", "B", "C", "D", "48", "q"])
        cards.assert_called_once()
        self.assertEqual(captured, [(None, "上半句"), ("D", "下半句")])
        calls = factory.return_value.transcribe.call_args_list
        self.assertEqual([c.kwargs["hotwords"] for c in calls], [None, setup._TEST_TERMS])
        for call_asr, call_embed in zip(calls, self.room.engine.embed.call_args_list, strict=True):
            self.assertIs(call_asr.args[0], call_embed.args[0])
        self.assertTrue(all(job.audio_16k.size == 0 for job in jobs))
        self.assertFalse(PROFILE_PATH.parent.exists())

    def test_registration_and_calibration_reuse_encoder_and_retry_failed_samples(self):
        with patch.dict(sys.modules, {"silero_vad": Mock()}), patch.object(
            setup.models, "load_engine", return_value=self.room.engine
        ) as load:
            room = setup.Room(12345)
        load.assert_called_once_with()
        room.engine.embed.side_effect = [ValueError("重读")] + [self.vectors["A"]] * 9
        jobs = [_job(10) for _ in range(7)] + [_job() for _ in range(3)]
        room.listen = Mock(side_effect=[jobs[:7], *[[j] for j in jobs[7:]]])
        np.testing.assert_allclose(room.register("A"), self.vectors["A"])
        with patch("builtins.input", return_value=""):
            self.assertEqual(len(room.calibration("A")), 3)
        self.assertEqual(room.engine.embed.call_count, 10)
        self.assertTrue(all(job.audio_16k.size == 0 for job in jobs))

    def test_registration_skips_drops_and_releases_samples(self):
        room = object.__new__(setup.Room)
        room.engine = self.room.engine
        room.engine.embed.return_value = self.vectors["A"]
        jobs = [_job(10, drops=1)] + [_job(10) for _ in range(6)]
        room.listen = Mock(return_value=iter(jobs))
        np.testing.assert_allclose(room.register("A"), self.vectors["A"])
        self.assertEqual(room.engine.embed.call_count, 6)
        self.assertTrue(all(job.audio_16k.size == 0 for job in jobs))
        room.listen.return_value = iter([_job(4) for _ in range(6)])
        with self.assertRaises(TimeoutError):
            room.register("B")


class PauseServiceTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(chdir(self.enterContext(tempfile.TemporaryDirectory())))
        self.enterContext(patch.object(Path, "home", return_value=Path.cwd()))
        self.enterContext(patch.object(sys, "platform", "darwin"))
        self.enterContext(patch.object(sys, "stdout", io.StringIO()))
        self.reply = self.enterContext(patch("builtins.input", return_value=""))
        self.enterContext(patch.object(setup.time, "sleep"))
        self.run = self.enterContext(patch.object(subprocess, "run", side_effect=self.launchctl))
        self.domain = f"gui/{os.getuid()}"
        self.label = "com.home-agent.asr"
        self.plist = Path.home() / "Library/LaunchAgents" / f"{self.label}.plist"
        self.plist.parent.mkdir(parents=True)
        self.config = {"WorkingDirectory": str(Path.cwd()), "Label": self.label}
        self.plist.write_bytes(plistlib.dumps(self.config))
        self.launch_info = f"\tworking directory = {Path.cwd()}\n\tpath = {self.plist}\n"
        self.loaded = True
        self.interrupt_bootout = False
        self.changes = []

    def launchctl(self, args, **kwargs):
        self.assertEqual(args[0], "launchctl")
        if args[1] == "print":
            return subprocess.CompletedProcess(args, 0 if self.loaded else 113, self.launch_info if self.loaded else "")
        self.changes.append(args[1])
        if args[1] == "bootout":
            self.assertEqual(args[2:], [f"{self.domain}/{self.label}"])
            self.loaded = False
            if self.interrupt_bootout:
                raise KeyboardInterrupt
        else:
            self.assertEqual(args[1:], ["bootstrap", self.domain, str(self.plist)])
            self.loaded = True
        return subprocess.CompletedProcess(args, 0)

    def test_initially_unloaded_service_stays_unloaded(self):
        self.loaded = False
        with setup.pause_service():
            pass
        self.assertFalse(self.loaded)
        self.assertFalse(self.changes)
        self.reply.assert_not_called()

    def test_different_checkout_is_untouched(self):
        self.config["WorkingDirectory"] = str(Path.cwd() / "another-checkout")
        self.plist.write_bytes(plistlib.dumps(self.config))
        with self.assertRaises(RuntimeError), setup.pause_service():
            self.fail("wrong checkout")
        self.assertFalse(self.changes)
        self.assertTrue(self.loaded)

    def test_live_service_must_match_the_plist_and_checkout(self):
        original = self.launch_info
        for key in ("working directory", "path"):
            self.launch_info = original.replace(f"{key} = ", f"{key} = /another")
            with self.subTest(key=key), self.assertRaises(RuntimeError), setup.pause_service():
                self.fail("unexpected live service")
        self.assertFalse(self.changes)
        self.assertTrue(self.loaded)

    def test_cancelling_before_pause_does_nothing(self):
        self.reply.return_value = "cancel"
        with self.assertRaises(KeyboardInterrupt), setup.pause_service():
            self.fail("cancelled")
        self.assertFalse(self.changes)
        self.assertTrue(self.loaded)

    def test_restores_after_normal_exit_and_failures(self):
        for error in (None, TimeoutError, KeyboardInterrupt, EOFError):
            with self.subTest(error=error):
                self.changes.clear()
                with self.assertRaises(error) if error else nullcontext():
                    with setup.pause_service():
                        self.assertFalse(self.loaded)
                        if error:
                            raise error
                self.assertTrue(self.loaded)
                self.assertEqual(self.changes, ["bootout", "bootstrap"])
                self.assertTrue(self.plist.is_file())

    def test_no_duplicate_bootstrap_if_service_already_restored(self):
        with setup.pause_service():
            self.loaded = True
        self.assertEqual(self.changes, ["bootout"])

    def test_restore_when_interrupted_after_bootout_took_effect(self):
        self.interrupt_bootout = True
        with self.assertRaises(KeyboardInterrupt), setup.pause_service():
            self.fail("interrupted")
        self.assertTrue(self.loaded)
        self.assertEqual(self.changes, ["bootout", "bootstrap"])


if __name__ == "__main__":
    unittest.main()
