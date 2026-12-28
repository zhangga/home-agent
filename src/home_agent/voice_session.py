"""Guided enrollment and recognition with one local ERes2NetV2 encoder."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from . import individual as enrollment
from . import speaker_models as models
from .speaker_match import Match, Thresholds, build_template, calibrate, identify
from .speaker_setup import _CALIBRATION, _PASSAGE
from .speakers import (
    MEMBERS, PROFILE_PATH, Profiles, check_sample, checked_names, has_enrollment, load_profiles, save_profiles,
)
from .speech_stream import UtteranceJob


def _names(profiles: Profiles) -> dict[str, str]:
    return {key: profiles.names.get(key, key) for key in sorted(profiles.combined)}


def _members(names: dict[str, str]) -> list[dict]:
    return [{"id": key, "name": name} for key, name in names.items()]


def _check_expected(expected: str | None, names: dict[str, str]) -> None:
    if expected is not None and (not isinstance(expected, str) or expected not in names):
        raise ValueError("请选择本轮名单中的实际说话人")


@dataclass
class _SessionData:
    """Keep raw embeddings private. Only the report is included in a snapshot."""

    templates: dict[str, np.ndarray] = field(default_factory=dict)
    samples: list[np.ndarray] = field(default_factory=list)
    trials: dict[str, list[np.ndarray]] = field(default_factory=dict)
    profiles: Profiles | None = None
    hits: dict[str, int] = field(default_factory=dict)
    result: dict | None = None
    stats: dict[str, dict[str, int]] = field(default_factory=dict)

    def finish(self, channel: int, names: dict[str, str]) -> None:
        if len(names) == 1:  # One-person trial, isolated even from existing registrations.
            label, name = next(iter(names.items()))
            self.finish_member(Profiles({}, Thresholds(), channel, calibrated=False), label, name)
            self.profiles = enrollment.test_profile(self.profiles)
            return
        thresholds = calibrate(self.templates, self.trials)
        self.hits = {
            label: sum(identify(v, self.templates, thresholds).speaker == label for v in samples)
            for label, samples in self.trials.items()
        }
        if not all(self.hits.values()):
            raise ValueError("成员校准失败")
        probes = {k: enrollment.normalized_probes(v) for k, v in self.trials.items()}
        self.profiles = Profiles(self.templates, thresholds, channel, names=names, probes=probes)
        self.trials.clear()

    def finish_member(self, old: Profiles, label: str, name: str) -> None:
        self.profiles = enrollment.with_member(old, label, name, self.templates[label], self.trials[label])
        view = enrollment.test_profile(self.profiles)
        self.hits = {label: sum(identify(v, view.templates, view.thresholds).speaker == label
                                for v in self.trials[label])}
        self.trials.clear()

    def grade(self, match: Match, expected: str | None, names: dict[str, str]) -> None:
        # A selected speaker is used only for grading, never to influence either prediction.
        if expected is not None:
            outcome = "unknown" if match.speaker is None else (
                "correct" if match.speaker == expected else "wrong"
            )
            self.stats[expected][outcome] += 1
        self.result = {
            "speaker": match.speaker, "name": names.get(match.speaker),
            "score": match.score, "margin": match.margin if len(names) > 1 else None, "reason": match.reason,
        }

    def report(self) -> dict:
        view = enrollment.test_profile(self.profiles) if self.profiles and self.profiles.pending else self.profiles
        thresholds = view.thresholds if view else None
        return {
            "hits": self.hits.copy(), "result": self.result.copy() if self.result else None,
            "stats": {key: row.copy() for key, row in self.stats.items()},
            "thresholds": {"score": thresholds.score,
                           "margin": thresholds.margin if len(view.templates) > 1 else None} if thresholds else None,
        }


class VoiceSession:
    def __init__(self, channel: int = 0, *, path: Path = PROFILE_PATH, engine: models.Encoder | None = None):
        self.channel = channel
        self.path = path
        self.engine = engine
        self.cancel()

    def cancel(self) -> None:
        self.phase = "idle"
        self.names: dict[str, str] = {}
        self.member: str | None = None
        self.redo: str | None = None
        self.trial = self.saved = self.individual = False
        self._previous: Profiles | None = None
        self.seconds = 0.0
        self.count = 0
        self.notice = ""
        self.expected: str | None = None
        self._revision = None
        self._data = _SessionData()

    def roster(self) -> dict:
        required = has_enrollment(self.path)
        state = {"required": required, "members": [], "calibrated": False, "error": None,
                 "pending": [], "ready": [], "testMembers": {}}
        if required:
            try:
                profiles = load_profiles(self.path)
                view = enrollment.test_profile(profiles)
            except FileNotFoundError:
                pass
            except (OSError, ValueError):
                state["error"] = "无法读取声纹档案，请检查文件权限或重新登记。"
            else:
                state["members"] = _members(_names(profiles))
                state["pending"] = sorted(profiles.pending)
                state["ready"] = sorted(profiles.probes)
                state["calibrated"] = (profiles.calibrated and len(profiles.templates) >= 2
                                       and profiles.channel == self.channel)
                if profiles.channel != self.channel:
                    state["error"] = "收音声道已改变，请重新登记。"
                elif view:
                    state["testMembers"] = _names(view)
        return state

    def _require_idle(self) -> None:
        if self.phase != "idle":
            raise ValueError("请先结束当前声纹会话")

    def _read(self) -> Profiles:
        try:
            return load_profiles(self.path)
        except (OSError, ValueError) as exc:
            raise ValueError("无法读取声纹档案，请先登记") from exc

    def _unchanged(self) -> bool:
        if self.trial or enrollment.version(self.path) == self._revision:
            return True
        self.cancel()
        self.notice = "声纹名单已变更，本轮已结束。"
        return False

    def start(self, members: dict[str, str], *, redo: str | None = None, trial: bool = False,
              individual: bool = False) -> None:
        self._require_idle()
        if type(trial) is not bool:
            raise ValueError("试读选项无效")
        if redo is not None and (trial or redo not in MEMBERS):
            raise ValueError("请选择一位已登记的成员进行重录")
        names = checked_names(members)
        if type(individual) is not bool or (individual and (len(names) != 1 or trial or redo is not None)):
            raise ValueError("逐人登记每次只选择一位成员")
        revision = None if trial else enrollment.version(self.path)
        previous = None
        data = _SessionData()
        if individual:
            previous = enrollment.read_existing(self.path, self.channel)
            label, name = next(iter(names.items()))
            enrollment.merged_names(previous, label, name)
        if redo is not None:
            old = self._read()
            if redo not in old.templates or old.channel != self.channel or old.pending:
                raise ValueError("请确认重录成员和当前声道与原登记一致")
            data.templates = {k: v for k, v in old.templates.items() if k != redo}
            old_names = _names(old)
            old_names[redo] = names.get(redo, old_names[redo])
            names = checked_names({redo: old_names[redo], **old_names})
        if not (1 if individual or trial else 2) <= len(names) <= 4:
            raise ValueError("请至少选择一位成员" if trial else "请登记 2 至 4 位成员")
        self.cancel()
        self.names, self._revision, self._data = names, revision, data
        self.individual, self._previous = individual, previous
        self.redo, self.trial = redo, trial
        self._next_member()

    def _next_member(self) -> None:
        self.member = next(key for key in self.names if key not in self._data.trials)
        self._data.trials[self.member] = []
        self.phase = "consent"
        self.seconds = 0.0
        self.count = 0

    def start_test(self, expected: str | None = None, *, prepare: bool = False) -> None:
        self._require_idle()
        revision = enrollment.version(self.path)
        view = enrollment.test_profile(self._read())
        if not view or view.channel != self.channel:
            raise ValueError("请先用当前声道完成登记")
        names = _names(view)
        _check_expected(expected, names)
        self.cancel()
        self.names, self._revision, self._data.profiles = names, revision, view
        self.saved = True
        self.phase = "test_ready"
        if not prepare:
            self.advance(expected)

    def advance(self, expected: str | None = None) -> None:
        if self.phase == "consent":
            self.phase = "calibration_ready" if self.member in self._data.templates else "recording"
        elif self.phase == "calibration_ready":
            self.phase = "calibrating"
        elif self.phase in ("test_ready", "review", "result"):
            if self.individual:
                raise ValueError("请先保存这位成员，再开始测试")
            _check_expected(expected, self.names)
            if not self._data.stats:
                self._data.stats = {key: {"correct": 0, "wrong": 0, "unknown": 0} for key in self.names}
            self._data.result = None
            self.expected = expected
            self.phase = "testing"
        else:
            raise ValueError("当前步骤不能跳过")
        self.notice = ""

    def feed(self, job: UtteranceJob) -> None:
        """Release each waveform after inference, including invalid and cancelled input."""
        try:
            if self.phase not in ("recording", "calibrating", "testing") or job.cancelled():
                return
            if not self._unchanged():
                return
            try:
                check_sample(job)
            except ValueError as exc:
                self.notice = f"{exc}，请重读。"
                return
            if self.engine is None:
                try:
                    self.engine = models.load_engine()
                except (ImportError, OSError, ValueError, RuntimeError) as exc:
                    raise RuntimeError("声纹模型加载失败，请检查本机权重") from exc
            if job.cancelled():
                return
            if self.phase == "testing":
                match = self._data.profiles.match(self.engine, job)
                if job.cancelled() or not self._unchanged():
                    return
                self._data.grade(match, self.expected, self.names)
                self.phase, self.notice = "result", ""
                return
            vector = self.engine.embed(job.audio_16k)
            if not job.cancelled() and self._unchanged():
                self.notice = ""
                self._accept(vector, job.voiced_s)
        except ValueError:
            self.notice = "本句未能提取有效声纹，未计入本轮，请在安静环境中重读。"
        finally:
            job.audio_16k = np.empty(0, dtype=np.float32)

    def _accept(self, vector: np.ndarray, seconds: float) -> None:
        if (not np.isfinite(seconds) or vector.shape != (192,) or not np.isfinite(vector).all()
                or not np.linalg.norm(vector)):
            raise ValueError("无效样本")
        if self.phase == "recording":
            self._data.samples.append(vector)
            self.seconds += seconds
            self.count += 1
            if self.seconds >= 60 and self.count >= 6:
                self._data.templates[self.member] = build_template(self._data.samples)
                self._data.samples.clear()
                self.phase = "calibration_ready"
            return
        trials = self._data.trials
        trials[self.member].append(vector)
        if len(trials[self.member]) < len(_CALIBRATION):
            self.phase = "calibration_ready"
        elif len(trials) < len(self.names):
            self._next_member()
        else:
            self._finish()

    def _finish(self) -> None:
        try:
            if self.individual:
                self._data.finish_member(self._previous, self.member, self.names[self.member])
            else:
                self._data.finish(self.channel, self.names)
        except ValueError:
            keep = {k: v for k, v in self._data.templates.items() if self.redo and k != self.redo}
            self._data = _SessionData(templates=keep)
            self._next_member()
            self.notice = "声纹区分度不足。请关闭电视，每次只请一位成员朗读。请重新登记。"
            return
        self.member = None
        self.phase = "review"

    @property
    def can_save(self) -> bool:
        return self.phase in ("review", "result") and not self.trial and not self.saved

    def save(self) -> None:
        if not self.can_save or self._data.profiles is None:
            raise ValueError("当前没有可保存的正式登记")
        if not self._unchanged():
            raise ValueError("声纹名单已变更，请重新登记")
        if self.redo:
            self._data.profiles.registrations = {
                k: v for k, v in self._read().registrations.items() if k != self.redo
            }
        save_profiles(self._data.profiles, self.path)
        self.cancel()
        self.notice = "声纹已保存到本机。"

    def forget(self, label: str) -> None:
        self._require_idle()
        profiles = self._read()
        profiles.forget(label)
        save_profiles(profiles, self.path)
        self.notice = "已撤销声纹，重新登记并校准前暂不区分说话人。"

    def rename(self, label: str, name: str) -> None:
        self._require_idle()
        profiles = self._read()
        if label not in MEMBERS or label not in profiles.combined:
            raise ValueError("这位成员尚未登记")
        profiles.names = checked_names({**_names(profiles), label: name})
        save_profiles(profiles, self.path)
        self.notice = "显示名已更新。"

    def snapshot(self) -> dict:
        calibration = len(self._data.trials.get(self.member, []))
        prompt = ""
        if self.phase == "consent":
            purpose = "仅限本次试读，退出即清空" if self.trial else "确认保存后，本机保留声纹及三句校准特征，用于后续校准和日常识别，不保存录音"
            prompt = f"请本人确认同意提取声纹。{purpose}。"
        elif self.phase == "recording":
            prompt = _PASSAGE[self.count % len(_PASSAGE)]
        elif self.phase in ("calibration_ready", "calibrating"):
            prompt = _CALIBRATION[calibration]
        elif self.phase == "testing":
            prompt = "请一位成员单独说一句日常用语。"
        return {
            "phase": self.phase, "member": self.member, "prompt": prompt, "notice": self.notice,
            "seconds": round(self.seconds, 2), "count": self.count, "calibration": calibration,
            "members": _members(self.names), "trial": self.trial, "redo": self.redo, "saved": self.saved,
            "canSave": self.can_save, "expected": self.expected, "individual": self.individual,
            **self._data.report(),
        }
