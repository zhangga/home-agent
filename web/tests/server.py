"""Local UI tests with a temporary roster, synthetic meter and fake inference only."""
import datetime as dt
import json
import math
import os
import tempfile
import threading
import time
from contextlib import ExitStack
from ipaddress import IPv4Network
from itertools import cycle
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np

from home_agent.admin_runtime import AdminRuntime
from home_agent.admin_web import create_app, phone_app, start_admin
from home_agent.auto_capture import AutoCaptureWorker, empty_extraction
from home_agent.health_watch import CHECKS, HealthWatch
from home_agent.home_store import HouseholdStore
from home_agent.local_audio import AudioRouter
from home_agent.local_timer import LocalTimerManager
from home_agent.wifi_tls import WifiNetwork
from home_agent.speech_stream import UtteranceJob
from home_agent.voice_session import VoiceSession


FAKE_SYS_VOICES = (
    dict(id="com.apple.voice.compact.zh-CN.Tingting", label="普通话", name="Tingting", language="zh-CN", speed=1.0),
    dict(id="com.apple.ttsbundle.siri_Yu-Shu_zh-CN_compact", label="普通话", name="Yu-shu", language="zh-CN", speed=1.0),
    dict(id="com.apple.ttsbundle.siri_Li-Mu_zh-CN_compact", label="普通话", name="Li-Mu", language="zh-CN", speed=1.0),
    dict(id="com.apple.voice.compact.zh-TW.Meijia", label="台湾普通话", name="Meijia", language="zh-TW", speed=1.0),
    dict(id="com.apple.voice.compact.zh-HK.Sinji", label="粤语", name="Sinji", language="zh-HK", speed=1.0),
)


class FakeSoundDevice:
    def __init__(self):
        self.default = SimpleNamespace(device=(1, 2))
        self._devices = [
            dict(name="MacBook Pro麦克风", max_input_channels=1, max_output_channels=0, default_samplerate=48000.0),
            dict(name="HUAWEI FreeClip 2", max_input_channels=1, max_output_channels=0, default_samplerate=16000.0),
            dict(name="HUAWEI FreeClip 2", max_input_channels=0, max_output_channels=2, default_samplerate=44100.0),
            dict(name="MacBook Pro扬声器", max_input_channels=0, max_output_channels=2, default_samplerate=48000.0),
        ]

    def query_devices(self):
        return list(self._devices)


class FakeInputMux:
    def __init__(self):
        self.source = "array"
        self.mac_device = ""
        self.array_online = True

    @property
    def active_device_name(self):
        if self.source == "mac":
            return self.mac_device or "HUAWEI FreeClip 2"
        return "ReSpeaker XVF3800"

    def switch(self, source, device=""):
        self.source = source
        self.mac_device = device if source == "mac" else ""


class FakeOutputRouter:
    def __init__(self):
        self.mode = "array"
        self.device = ""
        self.array_ready = True

    def set_output(self, mode, device=""):
        self.mode = mode
        self.device = device if mode == "mac" else ""


class Manager:
    def __init__(self):
        self.engine = Mock(model_name='model1')
        self.engine.transcribe.return_value = "明天下午两点，不对，改成四点去公园。"

    def catalog(self):
        return [
            dict(id='model1', name='Qwen3-ASR-1.7B-4bit', backend='mlx', available=True),
            dict(id='nano', name='Fun-ASR-Nano-2512', backend='mlx', available=False),
            dict(id='model2', name='SeACo-Paraformer', backend='funasr', available=True),
        ]

    def switch(self, model_id):
        time.sleep(.3)
        self.engine.model_name = model_id


class SimulatedVoice(VoiceSession):
    def __init__(self, channel):
        super().__init__(channel, engine=Mock())
        # Each probe comes from a fixed speaker, independent of the operator's selection.
        self.probes = cycle("AA?B?")

    def feed(self, job):
        basis = np.eye(5, 192)
        label = next(self.probes) if self.phase == "testing" else self.member
        self.engine.embed.return_value = basis["ABCD?".index(label)]
        super().feed(job)


dist = Path(os.environ.get("HOME_AGENT_TEST_DIST", Path(__file__).resolve().parents[1] / "dist")).resolve()
with (
    tempfile.TemporaryDirectory() as td,
    ExitStack() as mocks,
    patch("home_agent.admin_web.create_app", lambda *args, **kw: create_app(*args, dist=dist, ovsa_dir=Path(td) / "ovsa", **kw)),
    patch("home_agent.admin_web.phone_app", lambda *args, **kw: phone_app(*args, dist=dist, **kw)),
    patch("home_agent.speaker_models.available", return_value=True),
    patch("home_agent.speaker_models.load_engine", return_value=Mock()),
    patch("home_agent.room_speech._synthesize",
          side_effect=lambda *args, **kw: np.full(16000 * 4, 0.05, dtype=np.float32)),
):
    os.chdir(td)
    os.environ.setdefault("HOME_AGENT_WEATHER_OFFLINE", "1")
    if not os.environ.get("HOME_AGENT_TEST_I6"):
        from fixtures.lixiang import FakeHA
        FakeHA().install(mocks.enter_context).add_climate()
    ovsa_dir = Path(td) / "ovsa"
    (ovsa_dir / "data" / "alice").mkdir(parents=True, exist_ok=True)
    (ovsa_dir / "config.json").write_text(json.dumps({
        "agents": [
            {"id": "alice", "displayName": "小舟助手", "channel": "weixin", "primaryRuntime": "agy", "model": "example-pro-high"},
            {"id": "homeagent", "displayName": "麦克", "channel": "home-voice", "primaryRuntime": "agy", "model": "agy:example-fast-low"},
        ],
    }, ensure_ascii=False), encoding="utf-8")
    store = HouseholdStore(Path(td) / "household.db")
    store.upsert_member("dad", "小舟", role="parent", aliases=["爸爸"], instance_id="alice", voice_id="A")
    store.upsert_member("kid", "小米", role="child", aliases=["宝宝"], voice_id="B")
    rt = AdminRuntime(Manager(), ov_connected=True, voice_factory=SimulatedVoice)
    # Run the real local scheduler without a speaker, voice bridge or live data.
    def ring(timer):
        end = threading.Timer(15, timers.finish, args=(timer,))
        end.daemon = True
        end.start()

    timers = LocalTimerManager(store=store, on_ring=ring)
    rt.timer_manager = lambda: (timers, not rt._wake_suspended())
    rt.health = HealthWatch(store, lambda: dict.fromkeys(CHECKS, True), repair=lambda _: False,
                            enabled=lambda: not rt._wake_suspended(), ovsa_dir=ovsa_dir)
    rt.health.check()
    rt.health.start()
    fake_ov = SimpleNamespace(
        read_memories=lambda uris: {},
        write_memory=lambda rec_id, **kw: f"viking://user/family.test/memories/{kw['category']}/auto-capture/{rec_id}.md",
        delete_memory=lambda _uri: True,
    )
    fake_extractor = SimpleNamespace(extract=lambda *a, **kw: empty_extraction())
    auto_capture = AutoCaptureWorker(
        store,
        Path(td) / "auto-capture.json",
        extractor=fake_extractor,
        router=lambda: {"runtimeSource": "live", "runtime": "codex", "model": "test-model"},
        ov_client=fake_ov,
        is_paused=lambda: bool(rt.paused or rt.mode != "normal"),
        on_change=lambda flag: setattr(rt, "auto_capture", bool(flag)),
    )
    rt.attach_auto_capture(auto_capture)
    rt.tts._system_voices_fn = lambda: FAKE_SYS_VOICES
    rt.tts.installed = lambda: True
    rt.tts._render = lambda *args: np.zeros(16000 * 4, dtype=np.float32)
    rt.attach_audio(AudioRouter(FakeInputMux(), FakeOutputRouter(), sd_mod=FakeSoundDevice(),
                                on_change=rt.on_audio_change))
    loopback = WifiNetwork("fixture", "127.0.0.1", IPv4Network("127.0.0.0/8"))
    srv = start_admin(rt, 18436, discover=lambda: loopback, phone_port=18437, store=store)
    last = 0
    try:
        while True:
            now = time.monotonic()
            level = 10**((-48 + 13 * math.sin(now * 5) * math.sin(now * 43) + 8 * math.cos(now * 3)) / 20)
            frame = SimpleNamespace(sample_rate=16000, channels=2, samples=np.full((320, 2), level, np.float32))
            token = rt.observe(frame, SimpleNamespace(packets_received=300, packets_lost=0))
            rt.apply_pending()
            if token and rt.owner and now - last > .35:
                last = now
                rt.handle(UtteranceJob(np.zeros(16000 * 10, dtype=np.float32), dt.datetime.now(),
                                       10, 0, 10, invalidated=token))
            time.sleep(.05)
    finally:
        srv.stop()
        rt.health.close()
        timers.close()
