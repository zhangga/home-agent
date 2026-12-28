"""Local family speaker identification. Test sessions never need a profile file."""

from __future__ import annotations

import fcntl
import json
import os
import re
import secrets
import stat
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path

import numpy as np

from . import speaker_models as models
from .speaker_match import Match, Thresholds, identify
from .speech_stream import TARGET_SR, UtteranceJob

PROFILE_PATH = Path(".local/voiceprints/profiles-eres2netv2.json")
MEMBERS = ("A", "B", "C", "D")


def checked_names(names: dict[str, str]) -> dict[str, str]:
    if not isinstance(names, dict) or not names.keys() <= set(MEMBERS):
        raise ValueError("请选择 A 到 D 之间的成员代号")
    clean = {}
    for key, name in names.items():
        if not isinstance(name, str) or not name.isprintable() or not 1 <= len(name.strip()) <= 24:
            raise ValueError("成员显示名须为 1–24 个可显示字符")
        clean[key] = name.strip()
    if len({name.casefold() for name in clean.values()}) != len(clean):
        raise ValueError("请给每位成员使用不同的显示名")
    return clean


def check_sample(job: UtteranceJob) -> None:
    if job.truncated or job.dropped_packets:
        raise ValueError("音频缺帧或被截断")
    if job.voiced_s < 1.0 or job.audio_16k.size < TARGET_SR:
        raise ValueError("有效人声不足 1 秒")


@dataclass
class Profiles:
    templates: dict[str, np.ndarray]
    thresholds: Thresholds
    channel: int
    calibrated: bool = True
    names: dict[str, str] = field(default_factory=dict, repr=False)
    probes: dict[str, list[np.ndarray]] = field(default_factory=dict, repr=False)
    pending: dict[str, np.ndarray] = field(default_factory=dict, repr=False)
    # A reusable A–D slot is not an identity. Never derive an ID from biometrics.
    registrations: dict[str, str] = field(default_factory=dict, repr=False)

    @property
    def combined(self) -> dict[str, np.ndarray]:
        """Latest enrollment per person, including drafts not yet in daily use."""
        return self.templates | self.pending

    def forget(self, label: str) -> None:
        if label != "all" and label not in self.combined:
            raise ValueError("这位成员尚未登记")
        for records in (self.templates, self.pending, self.probes, self.names, self.registrations):
            if label == "all":
                records.clear()
            else:
                records.pop(label, None)
        self.calibrated = False

    def match(self, engine: models.Encoder, job: UtteranceJob) -> Match:
        if not self.calibrated or not self.templates:
            return Match(None, -1.0, 0.0, "inactive")
        if isinstance(engine.model_id, str) and engine.model_id != models.Encoder.model_id:
            raise ValueError("声纹档案与当前模型不匹配")
        try:
            check_sample(job)
        except ValueError:
            return Match(None, -1.0, 0.0, "bad_audio")
        audio = job.audio_16k
        result = identify(engine.embed(audio), self.templates, self.thresholds)
        # A pending replacement already has its own name and registration.
        # Keep the old template as a competitor, never as proof of that identity.
        if result.speaker in self.pending:
            return Match(None, result.score, result.margin, "pending")
        # Check long turns for speaker changes. This is not overlap detection.
        if result.speaker is not None and job.duration_s >= 5:
            for part in np.array_split(audio, max(2, round(job.duration_s / 3))):
                other = identify(engine.embed(part), self.templates, self.thresholds)
                if other.speaker != result.speaker:
                    return Match(None, other.score, other.margin, "inconsistent")
        if result.speaker is not None:
            return replace(result, registration=self.registrations.get(result.speaker))
        return result


def _check_vector(vector: np.ndarray) -> None:
    if (not isinstance(vector, np.ndarray) or vector.shape != (192,) or vector.dtype.kind not in "iuf"
            or not np.isfinite(vector).all() or not np.isclose(np.linalg.norm(vector), 1.0, atol=1e-5)):
        raise ValueError("声纹档案特征无效")


def _validate(profiles: Profiles) -> None:
    if type(profiles.calibrated) is not bool or type(profiles.channel) is not int:
        raise ValueError("声纹校准状态或声道无效")
    if not all(isinstance(items, dict) for items in (profiles.templates, profiles.probes, profiles.pending)):
        raise ValueError("声纹档案格式无效")
    if profiles.channel not in (0, 1) or not profiles.combined.keys() <= set(MEMBERS):
        raise ValueError("声纹档案的成员代号或声道无效")
    if not profiles.pending.keys() <= profiles.probes.keys() <= profiles.combined.keys():
        raise ValueError("校准样本与登记成员不一致")
    if (not isinstance(profiles.registrations, dict)
            or not profiles.registrations.keys() <= profiles.combined.keys()
            or any(not isinstance(v, str) or not (v == "legacy-" + k or re.fullmatch("[0-9a-f]{32}", v))
                   for k, v in profiles.registrations.items())):
        raise ValueError("成员登记标识无效")
    checked_names(profiles.names)
    if profiles.thresholds.score < Thresholds().score or profiles.thresholds.margin < Thresholds().margin:
        raise ValueError("声纹门槛低于允许的下限")
    for vector in (*profiles.templates.values(), *profiles.pending.values()):
        _check_vector(vector)
    for samples in profiles.probes.values():
        if not isinstance(samples, list) or len(samples) != 3:
            raise ValueError("每位成员需保留三句校准声纹")
        for vector in samples:
            _check_vector(vector)
    for label, vector in profiles.templates.items():
        if identify(vector, profiles.templates, profiles.thresholds).speaker != label:
            raise ValueError("成员声纹过于接近，请分别重新登记")


def _profile_data(profiles: Profiles) -> dict:
    _validate(profiles)
    data = {
        "version": 1,
        "model": models.Encoder.model_id,
        "calibrated": profiles.calibrated,
        "channel": profiles.channel,
        "score": profiles.thresholds.score,
        "margin": profiles.thresholds.margin,
        "templates": {key: value.tolist() for key, value in profiles.templates.items()},
        "registrations": {k: profiles.registrations.get(k) or secrets.token_hex(16) for k in profiles.combined},
    }
    if profiles.probes:
        data["probes"] = {k: [v.tolist() for v in samples] for k, samples in profiles.probes.items()}
    if profiles.pending:
        data["pending"] = {k: v.tolist() for k, v in profiles.pending.items()}
    names = {key: name for key, name in profiles.names.items() if key in profiles.combined}
    if names:
        data["names"] = names
    return data


@contextmanager
def _profile_store(path: Path):
    """Serialize CLI and service access. Discard any unfinished private write."""
    folder = path.parent
    info = folder.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise PermissionError("声纹目录必须仅当前用户可访问（0700）")
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        if (folder / ".profiles-pending").exists():
            raise ValueError("检测到旧版声纹档案写入中断，请检查档案")
        pending = folder / f".{path.name}.tmp"
        pending.unlink(missing_ok=True)
        yield pending
    finally:
        os.close(fd)


def save_profiles(profiles: Profiles, path: Path = PROFILE_PATH) -> None:
    """Publish one complete, validated enrollment or withdrawal atomically."""
    data = _profile_data(profiles)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with _profile_store(path) as pending:
        fd = os.open(pending, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        try:
            with os.fdopen(fd, "w") as file:
                json.dump(data, file, allow_nan=False)
                file.flush()
                os.fsync(file.fileno())
            # Keep the independent opt-in marker across profile loss.
            (path.parent.parent / ".require-speakers").touch(mode=0o600, exist_ok=True)
            os.replace(pending, path)
            profiles.registrations = data["registrations"]
        finally:
            pending.unlink(missing_ok=True)


def load_profiles(path: Path = PROFILE_PATH) -> Profiles:
    with _profile_store(path):
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077 or info.st_uid != os.getuid():
            raise PermissionError("声纹文件必须仅当前用户可访问（0600）")
        data = json.loads(path.read_text())
    if not isinstance(data, dict) or data.get("version") != 1 or data.get("model") != models.Encoder.model_id:
        raise ValueError("声纹版本或模型不匹配，请重新登记")
    try:
        profiles = Profiles(
            {k: np.asarray(v, dtype=np.float64) for k, v in data["templates"].items()},
            Thresholds(data["score"], data["margin"]),
            data["channel"],
            data["calibrated"],
            data.get("names", {}),
            probes={k: [np.asarray(v, dtype=np.float64) for v in samples]
                    for k, samples in data.get("probes", {}).items()},
            pending={k: np.asarray(v, dtype=np.float64) for k, v in data.get("pending", {}).items()},
        )
        profiles.names = checked_names({k: v for k, v in profiles.names.items() if k in profiles.combined})
        # A pre-upgrade slot survives a rename but not a new enrollment.
        profiles.registrations = data.get("registrations", {k: "legacy-" + k for k in profiles.combined})
        if profiles.registrations.keys() != profiles.combined.keys():
            raise ValueError("成员登记标识缺失")
    except (KeyError, TypeError, AttributeError, OverflowError) as exc:
        raise ValueError("声纹档案格式无效") from exc
    _validate(profiles)
    return profiles


def has_enrollment(path: Path) -> bool:
    # A legacy opt-in must still block unrestricted recording after an upgrade.
    for entry in (path.parent, path.parent.parent / ".require-speakers", path.parent.parent / "speaker-model.json"):
        try:
            entry.lstat()
        except FileNotFoundError:
            continue
        except OSError:
            # Inaccessible storage is not evidence that nobody enrolled.
            return True
        return True
    return False


class SpeakerGate:
    """Only calibrated profiles can identify a speaker for daily capture."""

    def __init__(self, channel: int, path: Path = PROFILE_PATH, *, required: bool = False):
        self.channel = channel
        self.path = path
        self.required = required or has_enrollment(path)
        self.engine: models.Encoder | None = None
        self.load_error = False

    @property
    def needs_retry(self) -> bool:
        return self.load_error

    def revision(self) -> tuple[int, int, int] | None:
        if not self.required:
            self.required = has_enrollment(self.path)
        if not self.required:
            return None
        # Each enrollment/withdrawal replaces the inode, including an empty roster.
        try:
            info = self.path.lstat()
            return info.st_ino, info.st_ctime_ns, self.path.parent.stat().st_ctime_ns
        except FileNotFoundError:
            # Required but absent profiles block daily recording.
            return 0, 0, 0

    def prepare(self) -> Profiles | None:
        if self.needs_retry:
            return None
        try:
            profiles = load_profiles(self.path)
        except FileNotFoundError:
            return None
        if not profiles.calibrated or profiles.channel != self.channel or len(profiles.templates) < 2:
            return None
        if self.engine is None:
            try:
                self.engine = models.load_engine()
            except Exception:
                # Avoid retrying expensive failed loads on every utterance.
                self.load_error = True
                raise
        return profiles

    def match(self, job: UtteranceJob) -> Match:
        profiles = self.prepare()
        if profiles is None or self.engine is None:
            return Match(None, -1.0, 0.0, "inactive")
        return profiles.match(self.engine, job)

    def continues_public(self, job: UtteranceJob, owner: str) -> bool:
        """Compare a short follow-up to one enrolled owner. Never issue a registration."""
        if (not job.in_followup or job.truncated or job.dropped_packets
                or not .55 <= job.voiced_s < 1 or owner not in MEMBERS):
            return False
        profiles = self.prepare()
        if (not profiles or not self.engine or owner not in profiles.templates
                or owner in profiles.pending or not profiles.registrations.get(owner)):
            return False
        # Match against the full roster, including competitors, with the
        # calibrated thresholds. This proof cannot authorize a household action.
        probe = self.engine.embed(job.audio_16k)
        return identify(probe, profiles.templates, profiles.thresholds).speaker == owner
