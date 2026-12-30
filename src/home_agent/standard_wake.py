"""Experience-first resident voice controller backed by standard SuperAgent `homeagent`.

Voice I/O only:
- Local fast paths: interrupt/stop, relay quick-cancel, clock, countdown timers,
  volume controls and explicit playback repeats.
- Everything else goes straight to the standard `homeagent` SuperAgent instance
  via `HomeVoiceBridge` (protocol 0.2 external connector `home-voice`).
- Voiceprints act as a non-blocking personalization tag (never rejecting an
  unrecognized family member in normal mode).
- Supports one native or local spoken transition per turn + sentence-level
  pipelined TTS playback, plus 12-second multi-person continuous follow-up.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import random
import re
import sqlite3
import threading
import time
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Callable

from pypinyin import Style, lazy_pinyin

from .alarm_audio import AlarmPlayback, RING_LEVELS
from .family_notes import FamilyNotes
from .followup import expects_reply, judge_followup, prepare_followup_weights, warm_followup_models
from .home_delivery import play_next_room_relay
from .home_store import HouseholdStore
from .home_voice_bridge import HomeVoiceBridge, VoiceReply, VoiceTurnStream
from .local_timer import ActiveTimer, LocalTimerManager
from .playback_controls import PlaybackCommand, adjust_volume, playback_command
from .qa_settings import load_wake_names
from .room_speech import LOCAL_TRANSITIONS, WAKE_ACKNOWLEDGEMENT, notice_chime
from .stream_tts import PipelinedSpeaker, clean_for_speech
from .timer_commands import TimerCommand, clock_question, format_duration_zh, parse_timer_command, spoken_time
from .usb_voice import prepare_tts
from .wake_turn import DEFAULT_WAKE_NAMES, WakeRequest, WakeTurn
from .wifi_voice import log_turn_error, play_cue, report_playback_error

FOLLOWUP_SECONDS = 12.0
# Refresh only on demand, shortly before Ollama's default five-minute eviction.
FOLLOWUP_WARM_SECONDS = 240.0
REPLAY_SECONDS = 180.0
LOCAL_TRANSITION_DELAY = 1.5
_STOP_WORDS = frozenset({
    "停", "停止", "停一下", "暂停", "别说了", "不用说了", "不要说了",
    "停止播放", "停止播报", "闭嘴", "行了", "好了别说了",
})
_CANCEL_RELAY_WORDS = frozenset({
    "取消", "别发了", "不要发了", "不用发了", "取消发送", "取消传话", "算了", "先别发",
})
_NOISE_FILLERS = frozenset({"", "噢", "哦", "啊", "呃"})
_FILLER_WORDS = frozenset({
    "", "嗯", "嗯嗯", "噢", "哦", "啊", "呃", "好", "好的", "行",
    "我知道了", "嗯我知道了", "知道了", "谢谢", "好的谢谢",
})


def _words(text: str) -> str:
    return re.sub(r"[\W_]", "", text or "").casefold()


def _echo_token(words: str) -> bytes:
    return hashlib.sha256(words.encode("utf-8")).digest()


def _best_window_match(needle: str | list[str], haystack: str | list[str]) -> float:
    ln, lh = len(needle), len(haystack)
    if ln == 0 or lh == 0:
        return 0.0
    if lh <= ln + 4:
        matcher = SequenceMatcher(None, needle, haystack, autojunk=False)
        matched = sum(block.size for block in matcher.get_matching_blocks())
        return 0.5 * matcher.ratio() + 0.5 * (matched / ln)
    win = min(lh, int(ln * 1.4) + 4)
    step = max(1, ln // 4)
    best = 0.0
    starts = list(range(0, lh - win + 1, step))
    tail = lh - win
    if not starts or starts[-1] != tail:
        starts.append(tail)
    for start in starts:
        segment = haystack[start:start + win]
        matcher = SequenceMatcher(None, needle, segment, autojunk=False)
        matched = sum(block.size for block in matcher.get_matching_blocks())
        score = 0.5 * matcher.ratio() + 0.5 * (matched / ln)
        if score > best:
            best = score
    return best


def _is_fuzzy_echo(normalized: str, spoken_words: str) -> bool:
    """Catch speaker playback recaptured during overlap even with ASR substitutions."""
    if len(normalized) < 5 or not spoken_words:
        return False
    recent = spoken_words[-240:]
    char_score = _best_window_match(normalized, recent)
    if len(normalized) < 10 and char_score >= 0.65:
        return True
    if len(normalized) >= 10 and char_score >= 0.58:
        return True
    if char_score < 0.35:
        return False
    u_syl = [s.casefold() for s in lazy_pinyin(normalized, style=Style.NORMAL) if s.strip()]
    s_syl = [s.casefold() for s in lazy_pinyin(recent, style=Style.NORMAL) if s.strip()]
    syl_score = _best_window_match(u_syl, s_syl)
    if len(normalized) >= 10:
        return syl_score >= 0.62 or (char_score >= 0.50 and syl_score >= 0.56)
    return syl_score >= 0.70 or (char_score >= 0.58 and syl_score >= 0.62)


@dataclass
class _EngineShim:
    timeout_s: int = 60


@dataclass
class _Candidate:
    """Only retain text and turn metadata while checking an interjection."""
    text: str
    speaker: str | None
    invalidated: threading.Event
    speech_end_at: float


@dataclass(frozen=True)
class _LastReply:
    text: str = field(repr=False)
    expires: float
    generation: int
    scope: tuple


@dataclass
class _VoiceTurn:
    request: WakeRequest
    epoch: threading.Event
    generation: int
    speech_end: float | None
    speaker_id: str
    speaker_name: str
    speaker_role: str
    local_reply: str | None = None
    control: PlaybackCommand | None = None
    timer_command: TimerCommand | None = None
    health_check: bool = False
    replay_scope: tuple | None = None
    wake_ack: bool = False
    cue_warning: str = ""
    answer_start: float | None = None
    qa_ms: int | None = None
    stream: VoiceTurnStream | None = None
    answer: str = ""
    deferred: _Candidate | None = None
    allow_local_transition: bool = True


class StandardVoiceWake:
    """Drop-in replacement for ResidentWake backed by standard `ovsa` `homeagent`."""

    def __init__(
        self,
        player,
        gate,
        store: HouseholdStore,
        bridge: HomeVoiceBridge,
        path: Path,
        *,
        synth=None,
        warmup: Callable[[], None] = prepare_tts,
        stats=None,
        on_ambient: Callable[..., Any] | None = None,
        suspended: Callable[[], bool] = lambda: False,
        judge: Callable[[str, str, str], str] = judge_followup,
        prewarm_followups: bool = False,
    ):
        self.player = player
        self.gate = gate
        self.store = store
        self.family_notes = FamilyNotes()
        self.last_final_reply: _LastReply | None = None
        self.bridge = bridge
        self.path = path
        self.warmup = warmup
        self.stats = stats
        self.on_ambient = on_ambient
        self.suspended = suspended
        self.judge = judge
        self.health_check: Callable[[], str] | None = None
        self.engine = _EngineShim(timeout_s=60)
        self.speaker = PipelinedSpeaker(player, synth=synth)

        self.names_path = path.with_name("wake-names.json")
        self.names = load_wake_names(self.names_path)
        self.wake = WakeTurn(self.names or DEFAULT_WAKE_NAMES, reply_s=self.engine.timeout_s + 1)

        self.lock = threading.Condition()
        self.enabled = not path.is_symlink() and path.is_file()
        self.stopping = False
        self.prepared = False
        self.failed = False
        self.cancel_start = threading.Event()
        self.revision = None

        self.current: _VoiceTurn | None = None
        self.queued: _VoiceTurn | None = None
        self.speaking = False
        self._followup_until = 0.0
        self._followup: _VoiceTurn | None = None
        self._announcement: threading.Event | None = None
        self._tail_turn: _VoiceTurn | None = None
        self._tail_cancel: threading.Event | None = None
        self.checks = ThreadPoolExecutor(max_workers=1, thread_name_prefix="wake-followup")
        self._checking: Future | None = None
        self._preheater = (ThreadPoolExecutor(max_workers=1, thread_name_prefix="followup-warmup")
                           if prewarm_followups else None)
        self._warming: Future | None = None
        self._warm_until = 0.0

        self.history: deque[dict] = deque(maxlen=20)
        self.output: deque[list[float]] = deque(maxlen=16)
        self.echo: tuple[bytes, float] | None = None
        self.spoken_words = ""

        self.identity = ThreadPoolExecutor(max_workers=1, thread_name_prefix="wake-identity")
        self._alarm_speech = ThreadPoolExecutor(max_workers=1, thread_name_prefix="alarm-speech")
        self._ring_queue: list[AlarmPlayback] = []
        self._ringing: ActiveTimer | None = None
        self._announce_queue: deque[tuple[str, bool, bool]] = deque(maxlen=8)
        self.timers = LocalTimerManager(store=store, on_ring=self._on_timer_fired, autostart=False,
                                        recover_missed=lambda: self.enabled and bool(self.names) and not self.suspended())
        self.timers.start()
        self.worker = threading.Thread(target=self._serve, name="standard-wake", daemon=True)
        self.worker.start()

    # ------------------------------------------------------------------
    # Lifecycle & AdminRuntime compatibility
    # ------------------------------------------------------------------
    def recover_worker(self) -> bool:
        with self.lock:
            if self.stopping or not self.enabled or self.worker.is_alive():
                return False
            self.prepared = False
            self.worker = threading.Thread(target=self._serve, name="standard-wake", daemon=True)
            self.worker.start()
            return True

    def enable(self, value: bool) -> None:
        with self.lock:
            if value:
                if self.path.is_symlink() or self.path.parent.is_symlink():
                    raise OSError
                self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                self.path.touch(mode=0o600)
            else:
                self.path.unlink(missing_ok=True)
            if self.enabled == value:
                return
            self.enabled = value
            self.cancel_start.set()
            self.cancel_start = threading.Event()
            self.prepared = False
            self.failed = False
            self.reset("已关闭唤醒" if not value else "已重新启动")

    def close(self) -> None:
        self.timers.close()
        with self.lock:
            self.stopping = True
            self.cancel_start.set()
            self.reset("服务已停止")
            self.lock.notify_all()
        self.worker.join(timeout=15)
        if self._preheater is not None:
            self._preheater.shutdown(wait=False, cancel_futures=True)
        self.checks.shutdown(wait=True, cancel_futures=True)
        self.identity.shutdown(wait=True, cancel_futures=True)
        self._alarm_speech.shutdown(wait=False, cancel_futures=True)

    def observe(self, frame) -> str | None:
        generation = self.player.generation
        self.player.observe(frame)
        if not self.enabled:
            return None
        if self.player.generation != generation:
            return "阵列连接变化，已中断"
        return None

    def track(self, job) -> None:
        with self.lock:
            if not job.cancelled() and self._in_followup_locked():
                job.in_followup = True

    def checked(self, job) -> None:
        pass

    def before_asr(self, job, speaker) -> None:
        # Voiceprint never cancels an active turn in experience-first mode.
        pass

    def cancel_turn(self, reason: str) -> None:
        with self.lock:
            self.wake.cancel()
            self._cancel_locked(reason)

    def reset(self, reason: str = "模式切换，已中断") -> None:
        with self.lock:
            if self._ringing and not self.player.ready:
                self._ringing.output_lost = True
            for alarm in self._ring_queue:
                self.timers.finish(alarm.timer, missed=not self.player.ready or self.stopping)
            self._ring_queue.clear()
            self.wake.cancel()
            self._cancel_locked(reason)
            self.echo = None
            self.spoken_words = ""
            self.last_final_reply = None

    def interrupt_for_mode(self, mode: str) -> None:
        if mode == "guest":
            with self.lock:
                self._announce_queue.clear()
                self.reset("切换到访客模式，已中断")
        else:
            self.interrupt_announcement()

    def interrupt_announcement(self) -> None:
        with self.lock:
            if self._announcement:
                self._announcement.set()
                self.player.stop_playback()

    def _close_followup_locked(self) -> None:
        if self._followup is not None:
            try:
                self._followup.epoch.followup_until = 0
            except AttributeError:
                pass
        self._followup_until = 0.0
        self._followup = None

    def _in_followup_locked(self) -> bool:
        if self._followup is None:
            return False
        if (time.monotonic() >= self._followup_until
                or self._followup.epoch.is_set()
                or self._followup.generation != self.player.generation):
            self._close_followup_locked()
            return False
        return True

    def _cancel_tail_locked(self) -> None:
        if self._tail_cancel is not None:
            self._tail_cancel.set()
            self._tail_cancel = None
        if self._tail_turn is not None:
            stream = self._tail_turn.stream
            if stream is not None:
                self.bridge.cancel(stream.turn_id)
                stream.close()
            self._tail_turn = None

    def _cancel_locked(self, reason: str) -> None:
        if self._checking is not None:
            self._checking.cancel()
        self._close_followup_locked()
        self._cancel_tail_locked()
        if self._announcement:
            self._announcement.set()
            self.player.stop_playback()
        if self.current:
            self.current.request.cancelled.set()
            if self.current.stream is not None:
                self.bridge.cancel(self.current.stream.turn_id)
                self.current.stream.close()
            if not self.current.wake_ack:
                self._record_turn(self.current, reason)
            self.player.stop_playback()
        self.current = None
        self.queued = None
        self.speaking = False
        self.lock.notify_all()

    def _record(
        self,
        status: str,
        ms: int | None = None,
        qa_ms: int | None = None,
        *,
        speaker: str | None = None,
        text: str | None = None,
    ) -> None:
        entry: dict = dict(time=time.strftime("%H:%M:%S"), status=status, ms=ms, qaMs=qa_ms)
        if speaker:
            entry["speaker"] = speaker
        if text:
            entry["text"] = text
        self.history.appendleft(entry)

    def _record_turn(self, item: _VoiceTurn, status: str) -> None:
        ms = None
        if item.answer_start is not None and item.speech_end is not None:
            first = self.player.first_output_at
            if isinstance(first, (float, int)) and first >= item.answer_start:
                ms = round((first - item.speech_end) * 1000)
        if item.cue_warning and item.cue_warning != status:
            status += f"（{item.cue_warning}）"
        self._record(status, ms, item.qa_ms, speaker=item.speaker_name, text=item.request.question)

    def recent_turns(self) -> list[dict]:
        with self.lock:
            return [dict(item) for item in self.history if item.get("text")]

    def snapshot(self, paused: bool) -> dict:
        with self.lock:
            raw_mode = getattr(self.player, "mode", "array")
            output_mode = raw_mode if raw_mode in ("array", "mac") else "array"
            mac_output = output_mode == "mac"
            bridge_ready = self.bridge.connected
            if not self.names:
                state, detail = "unavailable", "无法读取唤醒名字，请编辑并重新保存。"
            elif not self.enabled:
                state, detail = "off", "已关闭唤醒"
            elif paused:
                state, detail = "paused", "监听暂停、测试、登记或切换模型期间暂停唤醒"
            elif not self.player.ready:
                state = "offline"
                detail = "未检测到可用的 Mac 音频输出设备" if mac_output else "等待已配对并启用播放的 XVF3800"
            elif self.failed:
                state, detail = "unavailable", "本地语音合成准备失败，正在自动重试"
            elif not self.prepared:
                state, detail = "starting", "正在准备本地语音合成"
            elif self._announcement:
                state, detail = "speaking", "正在播报家庭提醒或传话"
            elif self.current and self.current.wake_ack:
                state, detail = "speaking", "已唤醒，正在回应"
            elif self.current:
                if self.speaking:
                    state, detail = "speaking", ("回答正通过 Mac 本机播报" if mac_output else "回答正通过 Wi-Fi 发送到音箱")
                else:
                    state, detail = "thinking", "麦克正在思考或调用工具"
            elif self._in_followup_locked():
                state, detail = "waiting", f"已播完，{int(FOLLOWUP_SECONDS)} 秒内全家可直接追问"
            elif self.wake.waiting():
                state, detail = "waiting", "已唤醒，请继续说出问题"
            elif not bridge_ready:
                state = "ready"
                detail = "本机快指令可用；正在等待标准实例 homeagent 连接（运行 ovsa start homeagent）"
            else:
                state = "ready"
                detail = ("当前通过 Mac 本机播报 · 已连接标准麦克实例" if mac_output
                          else "已连接 XVF3800 与标准麦克实例")
            return dict(
                enabled=self.enabled,
                names=list(self.names),
                state=state,
                detail=detail,
                history=list(self.history),
                followupSeconds=int(FOLLOWUP_SECONDS),
                output=output_mode,
                agent={
                    "instance": "homeagent",
                    "ready": bridge_ready,
                    "session": self.bridge.cached_session(),
                },
                activeTimers=self.timers.active_count(),
            )

    def reset_agent_session(self, reason: str = "manual") -> dict:
        """Silently trigger `/new` on standard `homeagent` when no voice turn is active."""
        with self.lock:
            if self.current is not None or self._announcement is not None:
                raise ValueError("麦克正在回复或播报中，请稍后再重置会话。")
            previous = self._followup or self._tail_turn
        if not self.bridge.connected:
            raise RuntimeError("标准麦克实例 homeagent 尚未连接，请先启动实例。")
        res = self.bridge.reset_session(reason=reason)
        if not res.get("ok"):
            err = str(res.get("error") or "")
            mapping = {
                "turn_in_progress": "麦克正在处理对话，请稍后再重置会话。",
                "reset_in_progress": "正在重置会话中，请稍候。",
                "not_started": "麦克语音频道尚未就绪，请稍后再试。",
                "not_connected": "标准麦克实例 homeagent 尚未连接。",
                "timeout": "等待麦克开启新会话超时，请稍后重试。",
            }
            raise RuntimeError(mapping.get(err) or str(res.get("text") or "重置会话失败，请稍后重试。"))
        with self.lock:
            self.last_final_reply = None
            if previous is not None and (previous is self._followup or previous is self._tail_turn):
                self._close_followup_locked()
                self._cancel_tail_locked()
            self._record("已静默重置麦克会话")
        return {
            "ok": True,
            "thread_id": res.get("thread_id") or "",
            "text": res.get("text") or "已开启新会话",
            "session": res.get("session") or self.bridge.cached_session(),
        }

    def set_agent_auto_reset(self, enabled: bool) -> dict:
        """Enable or disable automatic living-room session resets at runtime."""
        if not self.bridge.connected:
            raise RuntimeError("标准麦克实例 homeagent 尚未连接，请先启动实例。")
        res = self.bridge.set_auto_reset(bool(enabled))
        if not res.get("ok"):
            raise RuntimeError("切换会话自动重置开关失败，请稍后重试。")
        return {
            "ok": True,
            "enabled": bool(res.get("enabled", enabled)),
            "session": res.get("session") or self.bridge.cached_session(),
        }

    # ------------------------------------------------------------------
    # Proactive announcements (local timer, WeChat fallback, SuperAgent send)
    # ------------------------------------------------------------------
    def _on_timer_fired(self, timer: ActiveTimer) -> None:
        """Give explicit alarms priority over a long-running Q&A, never over another ring."""
        allowed = self._can_announce(ignore_quiet_hours=True)
        with self.lock:
            if not allowed or self.stopping or not self.enabled or self.suspended() or timer.cancel.is_set():
                self.timers.finish(timer)
                return
            if not self.player.ready or not self.prepared:
                self.timers.finish(timer, missed=True)
                return
            if self.current and not self.current.timer_command:
                self._cancel_locked("计时到点，已中断")
            self._ring_queue.append(AlarmPlayback(timer, self.player.generation))
            self.lock.notify_all()

    def _play_alarm(self, alarm: AlarmPlayback) -> None:
        timer = alarm.timer
        cancel = timer.cancel

        def allowed() -> bool:
            return (not cancel.is_set() and self.enabled and not self.stopping and not self.suspended()
                    and self.player.generation == alarm.generation and self.player.ready
                    and self._can_announce(ignore_quiet_hours=True))

        with self.lock:
            if self.current or self._announcement:
                self._ring_queue.append(alarm)
                return
            self._ringing = timer
            self._announcement = cancel
            interval = [time.monotonic(), float("inf")]
            self.output.append(interval)
            words = _words(clean_for_speech(timer.message))
            self.echo = (_echo_token(words), float("inf"))
            self.spoken_words = words
        again = False
        try:
            # Keep stop and snooze available during the quiet gaps, including
            # immediately after the last round. A second alarm can take its turn.
            while not cancel.is_set():
                now = time.monotonic()
                with self.lock:
                    if alarm.next_round > now and any(
                            a.next_round <= now and not a.timer.cancel.is_set() for a in self._ring_queue):
                        again = alarm.round_index < len(RING_LEVELS)
                        return
                if now < alarm.next_round:
                    cancel.wait(min(.1, alarm.next_round - now))
                    continue
                if alarm.round_index >= len(RING_LEVELS) or not allowed():
                    return
                settings = self.store.get_output_settings()
                if not alarm.play_round(self.player, self.speaker.synth, settings, allowed, self._alarm_speech,
                                        self.timers.confirm_tone):
                    return
        except Exception as exc:
            report_playback_error("alarm", exc)
        finally:
            with self.lock:
                interval[1] = time.monotonic() + 0.35
                self._ringing = None
                self._announcement = None
                self.echo = (_echo_token(words), time.monotonic() + 3.0)
                if again and not cancel.is_set():
                    self._ring_queue.append(alarm)
                else:
                    self.timers.finish(timer, missed=timer.output_lost or not cancel.is_set() or not self.player.ready)
                self.lock.notify_all()

    def _can_announce(self, ignore_quiet_hours: bool) -> bool:
        try:
            state = self.store.get_state()
            return not state["guest_mode"] and (ignore_quiet_hours or not state["in_quiet_hours"])
        except (sqlite3.Error, OSError, RuntimeError):
            return False

    def enqueue_announcement(self, text: str, *, ignore_quiet_hours: bool = False, chime: bool = True) -> bool:
        clean = clean_for_speech(text)
        if not clean or not self._can_announce(ignore_quiet_hours):
            return False
        with self.lock:
            self._announce_queue.append((clean, ignore_quiet_hours, chime))
            self.lock.notify_all()
        return True

    def _play_relay(self, text: str) -> str | None:
        generation = self.player.generation
        output = "Mac 当前输出" if getattr(self.player, "mode", None) == "mac" else "客厅音箱"
        return self.announce(output, text, expected_generation=generation)

    def announce_missed(self, text: str) -> bool | None:
        """None means busy/offline. False means interrupted, so don't start over."""
        return self.announce(True, text, chime=False, missed=True)

    def announce(self, key, body: str, epoch=None, *, expected_generation=None,
                 ignore_quiet_hours: bool = False, chime: bool = True, missed: bool = False):
        """Play a proactive announcement immediately if the speaker is idle."""
        clean = clean_for_speech(body)
        if not clean or not self._can_announce(ignore_quiet_hours):
            return None
        with self.lock:
            if missed and (self.suspended() or self._ring_queue or self._in_followup_locked()):
                return None
            if (not self.enabled or not self.prepared or not self.player.ready or self.stopping
                    or self.current is not None or self._announcement is not None):
                return None
            if epoch is not None and epoch.is_set():
                return None
            generation = self.player.generation
            if expected_generation is not None and generation != expected_generation:
                return None
            self._announcement = cancel = threading.Event()
            interval = [time.monotonic(), float("inf")]
            self.output.append(interval)
            words = _words(clean)
            self.echo = (_echo_token(words), float("inf"))
            self.spoken_words = words
        try:
            if (chime and callable(getattr(self.player, "play_pcm", None))
                    and self.store.get_output_settings()["notice_chime_enabled"]):
                rate = self.player.output_rate()
                if not self.player.play_pcm(notice_chime(rate), rate, cancel, generation=generation):
                    return None
                if (cancel.is_set() or (epoch is not None and epoch.is_set())
                        or generation != self.player.generation or not self._can_announce(ignore_quiet_hours)):
                    return None
            ok = self.speaker.speak_text(
                clean, cancel, generation=generation,
                can_play=lambda: (epoch is None or not epoch.is_set()) and (not missed or not self.suspended())
                and self._can_announce(ignore_quiet_hours),
            )
            if ok and not cancel.is_set() and (epoch is None or not epoch.is_set()):
                return key
            if missed and cancel.is_set() and self.player.ready:
                return False
            return None
        finally:
            with self.lock:
                interval[1] = time.monotonic() + 0.35
                self._announcement = None
                self.echo = (_echo_token(_words(clean)), time.monotonic() + 3.0)
                self.lock.notify_all()

    # ------------------------------------------------------------------
    # Utterance ingestion (ASR -> fast path or standard homeagent)
    # ------------------------------------------------------------------
    def _resolve_speaker(self, voice_slot: str | None) -> tuple[str, str, str]:
        if voice_slot:
            member = self.store.resolve_member(voice_slot)
            if member:
                return member["id"], member["name"], member["role"]
            return voice_slot, voice_slot, "adult"
        return "family", "家人", "adult"

    def _has_pending_relay(self) -> bool:
        try:
            relays = self.store.list_recent_relays(limit=5)
            return any(r["status"] == "pending" for r in relays)
        except Exception:
            return False

    def _dialogue_locked(self) -> _VoiceTurn | None:
        if self.current:
            return None if self.current.wake_ack else self.current
        if self._announcement is not None:
            # A timer or a proactive message is not part of the Q&A.
            return self._tail_turn if self._announcement is self._tail_cancel else None
        return self._followup if self._in_followup_locked() else None

    def _can_follow_locked(self, item: _VoiceTurn, candidate: _Candidate) -> bool:
        return (self.enabled and self.prepared and not self.stopping and self.player.ready
                and not item.epoch.is_set() and not candidate.invalidated.is_set()
                and not item.request.cancelled.is_set() and self.player.generation == item.generation
                and self._dialogue_locked() is item)

    def _timer_request(self, question: str, *, context: bool = False) -> TimerCommand | None:
        command = parse_timer_command(question, context=context)
        if command and not command.kind and command.label and not self.timers.has_label(command.label):
            # “会议还有多久” can refer to a calendar event. Only take over a
            # bare name when the room actually has a timer with that name.
            return None
        return command

    def _ring_control_locked(self, job, text: str, speaker: str | None) -> bool:
        """An unprefixed stop/snooze affects only the alarm the family is hearing."""
        timer = self._ringing
        if timer is None or timer.cancel.is_set():
            return False
        words = self.wake.without_wake_name(text)
        command = parse_timer_command(words, ringing=True)
        if not command or command.action not in ("stop", "snooze"):
            return False
        if command.action == "stop":
            self.cancel_turn("已停止响铃")
            return True
        try:
            self.timers.apply({"action": "snooze", "id": timer.id, "seconds": command.seconds})
            reply = f"好，{format_duration_zh(command.seconds)}后再提醒你。"
        except (ValueError, RuntimeError, sqlite3.Error, OSError):
            reply = "未能设置稍后提醒，请重新设置。"
        self.cancel_turn("已停止本轮响铃")
        self.last_final_reply = None
        self._enqueue_local(job, speaker, reply, question=words)
        return True

    def _schedule_followup_warmup_locked(self, item: _VoiceTurn | None = None) -> None:
        if self._preheater is None or time.monotonic() < self._warm_until:
            return
        # Keep at most one pending job. A full warmup also prepares the weights.
        if self._warming is not None:
            self._warming.cancel()
        startup = item is None
        stop = self.cancel_start
        cancelled = item.request.cancelled if item else stop
        epoch = item.epoch if item else stop

        def skip() -> bool:
            with self.lock:
                return (stop.is_set() or cancelled.is_set() or epoch.is_set()
                        or not self.names or self.suspended() or time.monotonic() < self._warm_until
                        or (self._checking is not None and not self._checking.done()))

        def run() -> None:
            phase = "weights" if startup else "models"
            start = time.monotonic()
            # A cold Metal runner can finish loading just as the socket times
            # out. Retry once in the background, keeping live deadlines intact.
            for attempt in (1, 2):
                try:
                    if skip():
                        return
                    if startup:
                        prepare_followup_weights()
                    elif warm_followup_models(skip):
                        with self.lock:
                            self._warm_until = time.monotonic() + FOLLOWUP_WARM_SECONDS
                    else:
                        return
                except TimeoutError:
                    if attempt == 1:
                        continue
                    log_turn_error("followup_warmup", "timeout")
                    return
                except Exception:
                    log_turn_error("followup_warmup", "unavailable")
                    return
                elapsed = round((time.monotonic() - start) * 1000)
                print(f"[wake] stage=followup_warmup phase={phase} result=ready "
                      f"attempt={attempt} ms={elapsed}", flush=True)
                return

        self._warming = self._preheater.submit(run)

    def _check_followup(self, item: _VoiceTurn, answer: str, candidate: _Candidate) -> None:
        # Never block the ASR worker or hold the playback lock during inference.
        with self.lock:
            if not self._can_follow_locked(item, candidate):
                return
        try:
            decision = self.judge(item.request.question, answer, candidate.text)
        except Exception:
            log_turn_error("followup", "unavailable")
            return
        if decision not in ("correct", "follow"):
            return
        with self.lock:
            if not self._can_follow_locked(item, candidate) or time.monotonic() - candidate.speech_end_at > 8:
                return
            if decision == "follow" and (self.current or self._announcement):
                item.deferred = candidate
                return
            self._cancel_locked("已收到更正")
            self._submit_question_locked(
                candidate, candidate.text, candidate.speaker, allow_local_transition=False
            )

    def consume(self, job, text: str, speaker: str | None, revision=None, *, continuation=None, match=None):
        """Return True if handled by the voice assistant, False if ambient speech."""
        ambient_payload: dict | None = None
        handled = True
        with self.lock:
            if job.cancelled() or not self.enabled or self.stopping:
                return True
            now = time.monotonic()
            normalized = _words(text)
            if not normalized:
                return True

            prefix = self.wake.starts_with_wake(text)
            start = job.speech_start_at if job.speech_start_at is not None else now - job.duration_s
            end = job.speech_end_at if job.speech_end_at is not None else now
            overlap = any(start <= finish and end >= begin for begin, finish in self.output)
            waiting = self.wake.waiting(speech_start_at=job.speech_start_at)

            # Short acknowledgements fall below the fuzzy echo threshold. ASR may
            # finish after the last-output token expires or another clip plays.
            if waiting and overlap and normalized == _words(WAKE_ACKNOWLEDGEMENT):
                return True
            if self.echo and now < self.echo[1]:
                if _echo_token(normalized) == self.echo[0]:
                    return True
                # A spoken wake name can wake us again after a single ASR
                # substitution. Require overlap and a match to the entire
                # most recent output, never just a similar phrase in history.
                if (prefix and overlap and len(normalized) >= 6
                        and not normalized.endswith(tuple(_STOP_WORDS | _CANCEL_RELAY_WORDS))):
                    last = self.spoken_words[-len(normalized):]
                    if (len(last) == len(normalized) and _echo_token(last) == self.echo[0]
                            and sum(a != b for a, b in zip(last, normalized)) == 1):
                        return True
            if (overlap and not prefix and normalized not in _STOP_WORDS
                    and normalized not in _CANCEL_RELAY_WORDS
                    and len(normalized) >= 3
                    and (normalized in self.spoken_words or _is_fuzzy_echo(normalized, self.spoken_words))):
                return True

            if self.stats is not None:
                self.stats.record_utterance(job, match=match, identified=bool(speaker))

            if (prefix or waiting or self._ringing) and now - end > 8.0:
                self._record("语音已过期")
                return True

            if self._ringing and self._ring_control_locked(job, text, speaker):
                return True

            # 1. Immediate interrupt / stop at any time during playback or active dialogue
            if normalized in _STOP_WORDS and (waiting or self.current or self._announcement
                                              or self._in_followup_locked() or self._tail_turn):
                self.cancel_turn("已停止播报")
                return True

            # 2. Ultra-fast 5-second relay cancel (even without repeating wake word!)
            if normalized in _CANCEL_RELAY_WORDS and self._has_pending_relay():
                cancelled = self.store.cancel_relay()
                if cancelled and cancelled["status"] == "cancelled":
                    self.cancel_turn("已取消待发传话")
                    self._enqueue_local(
                        job, speaker,
                        f"好，已取消发给{cancelled['recipient_name']}的微信。",
                        question=text.strip(),
                    )
                    return True

            # 3. Only related speech can take over an ongoing conversation.
            item = self._dialogue_locked()
            if item is not None and not prefix:
                fillers = _NOISE_FILLERS if expects_reply(item.answer) else _FILLER_WORDS
                if (normalized in fillers or now - end > 8
                        or (item.speech_end is not None and end < item.speech_end)):
                    return True
                candidate = _Candidate(text.strip(), speaker, job.invalidated or item.epoch, end)
                # At most one running check and the latest pending snippet.
                if self._checking is not None:
                    self._checking.cancel()
                control = playback_command(candidate.text, volume_context=bool(item.control and item.control.action != "repeat"))
                if control:
                    if (item.control and item.control.alarm and control.action == "step"
                            and "音量" not in candidate.text and "声音" not in candidate.text):
                        control = replace(control, alarm=True)
                    # Let an in-progress answer finish before repeating it. A volume
                    # request can interrupt loud speech without waiting on a model.
                    if control.action == "repeat" and (self.current or self._announcement):
                        item.deferred = candidate
                    else:
                        self._cancel_locked("收到播放指令")
                        self._submit_question_locked(candidate, candidate.text, speaker, control=control)
                    return True
                if item.timer_command:
                    command = self._timer_request(candidate.text, context=True)
                    if command:
                        self._cancel_locked("收到计时指令")
                        self._submit_question_locked(candidate, candidate.text, speaker, timer_command=command)
                        return True
                self._checking = self.checks.submit(self._check_followup, item, item.answer[-500:], candidate)
                return True

            # 4. Standard wake-word handling (supports both "麦克，xxx" and "麦克" + next sentence)
            if prefix:
                self._cancel_locked("重新唤醒，已中断")
            elif waiting and normalized in _FILLER_WORDS:
                return True

            # Use a single uniform speaker key inside WakeTurn so unrecognized speakers
            # or multi-person handoffs never fail WakeTurn's strict speaker equality check.
            request = self.wake.hear(text, "family", allow_wake=prefix, speech_start_at=job.speech_start_at)
            if not request and not prefix:
                handled = overlap
                if not handled and self.on_ambient is not None:
                    sid, sname, srole = self._resolve_speaker(speaker)
                    ambient_payload = {
                        "text": text.strip(),
                        "speaker_id": sid,
                        "speaker_name": sname,
                        "speaker_role": srole,
                        "voice_matched": bool(speaker),
                        "observed_at": job.observed_at,
                    }
            else:
                if self.current and self.current.wake_ack:
                    # The user started asking before the acknowledgement finished.
                    self._cancel_locked("已收到问题")
                question = request.question.strip() if request else ""
                if _words(question) in _STOP_WORDS:
                    self.wake.cancel()
                    return True
                if _words(question) in _CANCEL_RELAY_WORDS and self._has_pending_relay():
                    cancelled = self.store.cancel_relay()
                    self.wake.cancel()
                    if cancelled and cancelled["status"] == "cancelled":
                        self._enqueue_local(
                            job, speaker,
                            f"好，已取消发给{cancelled['recipient_name']}的微信。",
                            question=question,
                        )
                        return True

                if not self.player.ready or not self.prepared:
                    self.wake.cancel()
                    self._record("设备未就绪")
                    return True

                if request is None:
                    # The next question can repeat the previous answer verbatim.
                    self.spoken_words = ""
                    self._enqueue_local(job, None, WAKE_ACKNOWLEDGEMENT, wake_ack=True)
                else:
                    self._submit_question_locked(job, question, speaker, request=request)
                return True

        if ambient_payload is not None and self.on_ambient is not None:
            try:
                self.on_ambient(**ambient_payload)
            except Exception:
                pass
        return handled

    def _enqueue_local(self, job, speaker: str | None, reply_text: str, *, question: str = "",
                       wake_ack: bool = False) -> None:
        sid, sname, srole = self._resolve_speaker(speaker)
        req = WakeRequest(question=question, speaker=sid, cancelled=threading.Event())
        if not wake_ack and self.stats is not None:
            self.stats.record_wake()
        self.queued = self.current = _VoiceTurn(
            request=req,
            epoch=job.invalidated or threading.Event(),
            generation=self.player.generation,
            speech_end=job.speech_end_at,
            speaker_id=sid,
            speaker_name=sname,
            speaker_role=srole,
            local_reply=reply_text,
            wake_ack=wake_ack,
        )
        self.lock.notify_all()

    def _submit_question_locked(
        self,
        job,
        question: str,
        speaker: str | None,
        *,
        request: WakeRequest | None = None,
        allow_local_transition: bool = True,
        control: PlaybackCommand | None = None,
        timer_command: TimerCommand | None = None,
    ) -> None:
        sid, sname, srole = self._resolve_speaker(speaker)
        req = request or WakeRequest(question=question, speaker=sid, cancelled=threading.Event())
        if request is not None:
            req = WakeRequest(question=question, speaker=sid, cancelled=request.cancelled)

        # Check fast local paths before sending to standard homeagent
        local_reply: str | None = None
        health_check = False
        control = control or playback_command(question, volume_context=request is not None)
        if control is None:
            self.last_final_reply = None
            if clock_question(question):
                local_reply = spoken_time(dt.datetime.now().astimezone())
            elif _words(question) in {"你现在正常吗", "你正常吗", "现在正常吗", "设备正常吗", "你在线吗",
                                      "检查一下设备", "设备自检", "做个自检", "自检一下", "检查一下你的状态"}:
                health_check = True
            else:
                timer_command = timer_command or self._timer_request(question)

        if self.stats is not None:
            self.stats.record_wake()
        self.queued = self.current = _VoiceTurn(
            request=req,
            epoch=job.invalidated or threading.Event(),
            generation=self.player.generation,
            speech_end=job.speech_end_at,
            speaker_id=sid,
            speaker_name=sname,
            speaker_role=srole,
            local_reply=local_reply,
            control=control,
            timer_command=timer_command,
            health_check=health_check,
            allow_local_transition=allow_local_transition,
        )
        self.lock.notify_all()

    # ------------------------------------------------------------------
    # Playback & SuperAgent turn execution
    # ------------------------------------------------------------------
    def _valid(self, item: _VoiceTurn) -> bool:
        return (
            self.current is item
            and not item.epoch.is_set()
            and not item.request.cancelled.is_set()
            and self.enabled
            and self.player.ready
            and self.player.generation == item.generation
        )

    def _speak_segment(self, item: _VoiceTurn, text: str, *, interim: bool = False,
                       tail: threading.Event | None = None) -> bool:
        clean = clean_for_speech(text)
        if not clean:
            return False
        with self.lock:
            if tail is None and not self._valid(item):
                return False
            if tail is not None and (tail.is_set() or self._tail_turn is not item
                                     or item.epoch.is_set() or self.player.generation != item.generation):
                return False
            interval = [time.monotonic(), float("inf")]
            self.output.append(interval)
            if tail is None:
                self.speaking = True
            if not interim:
                if item.answer_start is None:
                    item.answer_start = interval[0]
                elif not item.control:
                    # A new segment makes the earlier reply incomplete until
                    # this one finishes too, including late stream segments.
                    self.last_final_reply = None
                item.answer += clean
                if len(item.answer) > 4096:
                    # Never repeat a truncated tail or retain unbounded stream text.
                    item.replay_scope = None
                    item.answer = item.answer[-500:]
            words = _words(clean)
            self.echo = (_echo_token(words), float("inf"))
            self.spoken_words = (self.spoken_words + words)[-400:]
        try:
            can_play = None
            if item.control and item.control.action == "repeat" and item.replay_scope is not None:
                can_play = lambda: self._current_replay(item) is not None
            elif item.timer_command:
                can_play = lambda: self._can_announce(ignore_quiet_hours=True)
            return self.speaker.speak_text(clean, tail or item.request.cancelled,
                                           generation=item.generation, can_play=can_play)
        finally:
            with self.lock:
                interval[1] = time.monotonic() + 0.5
                if self.current is item:
                    self.speaking = False
                if self.enabled:
                    self.echo = (_echo_token(_words(clean)), time.monotonic() + 3.0)

    def _speak_replies(self, item: _VoiceTurn, reply: VoiceReply, tail: threading.Event | None = None) -> bool:
        """Finish all ready answer segments before accepting a deferred question."""
        assert item.stream is not None
        cancel = tail or item.request.cancelled
        while True:
            if not self._speak_segment(item, reply.text, tail=tail):
                return False
            ready = item.stream.next_chunk(0, cancel, skip_interim=True)
            if ready is None:
                return not cancel.is_set()
            reply = ready

    def _play_cue(self, item: _VoiceTurn) -> bool:
        with self.lock:
            if not self._valid(item):
                return False
            interval = [time.monotonic(), float("inf")]
            self.output.append(interval)
        try:
            proceed, item.cue_warning = play_cue(
                self.player.acknowledge, item.request.cancelled, generation=item.generation
            )
            return proceed
        finally:
            with self.lock:
                interval[1] = time.monotonic() + 0.2

    def _after_playback_locked(self, item: _VoiceTurn) -> None:
        if (not self.enabled or self.stopping or item.epoch.is_set() or item.request.cancelled.is_set()
                or self.player.generation != item.generation):
            return
        if not item.control and item.replay_scope is not None and item.answer:
            self.last_final_reply = _LastReply(
                item.answer, time.monotonic() + REPLAY_SECONDS, item.generation, item.replay_scope
            )
        self._followup = item
        self._followup_until = time.monotonic() + FOLLOWUP_SECONDS
        item.epoch.followup_until = self._followup_until
        pending, item.deferred = item.deferred, None
        if pending and self._can_follow_locked(item, pending):
            self._close_followup_locked()
            self._cancel_tail_locked()
            self._submit_question_locked(
                pending, pending.text, pending.speaker, allow_local_transition=False
            )

    def _wait_for_answer(self, item: _VoiceTurn, stream: VoiceTurnStream, start: float) -> VoiceReply | None:
        """Serialize both sources on the playback worker. The socket keeps queuing replies."""
        cancel = item.request.cancelled
        deadline = start + self.engine.timeout_s
        if item.allow_local_transition:
            first_deadline = min(deadline, start + LOCAL_TRANSITION_DELAY)
            first = stream.next_chunk(first_deadline - time.monotonic(), cancel)
            if first is not None and not first.interim:
                return first
            if stream.closed.is_set() or not self._valid(item) or time.monotonic() >= deadline:
                return None
            transition = first.text if first is not None else random.choice(LOCAL_TRANSITIONS)
        else:
            # Follow-up turns never inject stock local filler; wait for the model's
            # own interim/final answer or a silent decision.
            first = stream.next_chunk(deadline - time.monotonic(), cancel)
            if first is not None and not first.interim:
                return first
            if first is None or stream.closed.is_set() or not self._valid(item) or time.monotonic() >= deadline:
                return None
            transition = first.text
        try:
            self._speak_segment(item, transition, interim=True)
        except Exception as exc:
            # An optional transition must never cost the family the answer.
            report_playback_error("interim", exc)
        if not self._valid(item):
            return None
        return stream.next_chunk(deadline - time.monotonic(), cancel, skip_interim=True)

    def _watch_tail_replies(self, item: _VoiceTurn, cancel: threading.Event) -> None:
        """Keep supporting multi-part answers and older unmarked reply streams."""
        stream, epoch, generation = item.stream, item.epoch, item.generation
        assert stream is not None
        try:
            while not cancel.is_set() and not self.stopping and not epoch.is_set():
                reply = stream.next_chunk(timeout=45.0, cancel=cancel, skip_interim=True)
                if reply is None:
                    break
                if cancel.is_set() or self.stopping or epoch.is_set():
                    break
                if not clean_for_speech(reply.text):
                    continue
                with self.lock:
                    # A late follow-up must not replace the active relay's stop token.
                    self.lock.wait_for(lambda: self._announcement is None or cancel.is_set() or self.stopping)
                    if cancel.is_set() or self.current is not None or self.player.generation != generation:
                        break
                    self._announcement = cancel
                ok = False
                try:
                    ok = self._speak_replies(item, reply, tail=cancel)
                finally:
                    with self.lock:
                        if self._announcement is cancel:
                            self._announcement = None
                            self.lock.notify_all()
                        if ok and not cancel.is_set() and self._tail_turn is item:
                            self._record("已播报最终回答")
                            self._after_playback_locked(item)
                        else:
                            item.deferred = None
        finally:
            stream.close()
            with self.lock:
                if self._tail_turn is item:
                    self._tail_turn = None
                    self._tail_cancel = None

    def _acknowledge_wake(self, item: _VoiceTurn) -> None:
        """Use the playback worker and echo filter without starting a Q&A turn."""
        played = False
        try:
            assert item.local_reply is not None
            played = self._speak_segment(item, item.local_reply, interim=True)
        except Exception as exc:
            report_playback_error("wake", exc)
        finally:
            with self.lock:
                if self.current is item:
                    if not self._valid(item):
                        self.wake.cancel()
                    elif played:
                        self.wake.acknowledged()
                    self.current = None
                    self.lock.notify_all()

    def _replay_scope(self) -> tuple | None:
        """A replay is a playback control, never a fallback for a new question."""
        try:
            room = self.store.replay_scope()
            if room is None:
                return None
            return room, self.family_notes.mutation_stamp(), self.bridge.playback_session()
        except (OSError, sqlite3.Error, RuntimeError):
            return None

    def _current_replay(self, item: _VoiceTurn) -> _LastReply | None:
        scope = self._replay_scope()
        with self.lock:
            last = self.last_final_reply
            if (last and last.scope == scope and last.generation == item.generation
                    and time.monotonic() < last.expires):
                return last
            self.last_final_reply = None
        return None

    def _answer(self, item: _VoiceTurn) -> None:
        status: str | None = None
        answered = False
        try:
            if item.health_check:
                if not self._valid(item):
                    return
                item.local_reply = "自检暂时不可用，请稍后再试。"
                if self.health_check:
                    try:
                        item.local_reply = self.health_check()
                    except (RuntimeError, OSError, sqlite3.Error):
                        pass
            if item.timer_command:
                if not self._valid(item):
                    return
                try:
                    if self.store.get_state()["guest_mode"]:
                        item.local_reply = "访客模式下已暂停计时器和闹钟。"
                        item.timer_command = None
                    else:
                        item.local_reply = self.timers.handle_command(item.timer_command)
                except (sqlite3.Error, OSError, RuntimeError):
                    item.local_reply = "计时服务暂时不可用，请稍后核对。"
                    item.timer_command = None
            if item.control and item.control.action != "repeat":
                if not self._valid(item):
                    return
                try:
                    item.local_reply = adjust_volume(self.store, item.control)
                except (sqlite3.Error, OSError, ValueError):
                    item.local_reply = "音量设置暂时不可用，请稍后再试。"
            if not self._play_cue(item):
                return
            if not item.control:
                item.replay_scope = self._replay_scope()
            elif item.control.action == "repeat":
                last = self._current_replay(item)
                item.replay_scope = last.scope if last else None
                item.local_reply = last.text if last else "暂时没有可以复述的回答。"
            if item.local_reply is not None:
                if self._speak_segment(item, item.local_reply):
                    status = "本地快指令已回答"
                    answered = True
                return

            guest_mode = bool(self.store.get_state().get("guest_mode", False))
            start = time.monotonic()
            stream = self.bridge.ask(
                item.request.question,
                conversation_id="room",
                speaker_id=item.speaker_id,
                speaker_name=item.speaker_name,
                speaker_role=item.speaker_role,
                guest_mode=guest_mode,
            )
            if stream is None:
                self._speak_segment(item, "麦克还没连上后台，请稍等几秒再试。")
                status = "未连接标准实例 homeagent"
                return

            with self.lock:
                if not self._valid(item):
                    self.bridge.cancel(stream.turn_id)
                    stream.close()
                    return
                item.stream = stream
                self._schedule_followup_warmup_locked(item)
            answer = self._wait_for_answer(item, stream, start)
            item.qa_ms = round(((answer.received_at if answer else time.monotonic()) - start) * 1000)

            if answer is None:
                if item.request.cancelled.is_set():
                    status = "本轮已中断"
                elif stream.silent.is_set():
                    status = "无关话语，已静默"
                else:
                    self._speak_segment(item, "这次思考超时了，请再问一次吧。")
                    status = "问答超时"
                return

            if self._speak_replies(item, answer):
                status = f"已回答（{item.speaker_name}）"
                answered = True
        except Exception as exc:
            status = report_playback_error("answer", exc)
        finally:
            tail_cancel = None
            with self.lock:
                if self.current is item:
                    if status is None:
                        status = "本轮已中断"
                        log_turn_error("answer", "cancelled")
                    self._record_turn(item, status)
                    if answered and item.stream is not None and self._valid(item):
                        tail_cancel = threading.Event()
                        self._tail_turn = item
                        self._tail_cancel = tail_cancel
                    elif item.stream is not None:
                        self.bridge.cancel(item.stream.turn_id)
                        item.stream.close()
                    self.current = None
                    self.speaking = False
                    if answered:
                        self._after_playback_locked(item)
                self.wake.finish(item.request)
            if tail_cancel is not None and not tail_cancel.is_set():
                threading.Thread(
                    target=self._watch_tail_replies,
                    args=(item, tail_cancel),
                    name="wake-tail-reply",
                    daemon=True,
                ).start()

    def _serve(self) -> None:
        while True:
            with self.lock:
                self.lock.wait_for(lambda: self.enabled or self.stopping)
                if self.stopping:
                    return
                token = self.cancel_start
            try:
                self.warmup()
                with self.lock:
                    if token.is_set():
                        continue
                    self.prepared = True
                    self.failed = False
                    self._schedule_followup_warmup_locked()
                while not token.is_set():
                    item = None
                    announcement = None
                    alarm = None
                    with self.lock:
                        self.lock.wait_for(
                            lambda: bool(self.queued or token.is_set() or
                                         ((self._ring_queue or self._announce_queue)
                                          and self.current is None and self._announcement is None)),
                            timeout=0.5,
                        )
                        self._in_followup_locked()
                        if self.last_final_reply and time.monotonic() >= self.last_final_reply.expires:
                            self.last_final_reply = None
                        if self.echo and time.monotonic() >= self.echo[1]:
                            self.echo = None
                        if self.queued is not None:
                            item, self.queued = self.queued, None
                        elif self._ring_queue and self.current is None and self._announcement is None:
                            alarm = min(self._ring_queue, key=lambda a: a.next_round)
                            self._ring_queue.remove(alarm)
                        elif self._announce_queue and self.current is None and self._announcement is None:
                            announcement = self._announce_queue.popleft()
                    if item is not None and item.wake_ack:
                        self._acknowledge_wake(item)
                    elif item is not None:
                        self._answer(item)
                    elif alarm is not None:
                        self._play_alarm(alarm)
                    elif announcement is not None:
                        # A dropped announcement is not a failed TTS warmup.
                        # Keep listening and never retry audio after a disconnect.
                        try:
                            text, ignore_quiet_hours, chime = announcement
                            if self.announce("queued", text, ignore_quiet_hours=ignore_quiet_hours, chime=chime):
                                print(f"[wake] stage=announcement result=played at={time.strftime('%H:%M:%S')}",
                                      flush=True)
                        except (RuntimeError, OSError, sqlite3.Error) as exc:
                            report_playback_error("announcement", exc)
                    elif not token.is_set() and self.current is None and self._announcement is None:
                        try:
                            play_next_room_relay(self.store, self._play_relay)
                        except sqlite3.Error as exc:
                            # Store contention must not reset warmup or disable voice Q&A.
                            print(f"[wake] room relay unavailable ({type(exc).__name__})", flush=True)
            except Exception as exc:
                with self.lock:
                    if not token.is_set():
                        self.failed = True
                        print(f"[wake] Standard voice warmup failed ({type(exc).__name__})", flush=True)
                token.wait(10.0)
            finally:
                with self.lock:
                    self.prepared = False
