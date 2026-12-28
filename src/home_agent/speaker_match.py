"""In-memory speaker template averaging, open-set matching and calibration."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from numbers import Real

import numpy as np


@dataclass(frozen=True, slots=True)
class Thresholds:
    score: float = 0.5
    margin: float = 0.1

    def __post_init__(self) -> None:
        for name, value, limit in (("score", self.score, 1), ("margin", self.margin, 2)):
            if not isinstance(value, Real) or isinstance(value, bool) or not 0 <= value <= limit:
                raise ValueError(f"{name} must be between 0 and {limit}")


@dataclass(frozen=True, slots=True)
class Match:
    speaker: str | None
    score: float
    margin: float
    reason: str
    registration: str | None = field(default=None, repr=False)


def _unit(embedding: np.ndarray) -> np.ndarray:
    vector = np.asarray(embedding)
    # Some encoders preserve a singleton batch dimension.
    if vector.ndim == 2 and vector.shape[0] == 1:
        vector = vector[0]
    if vector.ndim != 1 or not vector.size or vector.dtype.kind not in "iuf":
        raise ValueError("Expected a single numeric speaker vector")
    vector = vector.astype(np.float64, copy=False)
    norm = np.linalg.norm(vector)
    if not np.isfinite(norm) or norm <= 1e-12:
        raise ValueError("Invalid or degenerate speaker vector")
    return vector / norm


def build_template(embeddings: list[np.ndarray]) -> np.ndarray:
    """Give each utterance equal weight regardless of its raw embedding norm."""
    if not len(embeddings):
        raise ValueError("Enrollment requires speech samples")
    samples = np.stack([_unit(item) for item in embeddings])
    return _unit(samples.mean(axis=0))


def identify(
    embedding: np.ndarray,
    templates: dict[str, np.ndarray],
    thresholds: Thresholds = Thresholds(),
) -> Match:
    """Reject weak/ambiguous probes. A single template only provides a score gate."""
    probe = _unit(embedding)
    if not templates:
        return Match(None, -1.0, 0.0, "no_templates")
    labels = list(templates)
    if any(not isinstance(label, str) or not label.strip() for label in labels):
        raise ValueError("Speaker labels must be nonempty strings")
    centers = np.stack([_unit(templates[label]) for label in labels])
    scores = np.clip(centers @ probe, -1.0, 1.0)
    top = int(np.argmax(scores))
    score = float(scores[top])
    runner_up = float(np.partition(scores, -2)[-2]) if len(labels) > 1 else -1.0
    margin = score - runner_up
    if score < thresholds.score:
        return Match(None, score, margin, "low_score")
    if len(labels) > 1 and (margin <= 1e-12 or margin < thresholds.margin):
        return Match(None, score, margin, "ambiguous")
    return Match(labels[top], score, margin, "matched")


def _cuts(floor: float, good: list[float], bad: list[float]) -> list[float]:
    """Place one cut inside each useful gap, away from rounding boundaries."""
    cuts = [floor]
    for unsafe in sorted(set(bad)):
        above = [value for value in good if value > unsafe]
        if above:
            middle = (unsafe + min(above)) / 2
            cuts.append(max(middle, math.nextafter(unsafe, math.inf)))
    return cuts


def calibrate(
    templates: dict[str, np.ndarray],
    trials: dict[str, list[np.ndarray]],
    floors: Thresholds = Thresholds(),
) -> Thresholds:
    """Maximize correct decisions with zero wrong or masked-self accepts on held-out trials.

    A real guest test is still necessary. Recalibrate whenever enrollment changes.
    """
    if len(templates) < 2 or trials.keys() != templates.keys():
        raise ValueError("Calibration requires trials for all enrolled speakers (at least two)")
    good: list[tuple[float, float]] = []
    bad: list[tuple[float, float]] = []
    for owner, samples in trials.items():
        if len(samples) < 3:
            raise ValueError("Provide at least three held-out trials per speaker")
        if identify(templates[owner], templates, Thresholds(0, 0)).speaker != owner:
            raise ValueError("Indistinguishable templates, repeat enrollment")
        others = {name: value for name, value in templates.items() if name != owner}
        for sample in samples:
            # Raising thresholds cannot turn an already rejected probe into a match.
            full = identify(sample, templates, floors)
            if full.speaker is not None:
                target = good if full.speaker == owner else bad
                target.append((full.score, full.margin))
            masked = identify(sample, others, floors)
            if masked.speaker is not None:
                # With two members, masking one leaves no runner-up to test.
                bad.append((masked.score, masked.margin if len(others) > 1 else 2.0))

    scores = _cuts(floors.score, [s for s, _ in good], [s for s, _ in bad])
    margins = _cuts(floors.margin, [m for _, m in good], [m for _, m in bad])
    best = None
    for score in scores:
        for margin in margins:
            if any(s >= score and m >= margin for s, m in bad):
                continue
            count = sum(s >= score and m >= margin for s, m in good)
            # Break ties by tightening the floors as little as possible.
            rank = (count, -(score + margin), score)
            if count and (best is None or rank > best[0]):
                best = (rank, Thresholds(score, margin))
    if best is None:
        raise ValueError("No safe matches on calibration trials, repeat enrollment")
    return best[1]
