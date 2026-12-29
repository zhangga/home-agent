"""One microphone, one inference worker and one exclusive interactive session."""

from __future__ import annotations

import logging
import math
import threading
import time
from collections import deque
from pathlib import Path

import numpy as np

from . import qa_settings, speaker_models
from .capture_stats import CaptureStats
from .health_watch import HealthWatch
from .local_audio import AudioRouter
from .model_manager import ModelManager
from .ovsa_status import DEFAULT_OVSA_DIR, admin_agents, connector_ready
from .room_speech import RoomSpeech
from .speakers import SpeakerGate
from .speech_stream import UtteranceJob
from .voice_session import VoiceSession
from .wake_turn import WakeTurn


class Epoch(threading.Event):
    """A mode change invalidates in-progress audio, queued jobs and late results."""

    def __init__(self, wait_for_silence=False):
        super().__init__()
        self.wait_for_silence = wait_for_silence
        self.wake_enabled = False
        self.followup_until = 0.0


class AdminRuntime:
    def __init__(self, manager: ModelManager, channel=0, *, paused_path=Path(".local/recording-paused"),
                 voice_factory=VoiceSession, ov_connected=None, gate: SpeakerGate | None = None,
                 memory=None, auto_capture: bool | None = None,
                 hotwords_path: Path | None = None, hotwords_store=None):
        self.manager = manager
        self.channel = channel
        self.voice_factory = voice_factory
        self.gate = gate or SpeakerGate(channel, voice_factory(channel).path)
        self.speaker_switching = None
        self.speaker_error = None
        self.voice = self._new_voice()
        self._refresh_speakers()
        self.models = manager.catalog()
        self.current = manager.engine.model_name
        self.paused_path = paused_path
        self.hotwords_path = Path(hotwords_path) if hotwords_path is not None else paused_path.with_name("hotwords.txt")
        self.hotwords_store = hotwords_store
        self.tts = RoomSpeech(paused_path.with_name("tts.json"))
        self.audio = AudioRouter(on_change=self.on_audio_change)
        self.paused = paused_path.exists()
        self.epoch = Epoch()
        self.resident = None
        self.health: HealthWatch | None = None
        self.asr_heartbeat = time.monotonic()
        self.lock = threading.RLock()
        self.started = time.monotonic()
        self.ov_connected = ov_connected
        self.memory = memory
        self.auto_capture = bool(memory is not None) if auto_capture is None else bool(auto_capture)
        self.auto_capture_worker = None
        self.unconfirmed_writes = 0
        self.cleanup_failed = False
        self.last_asr_ms = None
        self.capture = CaptureStats()
        self.mode = "normal"
        self.owner = None
        self.deadline = 0
        self.processing = False
        self.notices = {}
        self.voice_state = None
        self.entries = deque(maxlen=12)
        self.switching = None
        self.switch_error = None
        self.last_packet = 0
        self.last_meter = 0
        self.levels = deque(maxlen=120)
        self.rate = self.channels = self.packets = self.lost = 0

    def _new_voice(self):
        session = self.voice_factory(self.channel)
        session.path = self.gate.path
        if self.gate.engine is not None:
            session.engine = self.gate.engine
        return session

    def _refresh_speakers(self):
        # Only public registration metadata crosses the admin transport.
        self.last_speaker_check = time.monotonic()
        self.roster = self.voice.roster()
        self.roster["required"] |= self.gate.required
        if self.gate.needs_retry:
            self.roster.update(calibrated=False, error="声纹模型自检失败，请检查权重后重新加载。")
        elif self.voice.engine is None and not speaker_models.available():
            self.roster.update(calibrated=False, error="缺少 ERes2NetV2 加强版权重，请在 Mac 上运行 ./scripts/speakers.sh prepare。")
        self.individual_members = [
            {**member, "ready": member["id"] in self.roster["ready"]} for member in self.roster["members"]
        ]
        self.test_ready = bool(self.roster["testMembers"]) and not self.roster["error"]

    def _wake_suspended(self):
        return bool(self.paused or self.mode != "normal" or self.switching or self.speaker_switching
                    or (self.resident and not self.resident.names))

    def attach_wake(self, resident):
        with self.lock:
            self.resident = resident
            self._reset()

    def attach_audio(self, audio: AudioRouter):
        with self.lock:
            self.audio = audio

    def start_health(self, worker_alive, restart_worker, *, ovsa_dir=DEFAULT_OVSA_DIR):
        resident = self.resident

        def enabled():
            return resident.enabled and not resident.stopping and not self._wake_suspended()

        def probe():
            # Don't hold the runtime lock during I/O. The audio callback needs
            # it every frame. Only check the active input and output.
            return {
                "microphone": self._connected(),
                "speaker": bool(resident.player.ready),
                "asr": worker_alive() and time.monotonic() - self.asr_heartbeat < 120,
                "wake": resident.worker.is_alive() and resident.prepared and not resident.failed,
                "bridge": resident.bridge.probe(),
                "mike": connector_ready(admin_agents(ovsa_dir).get("homeagent", {}), "home-voice"),
            }

        def repair(faults):
            if not enabled():
                return False
            repaired = False
            if "asr" in faults and not worker_alive():
                repaired |= restart_worker()
            if "wake" in faults:
                repaired |= resident.recover_worker()
            if "bridge" in faults:
                repaired |= resident.bridge.recover()
            if "microphone" in faults and not self._connected() and self.audio.input_mux:
                repaired |= self.audio.input_mux.recover()
            # The array accepts fresh UDP heartbeats without changing devices.
            # SuperAgent's PM2 supervisor owns daemon restarts, including backoff.
            return repaired

        self.health = HealthWatch(resident.store, probe, repair=repair, enabled=enabled,
                                  room=resident.announce_missed, ovsa_dir=ovsa_dir)
        resident.health_check = self.health.spoken
        self.health.start()
        return self.health

    def attach_auto_capture(self, worker):
        with self.lock:
            self.auto_capture_worker = worker
            if worker is not None:
                self.auto_capture = bool(worker.enabled)

    def _need_auto_capture(self):
        with self.lock:
            worker = self.auto_capture_worker
        if worker is None:
            raise RuntimeError("免唤醒自动收录尚未启动")
        return worker

    def auto_capture_status(self, enabled: bool | None = None):
        worker = self._need_auto_capture()
        if enabled is not None:
            snap = worker.set_enabled(bool(enabled))
            with self.lock:
                self.auto_capture = bool(worker.enabled)
            return snap
        return worker.snapshot()

    def flush_auto_capture(self):
        return self._need_auto_capture().flush_now(force=True)

    def approve_auto_capture(self, record_id: str):
        return self._need_auto_capture().approve_record(record_id)

    def dismiss_auto_capture(self, record_id: str):
        return self._need_auto_capture().dismiss_record(record_id)

    def revert_auto_capture(self, record_id: str):
        return self._need_auto_capture().revert_record(record_id)

    def clear_auto_capture(self, *, scope: str = "today", disable: bool = False):
        worker = self._need_auto_capture()
        res = worker.clear_records(scope=scope, disable=disable)
        with self.lock:
            self.auto_capture = bool(worker.enabled)
        return res

    def on_audio_change(self, reason: str = "音频通道已切换，已中断"):
        with self.lock:
            self._reset(quiet=True, reason=reason)
            self.last_packet = 0
            self.levels.clear()

    def audio_status(self, update=None):
        if update is not None:
            with self.lock:
                if self.switching or self.speaker_switching:
                    raise ValueError("正在加载模型，请稍候")
                if self.owner and isinstance(update, dict) and ("input" in update or "inputDevice" in update):
                    raise ValueError("请先结束当前测试或登记后再切换收音来源")
            return self.audio.update(update)
        status = self.audio.status()
        with self.lock:
            if self.audio.input_mux is None:
                status["arrayInputOnline"] = self._connected()
            if self.audio.output_router is None and self.resident is not None:
                status["arrayOutputReady"] = bool(self.resident.player.ready)
        return status

    def timer_manager(self):
        """Use the resident scheduler. A web request must never start a second one."""
        with self.lock:
            resident = self.resident
            if resident is None:
                raise RuntimeError("语音服务尚未就绪。")
            enabled = (resident.enabled and resident.prepared and resident.player.ready
                       and not self._wake_suspended() and not resident.stopping)
            return resident.timers, enabled

    def wake_status(self, enabled=None, *, names=None):
        with self.lock:
            resident = self.resident
            if resident is None:
                raise RuntimeError("常驻唤醒尚未启动")
            if names is not None and names != resident.names:
                candidate = WakeTurn(names, reply_s=resident.engine.timeout_s + 1)
                qa_settings.save_wake_names(resident.names_path, names)
                # Do not let queued audio cross the change or disrupt an unrelated enrollment.
                with resident.lock:
                    resident.names = names
                    if resident.enabled and not self._wake_suspended():
                        self._reset(quiet=True, reason="唤醒名字已更改，已中断")
                    resident.wake = candidate
            if enabled is not None and enabled != resident.enabled:
                resident.enable(enabled)
                self._reset(quiet=True)
            status = resident.snapshot(self._wake_suspended())
            status["input"] = self.audio.input_mode
            return status

    def reset_wake_session(self):
        with self.lock:
            resident = self.resident
            if resident is None:
                raise RuntimeError("常驻唤醒尚未启动")
        reset_fn = getattr(resident, "reset_agent_session", None)
        if reset_fn is None:
            raise RuntimeError("当前唤醒控制器不支持重置会话")
        return reset_fn("manual")

    def set_wake_auto_reset(self, enabled: bool):
        with self.lock:
            resident = self.resident
            if resident is None:
                raise RuntimeError("常驻唤醒尚未启动")
        set_fn = getattr(resident, "set_agent_auto_reset", None)
        if set_fn is None:
            raise RuntimeError("当前唤醒控制器不支持调整自动重置开关")
        return set_fn(bool(enabled))

    def reload_hotwords(self) -> list[str]:
        store = self.hotwords_store
        if store is None:
            return []
        try:
            return store.get_terms()
        except Exception:
            return []

    def speak_test_announcement(self, text: str) -> dict:
        clean = str(text or "").strip()
        if not clean:
            raise ValueError("播报内容不能为空")
        with self.lock:
            resident = self.resident
            if resident is None:
                raise RuntimeError("语音服务尚未就绪，请稍后再试。")
            if not resident.enabled:
                raise RuntimeError("常驻唤醒当前已关闭，请先开启后再测试音箱播报。")
            if not resident.player.ready:
                raise RuntimeError("当前播报音箱未就绪，请检查客厅音箱或切换为 Mac 测试音频通道。")
            output_mode = getattr(resident.player, "mode", "array")
        if not resident.enqueue_announcement(clean, ignore_quiet_hours=True):
            raise RuntimeError("未加入播报队列，请检查访客模式和家庭状态。")
        return {"ok": True, "output": output_mode, "text": clean}

    def _reset(self, *, quiet=False, reason="模式切换，已中断"):
        self.levels.clear()
        self.last_meter = 0
        self.epoch.set()
        self.epoch = Epoch(wait_for_silence=quiet)
        if self.resident is not None:
            self.resident.reset(reason)
            self.epoch.wake_enabled = self.resident.enabled and not self._wake_suspended()

    def _end(self):
        self.owner = None
        self.mode = "normal"
        self._reset(quiet=True)
        self.processing = False
        self.voice = self._new_voice()
        self.voice_state = None
        self.entries.clear()
        self.deadline = 0

    def _connected(self):
        return self.last_packet > 0 and time.monotonic() - self.last_packet < 1.5

    def observe(self, frame, stats):
        """Called before VAD. Never hold this lock for model inference."""
        now = time.monotonic()
        with self.lock:
            if self.resident is not None:
                reason = self.resident.observe(frame)
                if reason:
                    self._reset(quiet=True, reason=reason)
            if self.owner and now >= self.deadline:
                self.notices[self.owner] = "操作超时，已退出测试或登记。"
                self._end()
            if frame is None:
                if self.last_packet:
                    self._reset(quiet=True)
                self.last_packet = 0
                self.levels.clear()
                return None
            self.last_packet = now
            self.rate, self.channels = frame.sample_rate, frame.channels
            self.packets, self.lost = stats.packets_received, stats.packets_lost
            if self.switching or self.speaker_switching or (self.mode == "normal" and self.paused):
                return None
            if self.mode == "voice" and self.voice_state["phase"] not in ("recording", "calibrating", "testing"):
                return None
            if now - self.last_meter >= .039:
                ch = 0 if frame.channels == 1 else self.channel
                if frame.channels > ch:
                    rms = float(np.sqrt(np.mean(np.square(frame.samples[:, ch]))))
                    self.levels.append(max(-90, round(20 * math.log10(max(rms, 1e-9)), 1)))
                    self.last_meter = now
            return self.epoch

    def lost_stream(self):
        with self.lock:
            self._reset(quiet=True, reason="收音中断")
            self.last_packet = 0
            self.levels.clear()

    def memory_members(self):
        with self.lock:
            names = {member["id"]: member["name"] for member in self.individual_members}
            return [{"id": key, "name": names.get(key, key)} for key in (*"ABCD", "家人")]

    def snapshot(self, client_id):
        with self.lock:
            # Pick up newly prepared weights and CLI withdrawals between sessions.
            if not self.owner and not self.speaker_switching and time.monotonic() - self.last_speaker_check > 5:
                self._refresh_speakers()
            mine = client_id == self.owner
            connected = self._connected()
            warning = ""
            if self.unconfirmed_writes:
                warning = f"本次运行有 {self.unconfirmed_writes} 条发言未能确认保存，可能漏记。"
            if self.cleanup_failed:
                warning += "过期清理未完成，将自动重试。"
            recent_wakes_fn = getattr(self.resident, "recent_turns", None)
            raw_wakes = recent_wakes_fn() if callable(recent_wakes_fn) else []
            recent_wakes = raw_wakes if isinstance(raw_wakes, list) else []
            ac_worker = self.auto_capture_worker
            ac_enabled = bool(ac_worker.enabled) if ac_worker is not None else self.auto_capture
            ac_summary = (
                ac_worker.summary_indicator()
                if ac_worker is not None
                else {
                    "enabled": ac_enabled,
                    "buffered": 0,
                    "flushing": False,
                    "pendingCount": 0,
                    "todayAppliedCount": 0,
                    "activeAppliedCount": 0,
                    "lastError": "",
                }
            )
            return {
                "capture": self.capture.snapshot(),
                "autoCapture": ac_enabled,
                "autoCaptureSummary": ac_summary,
                "recentWakes": recent_wakes,
                "memoryWarning": warning,
                "memoryVersion": self.memory.change_token if self.memory else "",
                "uptime": int(time.monotonic() - self.started),
                "mode": self.mode, "mine": mine, "paused": self.paused,
                "ov": self.ov_connected, "latency": self.last_asr_ms,
                "mic": {"online": connected, "rate": self.rate, "channels": self.channels,
                        "loss": round(100 * self.lost / max(1, self.packets + self.lost), 2),
                        "source": self.audio.input_mode,
                        "device": self.audio.active_input_name,
                        "output": self.audio.output_mode,
                        "levels": list(self.levels) if connected and (mine or not self.owner) else []},
                "model": self.current, "models": self.models, "switching": self.switching,
                "modelError": self.switch_error, "roster": self.roster,
                "speakerModel": speaker_models.ERES,
                "speakerSwitching": self.speaker_switching, "speakerError": self.speaker_error,
                "speakerNeedsRetry": self.gate.needs_retry,
                "individualMembers": self.individual_members, "testReady": self.test_ready,
                "voice": self.voice_state if mine else None,
                "processing": self.processing and mine,
                "entries": list(self.entries) if mine else [],
                "remaining": max(0, math.ceil(self.deadline - time.monotonic())) if mine else 0,
                "notice": self.notices.get(client_id, ""),
            }

    def disconnect(self, client_id):
        with self.lock:
            self.notices.pop(client_id, None)
            if self.owner == client_id:
                self._end()

    def command(self, client_id, action, payload):
        with self.lock:
            if not isinstance(payload, dict):
                raise ValueError("请求格式不正确")
            self.notices.pop(client_id, None)
            if action in ("pause", "resume"):
                if action == "resume" and self.owner:
                    raise ValueError("请先结束当前测试或登记")
                pause = action == "pause"
                if pause:
                    self.paused_path.parent.mkdir(parents=True, exist_ok=True)
                    self.paused_path.touch(mode=0o600)
                else:
                    self.paused_path.unlink(missing_ok=True)
                self.paused = pause
                self.levels.clear()
                self._end()
                return
            if self.switching or self.speaker_switching:
                raise ValueError("正在加载模型，请稍候")
            if action.startswith("voice.") and self.gate.needs_retry and action != "voice.forget":
                raise ValueError("请先重新加载声纹模型")
            if action.startswith("voice.") and (payload.get("speakerModel", speaker_models.ERES) != speaker_models.ERES
                                                 or payload.get("dual", False) is not False):
                # A stale tab must not apply a multi-model operation to just one profile.
                raise ValueError("声纹功能已更新，请刷新页面后重试")
            if self.owner and self.owner != client_id:
                raise ValueError("另一个窗口正在使用麦克风")
            if action == "cancel":
                if self.owner:
                    self._end()
                return
            if self.processing:
                raise ValueError("正在识别，请稍候")
            if action in ("voice.advance", "voice.save"):
                if not self.owner or self.mode != "voice":
                    raise ValueError("登记会话已结束")
                if action == "voice.save":
                    try:
                        self.voice.save()
                    finally:
                        if self.voice.phase == "idle":
                            self._end()
                            self._refresh_speakers()
                else:
                    self.voice.advance(expected=payload.get("expected"))
                    self.voice_state = self.voice.snapshot()
                    self.deadline = time.monotonic() + 180
                    self._reset()
                return
            if self.owner:
                raise ValueError("请先结束当前测试或登记")
            if action in ("voice.rename", "voice.forget"):
                label = payload.get("id")
                if label not in ("A", "B", "C", "D"):
                    raise ValueError("成员代号无效")
                if action == "voice.rename":
                    self.voice.rename(label, payload.get("name"))
                else:
                    self.voice.forget(label)
                self._refresh_speakers()
                self._reset()
                return
            if action == "speaker.retry":
                if not self.gate.needs_retry:
                    return
                self.speaker_switching = speaker_models.ERES
                self.speaker_error = None
                self._reset()
                return
            if action == "model.switch":
                target = payload.get("id")
                if target == self.current:
                    return
                if not any(m["id"] == target and m["available"] for m in self.models):
                    raise ValueError("本机没有该模型的完整权重")
                self.switching = target
                self.switch_error = None
                self.levels.clear()
                self._reset()
                return
            if action not in ("transcribe.start", "voice.start", "voice.test"):
                raise ValueError("不支持的操作")
            if not self._connected():
                if self.audio.input_mode == "mac":
                    raise ValueError("Mac 麦克风未收到声音，请检查设备和系统麦克风权限")
                raise ValueError("客厅麦克风未连接，请检查供电和无线网络")
            if action == "voice.start":
                if type(payload.get("trial")) is not bool or not isinstance(payload.get("members"), dict):
                    raise ValueError("缺少登记方式或参与成员")
                self.voice.start(payload["members"], trial=payload["trial"], redo=payload.get("redo"),
                                 individual=payload.get("individual", False))
            elif action == "voice.test":
                self.voice.start_test(expected=payload.get("expected"), prepare=payload.get("prepare") is True)
            self.mode = "transcribe" if action == "transcribe.start" else "voice"
            self.voice_state = self.voice.snapshot() if self.mode == "voice" else None
            self.owner = client_id
            self.deadline = time.monotonic() + (60 if self.mode == "transcribe" else 180)
            self._reset()

    def apply_pending(self):
        """Run exclusively on the ASR worker, away from the web and UDP threads."""
        if self.speaker_switching:
            self._retry_speaker()
            return
        target = self.switching
        if not target:
            return
        level = logging.getLogger().level
        try:
            self.manager.switch(target)
        except Exception:
            error = "新模型加载失败，已保留原模型。请检查本地权重与可用内存。"
        else:
            error = None
        finally:
            # FunASR can raise global verbosity during initialization.
            logging.getLogger().setLevel(level)
        with self.lock:
            self.switch_error = error
            self.current = self.manager.engine.model_name
            if not error:
                self.last_asr_ms = None
            self.switching = None
            self._reset(quiet=True)

    def _retry_speaker(self):
        level = logging.getLogger().level
        try:
            candidate = speaker_models.load_engine()
        except Exception:
            candidate = None
        finally:
            logging.getLogger().setLevel(level)
        with self.lock:
            if candidate is None:
                self.speaker_error = "声纹模型自检失败，请检查本地权重。"
            else:
                self.gate.engine = candidate
                self.gate.load_error = False
                self.voice = self._new_voice()
            self.speaker_switching = None
            self._refresh_speakers()
            self._reset(quiet=True)

    def handle(self, job: UtteranceJob) -> bool:
        """Return True for non-production audio. No OV or hotwords on this path."""
        with self.lock:
            if job.invalidated is not self.epoch or job.cancelled() or self.switching or self.speaker_switching:
                return True
            if self.mode == "normal":
                return self.paused
            session, owner, mode = self.voice, self.owner, self.mode
            self.processing = True
        started = time.monotonic()
        try:
            if mode == "voice":
                session.feed(job)
                state = session.snapshot()
            else:
                text = self.manager.engine.transcribe(job.audio_16k)
                ms = round((time.monotonic() - started) * 1000)
        except Exception:
            with self.lock:
                if session is self.voice:
                    self.processing = False
                    self.notices[owner] = "识别失败，请检查模型或重新试说。"
                    if mode == "voice":
                        self._end()
            return True
        with self.lock:
            if session is self.voice:
                self.processing = False
            if job.cancelled() or session is not self.voice:
                return True
            if mode == "voice":
                if state["phase"] == "idle":
                    self.notices[owner] = state.get("notice") or "声纹会话已结束。"
                    self._end()
                    self._refresh_speakers()
                    return True
                if state["phase"] != self.voice_state["phase"]:
                    self._reset()
                self.voice_state = state
                self.deadline = time.monotonic() + 180
            elif text:
                self.entries.appendleft({"text": text, "latency": ms,
                                         "time": job.observed_at.strftime("%H:%M:%S")})
            else:
                self.notices[owner] = "没有识别出文字，请再试一次。"
        return True
