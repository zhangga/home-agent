# MacBook 首次搭建指南

这份指南用于单人检查 USB 收音、音箱播报和阵列断电。客厅使用[Wi-Fi 双向音频](wifi-playback.md)时，音箱接阵列。已有无线收音的设备无需为测试问答切换 XMOS 固件。

## 1. 开箱先看型号

目前确认麦克风带 ESP32。项目按 [ReSpeaker XVF3800 + XIAO ESP32-S3 带壳版](https://www.seeedstudio.com/ReSpeaker-XVF3800-With-Case-XIAO-ESP32S3-p-6628.html)（SKU `114993702`）设计。看包装、订单或板上丝印，确认完整型号。

**只有「ESP32」字样还不能确定音频芯片和固件。** 若型号不符或看不清，先做第 2 节的 Mac 环境准备，按实际板卡说明确认接口。不要套用下文的 XMOS 刷写步骤。

备好能传数据的 USB-C 线。若有带 AUX IN 或 LINE IN 的有源小音箱，再准备 3.5 mm 音频线。音箱不合适时先测输入，播报记为「未测」。

## 2. 联网准备，麦克风保持断电

首次在 MacBook 上取项目时，在终端进入想存放项目的目录后执行。已有本地副本时直接进入项目根目录。

```bash
git clone https://github.com/zhangga/home-agent.git
cd home-agent
```

在「关于本机」查看芯片和内存，终端检查系统与工具。无需复制整份系统报告或序列号。

```bash
sw_vers
uname -m
python3 --version
brew --version
say -v '?' | grep -i zh
```

有 Python 3 就能准备电平检查。缺少 Python 时先安装适配本机的 [Python 3](https://www.python.org/downloads/macos/)。首次创建虚拟环境，之后新开终端只需在项目根目录执行 `source .venv/bin/activate`。

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install numpy sounddevice
python -m pip check
python -c 'import numpy, sounddevice; print("音频依赖已就绪")'
```

- 确认是上述带壳版时，提前按[官方 DFU 指南](https://github.com/respeaker/reSpeaker_XVF3800_USB_4MIC_ARRAY/blob/master/xmos_firmwares/dfu_guide.md)准备工具。有 [Homebrew](https://brew.sh/) 可运行 `brew install dfu-util`。把[官方固件仓库](https://github.com/respeaker/reSpeaker_XVF3800_USB_4MIC_ARRAY)完整下载为 ZIP，解压到本项目之外，保留其中的 `xmos_firmwares/dfu_guide.md` 供离线查看。设备已有 USB 音频输入和输出时跳过刷写。
- 需要测播报但没有中文声音时，先[下载 macOS 中文声音](https://support.apple.com/zh-cn/guide/mac-help/mchlp2290/mac)。没有 Homebrew、Python 或音箱时，仍可用第 3 节的系统工具检查 USB 设备。

## 3. 断网接线，确认输入和输出

MacBook 接电、开盖。退出联网助手、会议和录音软件，关闭 Wi-Fi，断开网线及其他网络连接。已配网的 ESP32-S3 也须确认不会自动连接并推流。打开本地的 `docs/week-0-validation.md` 备用。收音前先征得在场家人同意。

```text
MacBook ── USB 数据线 ── XVF3800 的 XMOS USB-C 口（靠近 3.5 mm 插孔）
                         └─ 3.5 mm 输出 ── 有源小音箱 AUX IN（音箱单独供电）
```

XIAO 编程口留空，阵列只接一路电。音箱接阵列，保留回声消除所需的播放信号。打开「音频 MIDI 设置」，或在插线前后分别执行以下命令，对比新增设备。

```bash
system_profiler SPAudioDataType
```

| 看到什么 | 接下来做什么 |
|---|---|
| 阵列同时有输入和输出 | 记下两个名称、采样率和声道数，直接进入第 4 节 |
| 只有 MacBook 内置设备、只见串口或缺少一侧 | 核对型号、XMOS 接口和供电，换一根已知能传数据的线直连，再查一次 |
| 确认是 114993702，排查后仍无 USB 音频 | 该版出厂使用 I²S。按[固件检查步骤](week-0-validation.md#断网后先确认-xmos-的-usb-模式)进入安全模式，先运行 `dfu-util -l`。仅在目标唯一、镜像匹配时切换 XMOS 的 Upgrade 分区，保留 Factory，不刷 ESP32。重启后重新检查输入输出 |
| 型号、固件或目标分区无法确认 | 停在检查步骤，记下现象。需要联网查资料时先拔掉阵列 |

## 4. 只看电平，不存录音

把阵列放到茶几上，拾音孔朝向沙发。按[输入输出检查](week-0-validation.md#接通小音箱核对输入和输出)运行其中的 **5 秒电平脚本**，输入名填阵列全名。每测一次重新运行脚本。首次出现麦克风权限提示时，只允许实际运行脚本的应用访问。

| 检查 | 现场操作 | 通过条件 |
|---|---|---|
| 近处和远处 | 先在约 0.5 米处，再到最远常坐座位，用日常音量说“今天下午去公园散步” | 两处说话时电平都有相应起伏，记录距离、溢出和削顶情况 |
| 静音键 | 按下静音、解除静音后各说一遍 | 静音时电平不随说话变化，解除后恢复 |
| 小音箱 | 用同节的 `say` 命令指定阵列输出，播放虚构短句 | 只有外接小音箱出声，首尾完整 |
| 物理断电 | 在茶几端拔掉唯一的 USB 线，再查系统设备列表 | 阵列和 ESP32 均断电，阵列输入和输出都消失。MacBook 内置设备仍会列出 |
| 手动恢复 | 重新接线，重新确认设备名，再手动测一次 | 收音恢复，有音箱时再听一次首句 |

退出测试程序、拔掉阵列后再联网。只在本机记录配置和各项的「通过 / 失败 / 未测」，不要提交设备原始输出、音频、声纹或家庭转写。电平有变化只能说明有信号，识别准确率和程序断连保护仍待实测。

## 5. 下次从哪里接着做

做 USB 转写测试时，用支持 USB 输入的离线测试程序固定到这块阵列的一路处理后人声。先读含改口的虚构句“明天下午两点，不对，改成四点去公园”，检查整句转写是否保留了改口过程。拔线后程序必须停采，禁止切到内置麦克风。此阶段只在屏幕临时显示，不写入记忆。

需要比较有线与无线效果时，按[USB 基线与模型对照](week-0-validation.md)做 48 次试读、电视干扰和播报测试。硬件检查中的固定短句只验证播放通路。完整语音问答和故障恢复见[客厅双人测试](phase-1-living-room-test.md)与[无线双向音频验收](wifi-playback.md#无线双向音频验收)。
