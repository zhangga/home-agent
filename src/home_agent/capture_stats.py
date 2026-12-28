"""Anonymous, process-local diagnostics for daily recording."""

from __future__ import annotations

import threading
from collections import Counter
from numbers import Real

from .speaker_match import Match
from .speech_stream import TARGET_SR, UtteranceJob

_REASONS = {
    "low_score", "ambiguous", "inconsistent", "too_short", "dropped_packets", "truncated",
    "bad_audio", "inactive", "no_templates", "asr_empty", "asr_error", "queue_full",
    "separation_uncertain", "separation_error",
}


def _reason(job: UtteranceJob, reason: str) -> str:
    if reason == "bad_audio":
        if job.truncated:
            return "truncated"
        if job.dropped_packets:
            return "dropped_packets"
        if job.voiced_s < 1.0 or job.audio_16k.size < TARGET_SR:
            return "too_short"
    if reason == "pending":
        return "inactive"
    return reason if reason in _REASONS else "asr_error"


def _metric(value: float, lower: float, upper: float) -> float | None:
    if isinstance(value, Real) and not isinstance(value, bool) and lower <= value <= upper:
        return round(float(value), 4)
    return None


class CaptureStats:
    """Shared by the receiver (queue drops), inference worker and admin clients."""

    def __init__(self):
        self._lock = threading.Lock()
        self._separator = "missing"
        self._separated = 0
        self._processed = 0
        self._wakes = 0
        self._identified = 0
        self._unidentified = 0
        self._reasons = Counter()
        self._recent = []

    def set_separator(self, status: str) -> None:
        with self._lock:
            self._separator = status if status in ("ready", "missing", "error", "disabled") else "error"

    def separated_pair(self) -> None:
        with self._lock:
            self._separated += 1

    def record_wake(self) -> None:
        with self._lock:
            self._wakes += 1

    def _record_event_locked(self, job: UtteranceJob, reason: str, match: Match | None = None) -> None:
        reason = _reason(job, reason)
        score = margin = None
        # Inactive profiles and invalid samples carry placeholders (-1, 0).
        if match is not None and match.reason in ("low_score", "ambiguous", "inconsistent", "matched"):
            score = _metric(match.score, -1, 1)
            margin = _metric(match.margin, 0, 2)
        when = job.observed_at
        if when.tzinfo is None:
            when = when.astimezone()
        event = {"at": when.isoformat(), "reason": reason, "score": score, "margin": margin}
        self._reasons[reason] += 1
        # A queue drop may arrive before inference finishes on an earlier job.
        self._recent.insert(0, (when.timestamp(), event))
        self._recent.sort(key=lambda item: item[0], reverse=True)
        del self._recent[20:]

    def record_utterance(
        self,
        job: UtteranceJob,
        match: Match | None = None,
        *,
        identified: bool = False,
    ) -> None:
        with self._lock:
            self._processed += 1
            if identified:
                self._identified += 1
            elif match is not None and match.reason != "inactive":
                self._unidentified += 1
                self._record_event_locked(job, match.reason, match)

    def reject(self, job: UtteranceJob, reason: str, match: Match | None = None) -> None:
        with self._lock:
            self._record_event_locked(job, reason, match)

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "separator": self._separator,
                "separated": self._separated,
                "processed": self._processed,
                "wakes": self._wakes,
                "identified": self._identified,
                "unidentified": self._unidentified,
                "rejected": self._reasons.total(),
                "reasons": dict(self._reasons),
                "recent": [event.copy() for _, event in self._recent],
            }
