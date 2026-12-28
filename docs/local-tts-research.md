# 客厅普通话播报选型与本机测速

2026-12-27 · Apple M1 Pro（10 核），16 GB 统一内存，macOS 14.4.1。客厅常驻服务保持运行，以下试验在独立进程中完成。没有切换客厅音色，也没有改收音、声纹、音箱或设备固件。

**优先试听 A 和 B，首选 Kokoro v1.1-zh 的 MLX 版本。** A 是清晰利落的女声，B 是较平稳的男声。两者都可以先生成整句，沿用当前播放器。以 A 为例，本机从拿到文字到估计开始有声音的中位数为 **213 毫秒**。现用 Tingting 为 **72 毫秒**，差约 **141 毫秒**。这是合成环节的差值，实际使用还要计入问答、传输和音箱出声。

要是更喜欢对话感，可以听 D 的 Serena。它的语调起伏更明显，同一句的停顿也更不稳定。E 的 Junhao 流式起声略快于 A，但要改播放器，且部分样本开头听感很紧。先听自然度，再决定是否值得为流式播放增加复杂度。

## 预热后的结果

时间单位为毫秒。**整句就绪**是生成到最后一块的实测中位数。**首个含声块**是能够提交含声音频的时间，按整句输出的引擎须等整句就绪。**本机起声**再考虑音频开头的静音，按每条样本估算后统计。所有值均不包含无线传输、阵列缓冲和实际扬声器延迟。

| 试听 | 本地音色与实现 | 整句就绪 | 首个含声块 | 本机起声中位数 | 本机起声 P95 |
|---|---|---:|---:|---:|---:|
| H | 当前系统 Tingting，语速 0.50 | 33 | 33 | 72 | 95 |
| **A** | **Kokoro MLX · zf_001 女声，1.20** | **180** | **180** | **213** | **316** |
| **B** | **Kokoro MLX · zm_010 男声，1.18** | **187** | **187** | **220** | **334** |
| C | Kokoro MLX · zf_018 女声，1.25 | 197 | 197 | 230 | 372 |
| D | Qwen3-TTS 0.6B · Serena，MLX 4-bit 流式 | 1,746 | 227 | 439 | 657 |
| E | MOSS-TTS-Nano · Junhao，ONNX 流式 | 1,201 | 197 | 200 | 209 |
| F | MOSS-TTS-Nano · Lingyu，ONNX 流式 | 1,334 | 338 | 408 | 443 |
| G | MeloTTS 中英双语，ONNX，1.03 | 618 | 618 | 707 | 1,326 |
| K1 | Kokoro v1.1-zh · zf_001，CPU INT8，1.05 | 1,755 | 1,755 | 1,813 | 3,477 |
| K2 | Kokoro v1.1-zh · zf_001，MLX，1.05，保留原静音 | 200 | 200 | 500 | 599 |

[现有本地合成器](../src/home_agent/usb_voice.py)先生成整句再重采样，[无线播放器](../src/home_agent/wifi_voice.py)拿到完整波形才开始发包。D、E、F 的起声估算需要边生成边播放。仅替换当前合成函数时，这三项至少要先等整句就绪。

### 听感与风险

- **女声 A 和男声 B** 在“月球”“一千米”两组额外短答里都能听清首字。C 的两段短答开头有明显吸气，停顿约三分之一秒。极短答只做试听，不计入表内统计。自然度仍由家人试听决定。
- **速度和静音要一起调。** K2 在合成后的开头留有约 289 毫秒低电平音频。A 把语速参数调到 1.20，裁掉部分静音，保留下来的起始低电平中位数约 34 毫秒。在较长的月亮例句中，A 的音频长 4.46 秒，当前系统约 4.76 秒。另一轮独立复测 K3 的起声中位数为 212 毫秒。
- **流式首块可能是静音。** D 的首块就绪中位数约 125 毫秒，首个含声块约 227 毫秒。“一公里等于一千米”五次生成的文件长 2.08 至 8.80 秒，首次试听的版本为 5.28 秒，停顿偏长。E 的部分样本从首个采样点就已有声音，需核对首音是否完整。F 在月亮例句中停顿较明显。
- **并发会影响稳定性。** 另一次 F 与其他合成任务部分重叠的试验中，25 次有 2 次按首块立即播放会缺超过 40 毫秒的后续缓冲。分开测速时，D、E、F 均未出现这一现象。这里按各块生成时刻和累计音频时长推算，不能据此推断无线丢包率。主动转写、多人分离与合成同时繁忙时仍需另测。

## 如何复核听感与计时

1. **先比较音色，不动现场。** 离线试听页的 A–D 可连续听同一句，也可隐藏名称。听完再切换到数字和极短答，关注首字、停顿、尾字和有没有播音腔。试听页播放已生成的文件，点击响应不反映合成耗时。
2. **分开统计冷启动和预热。** A 所在的测试进程加载约 1.7 秒，首次预热另需约 0.55 秒，导入环境也有成本。复测时记录加载和首轮耗时，预热后再比较各音色。
3. **检查首音。** 用相同文本、音色、模型版本和语速，分别试听保留与裁去前导静音的 16 kHz 单声道音频。单列首字受损或缺失次数。只用公开测试句。
4. **用真机验收。** 同一位置交替测现用和候选音色，先测两道常识题、时间数字和物品位置，再按[客厅双人测试](phase-1-living-room-test.md)核对 30 个问题的正确率与说完到首句有效内容 P95。单列提示音确认超时、回答缺块、换人打断和重启后首轮。已有真机试音发生过缺块和回执超时，换音色无法解决这类故障。

## 测量方法与来源

- 每种配置先用无关短句预热，再轮换 5 句各 5 次。F 为 5 句各 2 次，P95 等于该组最大值。表中 9 组各 25 次加 F 的 10 次，另有 A 的复测 K3 共 25 次，明细共 260 条。P95 取升序第 `ceil(0.95 × 样本数)` 项，仅用于本机选型。冷启动、极短答和并发试验另计。使用预置音色，未读取家人的录音或声纹，未把测试文字发给在线合成服务。
- 例句为“地球的天然卫星是月球。”“一公里等于一千米。”“车钥匙在客厅茶几上。”“明天下午三点有个家庭会议。”“地球的天然卫星是月球，也就是我们常说的月亮。”测试覆盖纯普通话。真实日期、数字缩写、多音字和中英混读需另测。
- 计时从接收文本开始，包含文本处理、推理、取回波形和重采样到 16 kHz。流式的整句时间截至最后一块就绪。起声估算取首个含声块就绪和首块就绪加起始静音两者中较晚的时间。含声阈值为归一化绝对幅度超过 0.008，可能包含吸气声。A、B、C 和 K3 按首次超过 0.001 的位置向前保留 30 毫秒，再测起声。试听文件仅调整整体增益，没有加速回放。
- [Kokoro 中文 v1.1](https://huggingface.co/hexgrad/Kokoro-82M-v1.1-zh)包含 100 个中文音色。[音色映射](https://k2-fsa.github.io/sherpa/onnx/tts/all/Chinese-English/kokoro-multi-lang-v1_1.html)及[作者示例](https://huggingface.co/hexgrad/Kokoro-82M-v1.1-zh/blob/main/samples/make_zh.py)可核对女声与男声。MLX 测试用 [FluidInference 转换权重](https://huggingface.co/FluidInference/kokoro-82m-v1.1-zh-mlx/tree/c9344dc63609cac20ee9e195d44a101eaff255be)、[mlx-audio](https://github.com/Neywa-Labs/mlx-audio/blob/main/mlx_audio/tts/models/kokoro/kokoro.py) 0.6.13、MLX 0.32.5 和 [Misaki](https://github.com/hexgrad/misaki/blob/main/misaki/zh.py) 0.9.4，显式选择 `ZHG2P(version="1.1")`，MLX 缓存上限 128 MiB。K1 与 [MeloTTS](https://github.com/myshell-ai/MeloTTS) 分别用 sherpa-onnx 2.0.4 的 [Kokoro INT8 包](https://k2-fsa.github.io/sherpa/onnx/tts/pretrained_models/kokoro.html)和 [Melo 中英包](https://k2-fsa.github.io/sherpa/onnx/tts/pretrained_models/vits.html)，CPU 3 线程。
- [Qwen3-TTS 0.6B CustomVoice](https://huggingface.co/Qwen/Qwen3-TTS-12Hz-0.6B-CustomVoice)用[社区 MLX 4-bit 版](https://huggingface.co/mlx-community/Qwen3-TTS-12Hz-0.6B-CustomVoice-4bit/tree/08c72cad5e2fd0f41730c8bd1f28149585e46361)，中文 Serena，流式间隔 0.16 秒，生成上限 110 步。8.80 秒正好达到时长上限，该样本需核对是否截断。[技术报告表 2](https://arxiv.org/html/2601.15621v1#S2.T2)的 97 毫秒来自内部 vLLM 和 CUDA Graph 环境，本机使用 MLX 另测。
- [MOSS-TTS-Nano](https://github.com/OpenMOSS/MOSS-TTS-Nano#onnx-cpu-inference)用[官方 ONNX 权重](https://huggingface.co/OpenMOSS-Team/MOSS-TTS-Nano-100M-ONNX)、[配套音频编解码器](https://huggingface.co/OpenMOSS-Team/MOSS-Audio-Tokenizer-Nano-ONNX)和[官方 CPU 运行时](https://github.com/OpenMOSS/MOSS-TTS-Nano/blob/main/ort_cpu_runtime.py)，ONNX Runtime 1.32.0，CPU 3 线程，固定采样模式，最多 112 帧，按官方策略增量解码。
