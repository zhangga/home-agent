# 客厅追问判断的本地推理选型与本机测速

2026-12-30 · Apple M1 Pro，16 GB 统一内存，macOS 14.4.1，Ollama 0.40.26。

**建议保留 Ollama，优先用固定例句在后台预热。** 这台 Mac 已经用 Metal 跑两个本地模型。模拟模型卸载后再问“那后天呢？”，判断耗时中位数为 **1.94 秒**。若在追问前已用虚构例句预热，判断只需 **226 毫秒**。预热本身还有约 1.91 秒的工作，必须提前完成才能缩短等待。

这个收益只涉及没再叫名字的追问和纠正。[唤醒处理](../src/home_agent/standard_wake.py)把直接叫“麦克”的问题交给[标准 SuperAgent 实例](config-guide.md)。如果想缩短第一句正式回答的等待，应分别测断句、转写、主问答返回首句、语音合成和音箱起声，按[语音架构](design.md#客厅语音体验)排除过渡语。普通追问还可能等上一段播完，明确纠正才会立即打断。

## 这台 Mac 上哪些环节用了硬件加速

| 环节 | 本项目的实现 | 实测或配置依据 |
|---|---|---|
| 收音后的转写、回答后的播报 | [默认转写](../src/home_agent/asr_engines.py)用 Qwen3-ASR 1.7B 4-bit MLX，可选 FunASR。[播报](local-tts-research.md)可用 Kokoro MLX 或系统语音 | 两者均独立于 Ollama |
| 插话初筛 | [qwen3-embedding:0.6b](https://ollama.com/library/qwen3-embedding:0.6b)，GGUF Q8_0，文件约 639 MB | [判断器](../src/home_agent/followup.py)首次对 92 条固定例句做向量化并计算分类权重。之后每次只批量处理新话语、上一问和可选的上一答 |
| 候选复核 | [qwen3:1.7b](https://ollama.com/library/qwen3:1.7b)，GGUF Q4_K_M，文件约 1.36 GB | 初筛挑出的候选才会复核。输入含 14 组固定示例，关闭思考，上下文 2048 个词元，最多生成 5 个词元，只接受 0、1、2 |

测试实例的 [`/api/ps`](https://docs.ollama.com/api/ps) 显示两个模型的 [`runner`](https://github.com/ollama/ollama/blob/v0.40.26/api/types.go#L1007-L1018) 都是 `llamacpp`，`size_vram` 等于 `size`，合计约 2.25 GiB。启动时确认使用 Apple M1 Pro 的 Metal 后端。[全部加载到 GPU](https://docs.ollama.com/faq#how-can-i-tell-if-my-model-was-loaded-onto-the-gpu)描述模型放在哪里，不能据此推算 GPU 利用率或全机内存增量。

## 追问前做多少准备才有效

固定用[回归样例](../tests/test_followup.py)里的天气问答接“那后天呢？”。下表每行独立测 3 次，单位为毫秒。提前准备和收到追问后的耗时分别取中位数。

| 起始状态 | 追问前的动作 | 准备耗时 | 追问判断耗时 | 判断耗时范围 |
|---|---|---:|---:|---:|
| 两个模型和分类权重都未加载 | 无 | — | 3,276 | 2,984–5,462 |
| 同上 | 算好 92 条例句的分类权重，并用一道虚构算术题完整复核一次 | 3,613 | 224 | 205–397 |
| 分类权重已在内存，两个模型均已卸载 | 无 | — | 1,941 | 1,919–3,793 |
| 同上 | 向量模型处理一组虚构短句，复核模型只发空请求加载 | 1,119 | 907 | 890–929 |
| 同上 | 向量模型处理同一组短句，复核模型带完整固定示例跑一次 | 1,913 | 226 | 197–457 |

**只加载模型，还得等它读完提示词。** 后两组收到追问时，复核的 `prompt_eval_duration` 中位数分别为 773 和 67 毫秒，生成标签分别约 15 和 13 毫秒。把固定提示词和示例一起预热，比追求每秒多生成几个词元更值得先试。两组都沿用当前 2048 的复核上下文，预热用算术题，计时用天气题。

**连续使用时，判断已经很短。** 预热后按原顺序运行 15 条虚构样例，共 4 轮。60 次判断中位数 114 毫秒，P95 为 134 毫秒。只需初筛的 20 次中位数 39 毫秒，进入复核的 40 次中位数 127 毫秒。60 次结果都符合测试预期。部分例句与提示词重合，不能据此估算真实客厅的误打断率。

## 16 GB 机器上的内存取舍

只改 [`/api/embed`](https://docs.ollama.com/api/embed) 的 `options.num_ctx`，保留 `truncate=false`，复核不变。每种配置分别回放 15 条样例，并对比最长输入。占用来自 Ollama 报告的向量模型 `size_vram`。

| 向量上下文 | 占用 | 较默认少用 | 回归样例 | 320 个罕见字符的边界测试 |
|---|---:|---:|---:|---|
| 4096（本机默认） | 1,158 MiB | — | 15/15 | 通过 |
| **1536** | **848 MiB** | **310 MiB** | **15/15** | **通过** |
| 1024 | 768 MiB | 390 MiB | 15/15 | 3 组均报输入过长 |

[上一答最多取 320 个字符](../src/home_agent/followup.py)，字符数和词元数不同。普通中文、混排、重复表情等五组测试在三个配置下均成功。另将 U+2EBF0、U+30000、U+10FFFD 分别重复 320 次，每组编码为 1,281 个词元。因此初筛采用 1536，保留拒绝截断的保护。此项证据支持节约内存，尚未证明能加快判断。

## 是否值得换推理框架

[Apple MLX](https://github.com/ml-explore/mlx)针对 Apple 芯片的统一内存设计。[Ollama 支持 Metal](https://docs.ollama.com/gpu#metal-apple-gpus)，也集成了 MLX。根据 0.40.26 的[格式判断](https://github.com/ollama/ollama/blob/v0.40.26/server/images.go#L94-L99)和[调度代码](https://github.com/ollama/ollama/blob/v0.40.26/server/sched.go#L553-L613)，现有 GGUF 模型走 llama.cpp，MLX 路径需要适配的 Safetensors 权重。[官方 MLX 跑分](https://ollama.com/blog/mlx-performance)用了 8,300 个输入词元和不同量化，不能照搬到这台 M1 Pro 的短分类任务。其他平台可按硬件选用 [NVIDIA CUDA、AMD ROCm](https://docs.ollama.com/gpu) 或 [Intel OpenVINO](https://github.com/QwenLM/Qwen3#openvino)。

如预热后仍有明显的复核延迟，可以仅对第二步试用 [MLX LM](https://github.com/QwenLM/Qwen3#mlx-lm) 和 [Qwen3-1.7B 的社区 4-bit 权重](https://huggingface.co/mlx-community/Qwen3-1.7B-4bit)。[服务接口](https://github.com/ml-explore/mlx-lm/blob/main/mlx_lm/SERVER.md)采用 OpenAI 风格，需适配消息模板、关闭思考、数字约束和故障处理。保留初筛，避免同时改变 [1024 维向量及其计算方式](https://huggingface.co/Qwen/Qwen3-Embedding-0.6B)，使现有阈值失准。若另试 Ollama 内置 MLX，按[官方说明](https://docs.ollama.com/faq#how-do-i-control-the-mlx-conversation-cache)关闭磁盘对话缓存。**本次没有对 MLX LM 做同机对跑。**

## 实施与复测

[常驻语音入口](../src/home_agent/asr_pipeline.py)已启用后台预热。[唤醒服务](../src/home_agent/standard_wake.py)就绪后先准备分类权重，向主助手成功提交问题后才用固定例句预热两步。成功后 4 分钟内不重复预热，空闲时不发请求，沿用 [Ollama 的空闲卸载设置](https://docs.ollama.com/faq#how-do-i-keep-a-model-loaded-in-memory-or-make-it-unload-immediately)。预热与真实判断使用不同线程，在阶段之间检查取消和正在处理的插话。用户在预热完成前插话，仍可能遇到加载延迟。

**冷启动核验。** 首次加载时，Ollama 返回成功状态仍可能碰到客户端读取超时。后台预热遇到超时最多重试一次，重试前检查取消和真实插话。真实判断的时限不变。查看本次启动后的 `logs/asr.out.log`，只筛选 `stage=followup_warmup`。成功记录只含阶段、结果、尝试次数和总耗时。

- `phase=weights result=ready` 表示已算好固定例句的分类权重。仅启动服务时通常只会看到这一条。
- `phase=models result=ready` 表示初筛向量有效，且复核返回 `done=true` 和合法标签（`0`、`1` 或 `2`）。响应不完整或标签无效时，不记录预热成功，也不进入 4 分钟冷却，下次提交问题时可再次预热。模型仍在内存中时可用 `ollama ps` 核对初筛上下文 1536、复核上下文 2048。

**改动后复测。** 使用[模拟音箱与测试连接器](../tests/test_step2_standard_voice.py)配合两个真实模型。每次独立启动，等后台预热完成后，模拟回答结束并输入“那后天呢？”。从提交转写文本到判断线程完成，首次三轮分别约 504、161、152 毫秒，修复预热误报后按相同方法再测三轮，分别约 282、143、147 毫秒。初筛上下文为 1536，Ollama 报告约 848 MiB，复核仍为 2048。启用真实模型后，9 项追问测试全部通过。

真实客厅还需要覆盖未出现在示例中的闲聊、回声、追问和纠正，比较误打断、漏接、超时、首句出声和语音卡顿。遵守[记忆边界](design.md#记忆与业务状态的边界)，只保留计时和计数，不保存家庭语音、转写或向量。

## 测量口径与限制

- 使用临时目录、现有模型的独立副本和仅绑定本机的临时 Ollama 实例，关闭云端和磁盘对话缓存。对 [`judge_followup`](../src/home_agent/followup.py) 从传入文本到返回判断计时，包含本地 HTTP、模型按需加载与计算。每组新建已就绪的空实例，清除或保留 Python 分类权重来模拟两种起始状态。没有清系统文件缓存，也没有等待实际空闲到期。
- 诊断脚本放宽读取超时以便分解延迟。正式计时前另有一次复核等待 12 秒超时，未计入表内，后续三次冷启动未复现。项目原有初筛和复核的套接字超时分别为 3 秒和 5 秒，[过期判断会丢弃](../src/home_agent/standard_wake.py)。这些数据不能用来估计线上超时概率。
- [嵌入](https://docs.ollama.com/api/embed)和[复核](https://docs.ollama.com/api/chat)的服务端耗时由纳秒换算为毫秒。P95 取排序后第 `ceil(0.95 × 样本数)` 项。改动前后均将[追问测试](../tests/test_followup.py)连接定向到预热好的隔离实例，保留原请求超时。仅测文本判断，未测与语音并发的端到端体验，未修改运行中的服务或配置。
