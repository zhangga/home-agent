"""Enroll one person at a time without publishing an uncalibrated daily roster."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import numpy as np

from .speaker_match import Thresholds, build_template, calibrate, identify
from .speakers import Profiles, checked_names, load_profiles


def version(path: Path) -> tuple[int, int] | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    return info.st_ino, info.st_ctime_ns


def read_existing(path: Path, channel: int) -> Profiles:
    try:
        profile = load_profiles(path)
    except FileNotFoundError:
        return Profiles({}, Thresholds(), channel, calibrated=False)
    except (OSError, ValueError) as exc:
        raise ValueError("无法读取声纹档案，不能追加登记") from exc
    if profile.channel != channel:
        raise ValueError("收音声道已改变，请恢复原声道或重新登记全组")
    return profile


def normalized_probes(samples: list[np.ndarray]) -> list[np.ndarray]:
    """Keep the held-out utterances separate, never mix them into a template."""
    if len(samples) != 3 or any(v.shape != (192,) for v in samples):
        raise ValueError("每人需要三句有效的校准声纹")
    return [build_template([v]) for v in samples]


def merged_names(old: Profiles, label: str, name: str) -> dict[str, str]:
    return checked_names({**{k: old.names.get(k, k) for k in old.combined}, label: name})


def _checked_thresholds(templates, probes) -> Thresholds:
    thresholds = calibrate(templates, probes) if len(templates) > 1 else Thresholds()
    for label, samples in probes.items():
        if (identify(templates[label], templates, thresholds).speaker != label or
                not any(identify(v, templates, thresholds).speaker == label for v in samples)):
            raise ValueError("声纹区分度不足，请重新登记")
    return thresholds


def with_member(old: Profiles, label: str, name: str, template: np.ndarray,
                probes: list[np.ndarray]) -> Profiles:
    """Build a new snapshot. Existing daily templates survive incomplete legacy upgrades."""
    names = merged_names(old, label, name)
    templates = old.combined | {label: template}
    samples = old.probes | {label: normalized_probes(probes)}
    ready = {k: templates[k] for k in samples}
    thresholds = _checked_thresholds(ready, samples)
    registrations = {k: v for k, v in old.registrations.items() if k != label}
    if len(ready) >= 2 and ready.keys() == templates.keys():
        return Profiles(templates, thresholds, old.channel, names=names, probes=samples, registrations=registrations)
    return replace(old, names=names, probes=samples, pending=old.pending | {label: template},
                   registrations=registrations)


def test_profile(profile: Profiles) -> Profiles | None:
    """An ephemeral test view may have a single speaker. Never save it as a daily roster."""
    if not profile.pending:
        return profile if profile.calibrated and len(profile.templates) >= 2 else None
    templates = {k: profile.combined[k] for k in profile.probes}
    thresholds = _checked_thresholds(templates, profile.probes)
    return Profiles(templates, thresholds, profile.channel, names={k: profile.names.get(k, k) for k in templates},
                    probes=profile.probes)
