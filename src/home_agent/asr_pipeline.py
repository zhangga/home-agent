"""Mac audio pipeline: XVF3800 / Mac mic -> local ASR -> StandardVoiceWake -> ovsa homeagent."""

from __future__ import annotations

import argparse
import logging
import queue
import signal
import sys
import threading
import time
from contextlib import ExitStack
from pathlib import Path

import numpy as np

from .asr_engines import AsrEngine, DEFAULT_MLX_MODEL, create_asr_engine, resolve_backend
from .auto_capture import AutoCaptureWorker
from .home_delivery import HouseholdDispatcher
from .home_store import HouseholdStore
from .home_voice_bridge import HomeVoiceBridge
from .hotwords import HotwordStore, discover_seaco_seg_dict
from .local_audio import AudioInputMux, AudioRouter, MacPlayer, OutputRouter
from .speaker_match import Match
from .speaker_models import ERES
from .speakers import MEMBERS, SpeakerGate
from .speech_stream import UtteranceJob, utterances
from .standard_wake import StandardVoiceWake
from .udp_audio import UdpAudioReceiver
from .wifi_voice import ResidentPlayer


def _hotwords(path, backend):
    is_funasr = backend == "funasr"
    return HotwordStore(
        path,
        seg_dict_path=discover_seaco_seg_dict() if is_funasr else None,
        write_runtime_file=is_funasr,
    )


def _asr_and_sync_worker(
    job_queue: queue.Queue[UtteranceJob | None],
    asr: AsrEngine | None,
    ov,
    hotwords: HotwordStore | None,
    speaker: str,
    gate: SpeakerGate,
    runtime=None,
) -> None:
    if runtime is not None:
        asr = runtime.manager.engine
    assert asr is not None
    stats = runtime.capture if runtime is not None else None
    while True:
        if runtime is not None:
            runtime.asr_heartbeat = time.monotonic()
            runtime.apply_pending()
            if asr is not runtime.manager.engine:
                asr = runtime.manager.engine
                if hotwords is not None:
                    path = hotwords.path
                    hotwords.close()
                    hotwords = _hotwords(path, asr.backend_name)
        try:
            job = job_queue.get(timeout=0.25 if runtime is not None else 1.0)
        except queue.Empty:
            continue

        if job is None:
            if hotwords is not None:
                hotwords.close()
            return

        detector = runtime.resident if runtime is not None else None
        resident = detector if getattr(job.invalidated, "wake_enabled", False) else None
        match = Match(None, -1, 0, "inactive")
        try:
            if job.cancelled():
                continue
            if runtime is not None and runtime.handle(job):
                continue
            if resident and (job.dropped_packets or job.truncated):
                if stats:
                    stats.reject(job, "bad_audio")
                # A single unusable utterance isn't a request to stop. Actual
                # stream loss still invalidates the audio epoch in the receiver.
                continue

            revision = gate.revision()
            member = None
            text = None
            t0 = time.perf_counter()

            # Voiceprint runs in parallel with MLX ASR as a non-blocking personalization tag.
            if revision is not None:
                if (resident and asr.backend_name == "mlx"
                        and not getattr(asr, "_accepts_hotwords", True)):
                    future = resident.identity.submit(gate.match, job)
                    try:
                        text = asr.transcribe(job.audio_16k)
                    finally:
                        match = future.result()
                        del future
                else:
                    match = gate.match(job)
                if job.cancelled():
                    continue
                if match.speaker in MEMBERS and match.registration:
                    member = match.speaker

            if text is None:
                hw_terms = hw_arg = None
                if hotwords is not None:
                    if asr.backend_name == "funasr":
                        hw_arg = hotwords.get_funasr_arg()
                    else:
                        hw_terms = hotwords.get_terms() or None
                text = asr.transcribe(job.audio_16k, hotwords=hw_terms, hotword_arg=hw_arg)

            if job.cancelled():
                continue

            asr_ms = (time.perf_counter() - t0) * 1000.0
            if runtime is not None:
                runtime.last_asr_ms = round(asr_ms)

            if resident is not None:
                resident.consume(
                    job,
                    text,
                    member,
                    revision,
                    match=match if revision is not None else None,
                )
                job.audio_16k = np.empty(0, dtype=np.float32)
                continue

            # Headless / non-wake mode: feed ambient auto-capture if enabled.
            if stats is not None and len(text.strip()) >= 2:
                stats.record_utterance(
                    job,
                    match=match if revision is not None else None,
                    identified=member is not None,
                )
            job.audio_16k = np.empty(0, dtype=np.float32)
            if len(text) < 2:
                continue
            ac_worker = getattr(runtime, "auto_capture_worker", None) if runtime is not None else None
            if ac_worker is not None and not job.truncated and not job.dropped_packets:
                sid, sname, srole = "family", "家人", "adult"
                if member in MEMBERS:
                    resolved = ac_worker.store.resolve_member(member)
                    if resolved:
                        sid, sname, srole = resolved["id"], resolved["name"], resolved["role"]
                    else:
                        sid, sname = member, member
                ac_worker.observe_ambient(
                    text,
                    speaker_id=sid,
                    speaker_name=sname,
                    speaker_role=srole,
                    voice_matched=member in MEMBERS,
                    observed_at=job.observed_at,
                )
            if ov is not None and member in MEMBERS and not job.truncated and not job.dropped_packets:
                try:
                    ov.add_utterance(text, speaker=member, observed_at=job.observed_at)
                    if runtime is not None:
                        runtime.ov_connected = True
                except Exception as exc:
                    if runtime is not None:
                        runtime.ov_connected = False
                        runtime.unconfirmed_writes += 1
                    print(f"[OV] Write failed ({type(exc).__name__})", file=sys.stderr, flush=True)
            else:
                ts_str = job.observed_at.strftime("%H:%M:%S")
                print(f"[{ts_str}] ({job.duration_s:.1f}s, {asr_ms:.0f}ms) {member or speaker}", flush=True)
        except Exception as exc:
            if stats and not job.cancelled():
                stats.reject(job, "asr_error", match)
            print(f"[ASR] Skipped utterance ({type(exc).__name__}).", file=sys.stderr, flush=True)
        finally:
            job.audio_16k = np.empty(0, dtype=np.float32)
            if detector is not None:
                detector.checked(job)
            job_queue.task_done()


def main() -> None:
    parser = argparse.ArgumentParser(description="Home Agent Mac voice I/O service for standard ovsa homeagent.")
    parser.add_argument("--host", default="0.0.0.0", help="UDP bind host")
    parser.add_argument("--port", type=int, default=12345, help="UDP port (default: 12345)")
    parser.add_argument("--channel", type=int, default=0, choices=(0, 1), help="Audio channel index (0=Left, 1=Right)")
    parser.add_argument("--speaker", default="家人", help=argparse.SUPPRESS)
    parser.add_argument("--require-speakers", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--vad-threshold", type=float, default=0.5, help="Silero VAD speech threshold (default: 0.5)")
    parser.add_argument("--silence-sec", type=float, default=0.7, help="Silence duration to end utterance (default: 0.7s)")
    parser.add_argument("--min-speech-sec", type=float, default=0.35, help="Minimum speech duration to transcribe")
    parser.add_argument("--max-speech-sec", type=float, default=20.0, help="Force split utterance after N seconds")
    parser.add_argument("--commit-idle", type=float, help=argparse.SUPPRESS)
    parser.add_argument("--commit-each", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--no-ov", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--no-punc", action="store_true", help="Disable FunASR punctuation model (funasr backend only)")
    parser.add_argument(
        "--hotwords",
        default=".local/hotwords.txt",
        help="Path to local hotwords file (auto-reloads on edit; default: .local/hotwords.txt)",
    )
    parser.add_argument("--no-hotwords", action="store_true", help="Disable hotword biasing")
    parser.add_argument(
        "--backend",
        default="auto",
        choices=("auto", "mlx", "funasr"),
        help="Local ASR backend (default: auto; resolves MLX vs FunASR from --model)",
    )
    parser.add_argument(
        "--model",
        default=DEFAULT_MLX_MODEL,
        help=f"ASR model repo/name (default: {DEFAULT_MLX_MODEL}; fallback: paraformer-zh)",
    )
    parser.add_argument(
        "--language",
        default="zh",
        help="Language hint for MLX models, e.g. zh or auto (default: zh)",
    )
    parser.add_argument("--admin-port", type=int, default=0,
                        help="Enable local dashboard on 127.0.0.1:PORT (default: disabled)")
    parser.add_argument("--home-db", type=Path, default=None,
                        help="Path to deterministic household SQLite DB (default: ~/.home-agent/household.db)")
    parser.add_argument("--home-voice-socket", type=Path, default=None,
                        help="Path to home-voice external connector Unix socket (default: ~/.home-agent/home-voice.sock)")
    args = parser.parse_args()
    if not 0 <= args.admin_port <= 65535:
        parser.error("Invalid admin port")

    from silero_vad import load_silero_vad

    stop_event = threading.Event()

    def _handle_signal(signum: int, _frame: object) -> None:
        print(f"\n[STOP] Received signal {signum}, shutting down gracefully...", flush=True)
        stop_event.set()

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    print("[VAD] Loading Silero VAD (ONNX)...", flush=True)
    vad_model = load_silero_vad(onnx=True)
    asr = None
    if args.admin_port:
        from .admin_runtime import AdminRuntime
        from .admin_web import start_admin
        from .model_manager import ModelManager, load_local_model, preferred_model

        saved = preferred_model()
        if saved:
            try:
                asr = load_local_model(saved, language=args.language, use_punc=not args.no_punc)
            except RuntimeError:
                print("[ASR] Saved model unavailable, using startup configuration.", flush=True)
    if asr is None:
        asr = create_asr_engine(
            backend=resolve_backend(args.backend, args.model),
            model_name=args.model,
            use_punc=not args.no_punc,
            language=args.language,
            device="cpu",
        )

    gate = SpeakerGate(args.channel, required=args.require_speakers)
    if gate.required:
        try:
            gate.prepare()
        except Exception as exc:
            print(f"[speaker/{ERES}] Speaker initialization unavailable ({type(exc).__name__}).",
                  file=sys.stderr, flush=True)
    print(f"[speaker/{ERES}] {'personalization ready' if gate.required else 'not enrolled (non-blocking)'}", flush=True)

    logging.getLogger().setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)

    hotwords: HotwordStore | None = None
    if not args.no_hotwords and args.hotwords:
        hotwords = _hotwords(args.hotwords, asr.backend_name)

    runtime = admin = None
    if args.admin_port:
        manager = ModelManager(asr, language=args.language, use_punc=not args.no_punc)
        hw_path = Path(args.hotwords) if args.hotwords else None
        runtime = AdminRuntime(
            manager,
            args.channel,
            ov_connected=True,
            gate=gate,
            memory=None,
            hotwords_path=hw_path,
            hotwords_store=hotwords,
        )
        runtime.capture.set_separator("disabled")
    print("[separation] disabled", flush=True)

    job_queue: queue.Queue[UtteranceJob | None] = queue.Queue(maxsize=16)
    def start_worker(engine):
        thread = threading.Thread(
            target=_asr_and_sync_worker,
            args=(job_queue, engine, None, hotwords, args.speaker, gate, runtime),
            name="home-asr", daemon=True,
        )
        thread.start()
        return thread

    def restart_worker():
        nonlocal worker
        if stop_event.is_set() or worker.is_alive():
            return False
        worker = start_worker(None)
        return True

    worker = start_worker(None if runtime else asr)
    del asr

    disconnected = threading.Event()
    resident = None
    services = ExitStack()
    try:
        monitor = runtime.observe if runtime else None
        with UdpAudioReceiver(host=args.host, port=args.port, timeout_s=0.35 if runtime else 1.0) as rx:
            audio_source = rx
            if runtime is not None:
                home_store = HouseholdStore(args.home_db)
                array_player = ResidentPlayer(rx, synth=runtime.tts.synthesize, gain=home_store.output_gain)
                mac_player = MacPlayer(synth=runtime.tts.synthesize, gain=home_store.output_gain)
                player = OutputRouter(array_player, mac_player, array_observed_externally=True)
                input_mux = AudioInputMux(rx, on_array_frame=array_player.observe)
                services.callback(input_mux.close)
                audio_source = input_mux
                runtime.attach_audio(AudioRouter(input_mux, player, on_change=runtime.on_audio_change))

                path = runtime.paused_path.with_name("wake-enabled")
                auto_capture = AutoCaptureWorker(
                    home_store,
                    runtime.paused_path.with_name("auto-capture.json"),
                    is_paused=lambda: bool(
                        runtime.paused
                        or runtime.mode != "normal"
                        or runtime.switching
                        or runtime.speaker_switching
                    ),
                    on_change=lambda flag: setattr(runtime, "auto_capture", bool(flag)),
                )
                auto_capture.start()
                services.callback(auto_capture.close)
                runtime.attach_auto_capture(auto_capture)

                voice_bridge = HomeVoiceBridge(args.home_voice_socket)
                resident = StandardVoiceWake(
                    player,
                    gate,
                    home_store,
                    voice_bridge,
                    path,
                    synth=runtime.tts.synthesize,
                    warmup=runtime.tts.prepare,
                    prewarm_followups=True,
                    stats=runtime.capture,
                    on_ambient=auto_capture.observe_ambient,
                    suspended=runtime._wake_suspended,
                )
                voice_bridge.on_announce = resident.enqueue_announcement
                voice_bridge.start()
                services.callback(voice_bridge.close)

                dispatcher = HouseholdDispatcher(
                    home_store,
                    on_room_announce=resident.enqueue_announcement,
                )
                dispatcher.start(interval_s=0.5)
                services.callback(dispatcher.stop)
                runtime.attach_wake(resident)
                health = runtime.start_health(lambda: worker.is_alive(), restart_worker)
                services.callback(health.close)
                admin = start_admin(runtime, args.admin_port, store=home_store)
                print(f"[HOMEAGENT] Standard voice bridge -> {voice_bridge.socket_path}", flush=True)
                print(f"[ADMIN] http://127.0.0.1:{admin.port}/", flush=True)

            print(f"[READY] Listening on udp://{args.host}:{args.port} (ch={args.channel}, VAD={args.vad_threshold})",
                  flush=True)
            for job in utterances(
                audio_source,
                vad_model,
                channel=args.channel,
                vad_threshold=args.vad_threshold,
                silence_sec=args.silence_sec,
                min_speech_sec=args.min_speech_sec,
                max_speech_sec=args.max_speech_sec,
                stop=stop_event,
                announce=True,
                observe=monitor,
            ):
                if job is None:
                    if runtime is not None:
                        runtime.lost_stream()
                    disconnected.set()
                    disconnected = threading.Event()
                    continue
                if runtime is None:
                    job.invalidated = disconnected
                if resident and getattr(job.invalidated, "wake_enabled", False):
                    resident.track(job)
                try:
                    job_queue.put_nowait(job)
                except queue.Full:
                    if runtime and runtime.mode == "normal" and not job.cancelled():
                        runtime.capture.reject(job, "queue_full")
                    job.audio_16k = np.empty(0, dtype=np.float32)
                    if resident and resident.enabled:
                        runtime.lost_stream()
                    print("[WARN] ASR queue full; dropping utterance.", file=sys.stderr, flush=True)
    except KeyboardInterrupt:
        print("\n[STOP] Shutting down...", flush=True)
    finally:
        stop_event.set()
        disconnected.set()
        if runtime is not None:
            runtime.lost_stream()
        services.close()
        if admin is not None:
            admin.stop()
        job_queue.put(None)
        worker.join(timeout=15.0)
        if resident:
            resident.close()
        if runtime:
            runtime.tts.close()


if __name__ == "__main__":
    main()
