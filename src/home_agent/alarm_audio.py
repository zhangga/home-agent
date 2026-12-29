"""Short local alarm sounds. No audio files, shared gain changes or background output."""
from __future__ import annotations

from concurrent.futures import Executor, Future, wait
from dataclasses import dataclass, field
import logging
import time
from typing import Callable

import numpy as np

from .local_timer import ActiveTimer
from .stream_tts import clean_for_speech

RING_LEVELS = (0.45, 0.72, 1.0)
RING_INTERVAL = 3.0
SPEECH_WAIT = .5


def alarm_tone(rate: int) -> np.ndarray:
    """Three bright, short pulses with soft edges and a pause before speech."""
    samples = np.zeros(round(rate * 1.1), dtype=np.float32)
    t = np.arange(round(rate * .24)) / rate
    envelope = (1 - np.exp(-t / .008)) * np.exp(-t / .16) * np.minimum(1, (.24 - t) / .035)
    fundamental = 2 * np.pi * 880 * t
    pulse = envelope * (.21 * np.sin(fundamental) + .04 * np.sin(2 * fundamental))
    for offset in (0, .3, .6):
        start = round(rate * offset)
        samples[start:start + len(pulse)] = pulse
    return samples


@dataclass(eq=False)
class AlarmPlayback:
    """One pending ring. Rotate due alarms between rounds on the single room player."""
    timer: ActiveTimer
    generation: int
    round_index: int = 0
    next_round: float = 0
    speech: Future | None = field(default=None, repr=False)

    def play_round(self, player, synth, settings: dict, allowed: Callable[[], bool], executor: Executor,
                   on_tone: Callable[[ActiveTimer], None]) -> bool:
        cancel = self.timer.cancel
        rate = player.output_rate()
        gain = settings["alarm_volume"]
        if settings["alarm_gradual"]:
            gain *= RING_LEVELS[self.round_index]

        def play(samples: np.ndarray) -> bool:
            return (not cancel.is_set() and allowed()
                    and player.play_pcm(samples, rate, cancel, generation=self.generation, gain=gain))

        # The tone must work even when speech synthesis is cold or unavailable.
        if not play(alarm_tone(rate)):
            return False
        if not self.round_index:
            on_tone(self.timer)
        if cancel.is_set() or not allowed():
            return False
        text = clean_for_speech(self.timer.message)
        if synth is None:
            if not player.speak(text, cancel, generation=self.generation):
                return False
        else:
            if self.speech is None:
                self.speech = executor.submit(synth, text, rate, cancel.is_set)
            # Don't let a stalled speech engine delay the next ring. The same
            # result can still be used in a later round if synthesis recovers.
            until = time.monotonic() + SPEECH_WAIT
            while not self.speech.done() and not cancel.is_set() and time.monotonic() < until:
                wait([self.speech], timeout=.02)
            if self.speech.done() and not cancel.is_set():
                try:
                    samples = self.speech.result()
                except Exception as exc:
                    logging.getLogger(__name__).warning("Alarm speech unavailable (%s)", type(exc).__name__)
                    self.speech = None
                else:
                    if samples is not None and not play(samples):
                        return False
        self.round_index += 1
        self.next_round = time.monotonic() + RING_INTERVAL
        return not cancel.is_set()
