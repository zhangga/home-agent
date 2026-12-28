"""Interactive local enrollment and in-memory evaluation using the ESP32 stream."""

from __future__ import annotations

import argparse
import os
import plistlib
import signal
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

import numpy as np

from . import individual, speaker_models as models
from .speaker_match import Thresholds, build_template, calibrate, identify
from .speaker_trials import run_trials
from .speakers import MEMBERS, PROFILE_PATH, Profiles, check_sample, has_enrollment, load_profiles, save_profiles
from .speech_stream import utterances
from .udp_audio import UdpAudioReceiver

_PASSAGE = (
    "清晨推开窗户，远处有几只小鸟停在树枝上。",
    "昨晚下了一场雨，路边的叶子看起来格外干净。",
    "我找出放在柜子里的相机，准备出去拍几张照片。",
    "楼下的面包店刚刚开门，空气里飘着烤面包的香味。",
    "走过小桥以后，沿着左边的小路就能看到一片竹林。",
    "林子里很凉快，偶尔能听见风吹过竹叶的声音。",
    "一只橘色的猫趴在长椅上，懒洋洋地晒着太阳。",
    "它抬起头看了看我，伸了个懒腰又睡着了。",
    "前面的草地上，有几个孩子正在一起放风筝。",
    "那只绿色的大风筝越飞越高，最后变成了一个小点。",
    "我在石阶上坐了一会儿，喝完了杯子里剩下的水。",
    "回去的时候，我绕到市场买了些新鲜的水果。",
    "摊主推荐的橙子很甜，我还挑了几颗红苹果。",
    "邻居正在楼下修自行车，我停下来跟他打了个招呼。",
    "回家之后，我把今天拍的照片整理进了相册。",
    "我最喜欢的那一张，正好拍到了小猫打哈欠的样子。",
)
_CALIBRATION = (
    "窗台上的绿植每个星期都要浇水。",
    "今天傍晚我们沿着河边走了一圈。",
    "早餐我想吃一碗热腾腾的面条。",
)
_TEST_TERMS = ["小舟", "阿禾", "小岚", "东门", "西门", "南门"]


@contextmanager
def pause_service():
    """Pause only this checkout's active launch agent, never remove its plist."""
    label = "com.home-agent.asr"
    domain = f"gui/{os.getuid()}"
    target = f"{domain}/{label}"
    plist = Path.home() / "Library/LaunchAgents" / f"{label}.plist"

    def service():
        return subprocess.run(["launchctl", "print", target], text=True, capture_output=True)

    state = service() if sys.platform == "darwin" else None
    if state is None or state.returncode != 0:
        yield
        return
    config = plistlib.loads(plist.read_bytes())
    lines = {line.strip() for line in state.stdout.splitlines()}
    if (Path(config["WorkingDirectory"]).resolve() != Path.cwd() or config["Label"] != label
            or f"working directory = {Path.cwd()}" not in lines or f"path = {plist}" not in lines):
        raise RuntimeError("发现其他目录的同名服务，未进行操作")
    print("将暂时停止本项目的常驻转写，退出后恢复。请在提示后再开始朗读。")
    if input("按回车继续，其他输入取消。").strip():
        raise KeyboardInterrupt
    try:
        subprocess.run(["launchctl", "bootout", target], check=True)
        for _ in range(100):
            if service().returncode != 0:
                break
            time.sleep(0.15)
        else:
            raise RuntimeError("常驻服务未及时停止")
        yield
    finally:
        if service().returncode != 0:
            subprocess.run(["launchctl", "bootstrap", domain, str(plist)], check=True)
        print("已恢复常驻服务。")


class Room:
    """Bind only during a prompted recording window. No files, no OV client."""

    def __init__(self, port: int, channel: int = 0):
        from silero_vad import load_silero_vad

        self.port, self.channel = port, channel
        self.vad = load_silero_vad(onnx=True)
        self.engine = models.load_engine()

    def listen(self, *, continuous=False):
        with UdpAudioReceiver(port=self.port, timeout_s=1.5) as rx:
            print("请开始说话。", flush=True)
            for job in utterances(rx, self.vad, channel=self.channel, timeout=240 if continuous else 18,
                                  finish_after_pause=not continuous):
                if job is None:
                    raise TimeoutError("阵列断流，已丢弃本段，请检查供电和 Wi-Fi")
                yield job

    def _sample(self, job) -> np.ndarray:
        check_sample(job)
        return self.engine.embed(job.audio_16k)

    def register(self, label: str) -> np.ndarray:
        print(f"{label} 请独自朗读一段日常文字，避开试读卡和校准句。每句话 3–8 秒，句间停 2 秒。")
        print("可以跟着屏幕逐句读，进度更新后再读下一句。")
        print(_PASSAGE[0])
        samples = []
        seconds = 0.0
        for job in self.listen(continuous=True):
            try:
                samples.append(self._sample(job))
            except ValueError as exc:
                print(f"已跳过本句（{exc}），请重读。")
                continue
            finally:
                job.audio_16k = np.empty(0, np.float32)
            seconds += job.voiced_s
            print(f"{label}  有效人声 {seconds:.1f}/60 秒  已采纳 {len(samples)} 句", flush=True)
            if seconds >= 60 and len(samples) >= 6:
                return build_template(samples)
            print(_PASSAGE[len(samples) % len(_PASSAGE)], flush=True)
        raise TimeoutError("有效人声不足，请重新登记")

    def calibration(self, label: str) -> list[np.ndarray]:
        samples = []
        for sentence in _CALIBRATION:
            while True:
                input(f"{label} 按回车后朗读一次「{sentence}」")
                parts = []
                try:
                    parts.extend(self.listen())
                    if len(parts) != 1:
                        raise ValueError("请连贯地读完一句")
                    samples.append(self._sample(parts[0]))
                    break
                except ValueError as exc:
                    print(f"{exc}，请重读。")
                finally:
                    for part in parts:
                        part.audio_16k = np.empty(0, np.float32)
        return samples


def _record_member(room: Room, label: str, *, persist: bool):
    purpose = "在本机保存声纹模板和三句校准特征，用于日常认人" if persist else "仅本轮内存试读，退出清空"
    consent = input(f"请 {label} 本人确认同意{purpose}，输入代号 {label} 继续，其他输入取消。")
    if consent.strip().upper() != label:
        raise KeyboardInterrupt
    return room.register(label), room.calibration(label)


def register_group(room: Room, labels: list[str], *, persist: bool) -> Profiles:
    if len(labels) == 1:
        return _individual_profiles(room, labels[0], persist=persist)
    templates, trials = {}, {}
    for label in labels:
        templates[label], trials[label] = _record_member(room, label, persist=persist)
    return _calibrate_group(templates, trials, room.channel)


def _individual_profiles(room: Room, label: str, *, persist: bool) -> Profiles:
    if persist:
        old = individual.read_existing(PROFILE_PATH, room.channel)
    else:
        old = Profiles({}, Thresholds(), room.channel, calibrated=False)
    template, samples = _record_member(room, label, persist=persist)
    profile = individual.with_member(old, label, old.names.get(label, label), template, samples)
    if persist:
        return profile
    trial = individual.test_profile(profile)
    if trial is None:
        raise ValueError("未能完成单人试读校准，请重新登记。")
    return trial


def _calibrate_group(templates, trials, channel: int) -> Profiles:
    try:
        thresholds = calibrate(templates, trials)
    except ValueError as exc:
        raise ValueError("声纹区分度不足。请关掉电视，确认每次只有一位成员说话后重新登记。") from exc
    print(f"校准后最低相似度 {thresholds.score:.3f}，最低分差 {thresholds.margin:.3f}")
    for label, samples in trials.items():
        hits = sum(identify(v, templates, thresholds).speaker == label for v in samples)
        print(f"{label} 本人校准通过 {hits}/{len(samples)} 句")
        if not hits:
            raise ValueError(f"{label} 无可用匹配，请检查环境并重新登记")
    return Profiles(templates, thresholds, channel,
                    probes={label: individual.normalized_probes(samples) for label, samples in trials.items()})


def trial_session(room: Room, profiles: Profiles) -> None:
    asr = None
    full_group = set(profiles.templates) == set(MEMBERS)

    def read_card():
        segments = []
        for job in list(room.listen()):
            try:
                speaker = profiles.match(room.engine, job).speaker
                text = asr.transcribe(job.audio_16k, hotwords=_TEST_TERMS if speaker else None)
                segments.append((speaker, text))
            finally:
                job.audio_16k = np.empty(0, np.float32)
        return segments

    print("本轮声纹仅留在内存，不读取家庭热词，不同步记忆。")
    if len(profiles.templates) == 1:
        print("单人试说只检验是否匹配本人，无法判断与其他家人的区分度。")
    prompt = "回车试说一句，输入 48 开始读卡，q 退出。" if full_group else "回车试说一句，q 退出。"
    while True:
        choice = input(prompt).strip().lower()
        if choice == "q":
            return
        if choice == "48":
            if not full_group:
                print("完整试读需要 A、B、C、D 四位参与者。")
                continue
            if asr is None:
                from .asr_engines import create_asr_engine
                asr = create_asr_engine()
            run_trials(read_card)
        elif not choice:
            try:
                for job in room.listen():
                    try:
                        result = profiles.match(room.engine, job)
                    finally:
                        job.audio_16k = np.empty(0, np.float32)
                    margin = f"分差 {result.margin:.3f}  " if len(profiles.templates) > 1 else ""
                    print(f"{result.speaker or '未知'}  相似度 {result.score:.3f}  {margin}{result.reason}")
            except TimeoutError as exc:
                print(exc)


def show_status() -> None:
    if not has_enrollment(PROFILE_PATH):
        print("未保存声纹，登记并校准前暂停日常收录。试读请运行 ./scripts/speakers.sh trial")
        return
    try:
        profiles = load_profiles(PROFILE_PATH)
    except FileNotFoundError as exc:
        raise ValueError(f"未找到 {models.NAME} 声纹档案，登记并校准前暂停收录。") from exc
    labels = sorted(profiles.combined)
    print(f"本机登记 {'、'.join(labels) or '无'}，声道 {profiles.channel}。")
    if profiles.calibrated and len(profiles.templates) >= 2:
        active = sorted(profiles.templates.keys() - profiles.pending.keys())
        print(f"日常认人使用 {'、'.join(active) or '无'}，"
              f"相似度 ≥ {profiles.thresholds.score:.3f}，分差 ≥ {profiles.thresholds.margin:.3f}。")
    else:
        print("日常收录已暂停，至少两人登记并完成全员校准后才能启用。")
    if profiles.pending:
        print(f"{'、'.join(sorted(profiles.pending))} 暂停日常识别，待全员校准后启用新声纹。")
        missing = sorted(profiles.combined.keys() - profiles.probes.keys())
        if missing:
            print(f"待补录校准特征的成员为 {'、'.join(missing)}，可逐人登记。")


def main():
    parser = argparse.ArgumentParser(description=f"在本机使用 {models.NAME}，支持声纹登记和试读。")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("status", help="仅显示本机代号和阈值")
    forget = commands.add_parser("forget", help="撤销一位成员或清空全部声纹")
    forget.add_argument("member", choices=[*MEMBERS, "all"])
    for cmd, help_text in (("trial", "只在内存登记和试读"), ("enroll", "逐人补录或整组登记，确认后保存本机声纹特征")):
        p = commands.add_parser(cmd, help=help_text)
        p.add_argument("labels", nargs="*", default=list(MEMBERS), metavar="代号",
                       help="单个代号只处理本人，多个代号整组登记，默认 A B C D")
        p.add_argument("--port", type=int, default=os.getenv("HOME_AGENT_UDP_PORT", "12345"))
    args = parser.parse_args()
    try:
        print(f"声纹模型为 {models.NAME}。")
        if args.command == "status":
            show_status()
            return
        if args.command == "forget":
            profiles = load_profiles(PROFILE_PATH)
            profiles.forget(args.member)
            save_profiles(profiles, PROFILE_PATH)
            show_status()
            return

        labels = [s.upper() for s in args.labels]
        if not labels or len(labels) != len(set(labels)) or not set(labels) <= set(MEMBERS):
            parser.error("请用 1–4 个不同代号，例如 A 或 A B")
        if not sys.stdin.isatty() or not sys.stdout.isatty():
            parser.error("登记和试读需在交互终端运行，以便本人确认")
        persist = args.command == "enroll"
        single = len(labels) == 1
        if persist:
            if single:
                print(f"仅登记或更新 {labels[0]}，保留其他成员。至少两人登记并完成全员校准后，新声纹才用于日常认人。")
            else:
                print("正式登记将替换整组档案。")
            print("本机保存声纹模板和三句校准特征，不保存声音。通过识别的后续转写会同步到 OpenViking。")
        print("正在加载本机模型。请先关闭电视并保持安静，看到“请开始说话”再朗读。", flush=True)
        room = Room(args.port)
        with pause_service():
            revision = individual.version(PROFILE_PATH) if persist else None
            profiles = register_group(room, labels, persist=persist)
            if not persist:
                trial_session(room, profiles)
            else:
                who = f"{labels[0]} 本人" if single else "全组"
                if input(f"确认{who}同意，输入 SAVE 将声纹模板和校准特征保存至本机，其他输入放弃。").strip() != "SAVE":
                    print("已放弃，未保存本次登记。")
                    return
                if individual.version(PROFILE_PATH) != revision:
                    raise ValueError("声纹档案已变更，本次登记未保存，请重新开始。")
                save_profiles(profiles, PROFILE_PATH)
                show_status()
    except (KeyboardInterrupt, EOFError):
        print("\n已结束。")
    except (OSError, ValueError, RuntimeError, ImportError, subprocess.CalledProcessError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    # Also unwind the launchd pause when the terminal is closed.
    for sig in (signal.SIGHUP, signal.SIGTERM):
        signal.signal(sig, signal.default_int_handler)
    main()
