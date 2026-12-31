# Home Agent 开箱即用安装与引导实施方案

> **方案状态：已定稿（待分阶段实施）**
>
> - **目标设备**：仅支持 Apple Silicon Mac（macOS 14 及以上、16 GB 内存）。
> - **目标用户**：按完全不懂技术的家人设计（DMG 向导安装 + 菜单栏常驻，保留命令行安装备选）。
> - **记忆底座**：强制使用 OpenViking，全新环境由安装器在本机部署并隔离家庭/个人身份。
> - **双接入方案**：国际版默认 `Codex`（ChatGPT 登录 + OpenAI Key）；国内版默认 `Pi`（默认预选火山方舟豆包 Seed 单 Key 通配，DeepSeek 列入首批已验证模型供直接切换）。
> - **应用签名**：暂按无 Apple Developer ID 设计（首次放行指引 + App 外壳长期不变以保住麦克风授权）。
> - **架构关系**：本规划严格遵守[架构设计](design.md)、[记忆与业务状态的边界](design.md#记忆与业务状态的边界)及[开发约定](../AGENTS.md)，核心架构与现有仓库开发运行链路零改动；待各阶段实施并实机验收后，再将正式落地的运行时与部署说明同步回 [design.md](design.md)。

---

## 1. 目标

家人下载 `Home Agent 安装助手.dmg`，第一次打开时按图示放行一次。之后全程用鼠标，选好方案，跟着向导走完。最后对 Mac 说“麦克，明天天气怎么样”，Mac 扬声器能播出回答。

## 2. 为什么引入 Pi

| 项目 | 现状（Codex） | 引入 Pi 后 |
|---|---|---|
| 可选模型 | 只能用 OpenAI，或支持 Responses API 的服务商（方舟、百炼） | 内置 30 多家服务商，包括 DeepSeek、Kimi、GLM、通义、豆包、OpenRouter、Anthropic、Gemini，以及本地 Ollama。还可以用 `models.json` 接任意 OpenAI 兼容接口 |
| DeepSeek Key | 不能直接用，需要额外加网关 | **可以直接用** |
| 和 ovsa 的关系 | ovsa 的标准运行时 | **同样是 ovsa 的标准运行时**（`ovsa pi`，复用 `~/.pi/agent`）。不用改 SuperAgent，符合“零魔改” |
| 挂载家庭工具 | `.codex/config.toml` | `.pi/mcp.json`，标准 MCP 格式，和现在 agy 的 JSON 结构一致 |
| 提示词适配 | Codex 的提示词按 GPT 调优，换用国产模型后效果可能变差 | Pi 的系统提示词很精简，更容易适配不同模型，token 开销也更小，对客厅语音的延迟有利 |

**结论：** 国际版保留 Codex（ChatGPT 订阅体验最好），国内版改用 Pi。这样不再需要“Codex 接方舟”这条路径，**测试仍然只有两条主路径**。

## 3. 两套方案

| | **国际版**（默认，用于有 ChatGPT 订阅的情况） | **国内版**（不用翻墙） |
|---|---|---|
| 运行时 | Codex，用 ChatGPT 账号登录 | Pi |
| 麦克大脑的模型 | Codex 推荐模型 | 默认火山方舟豆包 Seed。也可以在**已验证模型列表**里换成 DeepSeek、Kimi、GLM、通义等 |
| 记忆服务（OpenViking） | OpenAI Key | 火山方舟 Key，使用 OpenViking 原生的 `volcengine` provider |
| 用户需要准备的 Key | ChatGPT 订阅加一个 OpenAI Key | 默认只需**一个方舟 Key**，大脑和记忆共用。改用其他大脑模型时，再加一个对应厂商的 Key（例如 DeepSeek Key） |

- 向导根据网络检测给出推荐，用户可以自己改。安装后可以在管理页“切换方案”或“更换大脑模型”。
- **记忆服务为什么仍然需要方舟 Key：** OpenViking 需要 embedding 和 VLM 模型，DeepSeek 等纯对话模型提供不了。方舟是 OpenViking 的官方首选，兼容风险最低。
- **已验证模型列表：** 写在版本清单里，每个模型都要跑通家庭验收场景，包括工具调用准确率和首句延迟。向导默认只显示列表里的模型。“自定义模型”放在高级选项，并标明“体验不保证”，以此控制兼容成本。

## 4. Pi 的接入范围（分步骤做）

| 范围 | v1 | 理由 |
|---|---|---|
| **麦克（homeagent）跑在 Pi 上** | ✅ 支持 | 客厅语音只依赖 home-mcp、home-voice 频道和 `/ready`，没有用到 Codex 的专属能力 |
| **成员的个人微信助手跑在 Pi 上** | ❌ 暂不支持，个人助手继续用 Codex | 微信“逐条判断”（`family_review`）依赖 Codex 工作区，用来隐藏结算工具并注入判断字段。设计文档已写明：换成其他运行时，这项检查就不生效。这关系到家庭共享资料的正确性，P4 再用 Pi 的扩展钩子移植 |
| **免唤醒自动收录** | ⚠️ 麦克用 Pi 时暂停，管理页给出说明 | 现在的整理器只支持 Codex 和 agy，遇到不支持的运行时本来就会跳过。P4 补上 Pi 版整理器 |

> **已定边界**：国内版 v1 先聚焦跑通客厅语音（麦克使用 `Pi`），暂不开放个人微信助手挂载，避免多维护一条过渡链路；待 P4 将 `family_review` 逐条判断与自动收录整理器移植到 `Pi` 后，再统一开放国内版个人微信助手。

## 5. 关键决策与兼容红线

| 决策 | 理由 |
|---|---|
| DMG 安装助手加安装引擎 | 小白用图形界面，开发者和 CI 用命令行，两者共用一套逻辑 |
| 必须有 OpenViking，部署在本机 | 不维护“没有记忆”的分支，遵守 [AGENTS.md](../AGENTS.md) |
| 只保留两条主路径，并维护已验证模型列表 | 运行时只有 Codex 和 Pi 两种，模型选择有边界，兼容成本可控 |
| App 外壳长期不变 | 不签名时，避免每次升级都要重新放行，麦克风授权也不会失效 |
| agy 保留现有代码支持，但不出现在小白向导里 | 开发者自用，不进入小白的测试矩阵 |
| **现有架构与开发机运行链路零改动** | 安装器与向导只做外围引导编排；核心记忆边界、`home-mcp`、`home-voice`、现有 `Codex`/`agy` 逻辑及仓库开发模式（`.venv` + `scripts/service.sh`）原样保留 |

### 对现有架构与已有环境的兼容红线

1. **核心架构不变**：严格遵守 [design.md](design.md) 与 [AGENTS.md](../AGENTS.md)——OpenViking 仍是唯一记忆系统、SQLite 仅存业务状态、标准 `ovsa` 实例零魔改、`owner-notices` 微信投递与 `home-voice` 本地语音主链路不做结构性改动。
2. **新增 `Pi` 仅作并列分支**：在 [mcp_config.py](../src/home_agent/mcp_config.py) 与 [home_mcp_setup.py](../src/home_agent/home_mcp_setup.py) 中只并列增加 `runtime == "pi"`，不修改 `codex` / `agy` 的任何挂载格式、规则注入、`weixin_review` 逐条判断或 `auto_capture_codex` 逻辑；现有全部自动化测试（含[记忆回归测试](development.md#记忆回归测试)）必须原样通过。
3. **仓库开发模式与 DMG 模式解耦**：仅 DMG 小白安装使用 `~/.home-agent/app/current` 和 App 托管启动；现有 Git 仓库目录下的 `.venv`、`./scripts/service.sh`、[admin_service.py](../src/home_agent/admin_service.py) LaunchAgent 启动方式保持 100% 原样。
4. **已有环境保护**：检测到本机已存在 `homeagent`、`ovConfig`、`household.db` 或正在运行的 OpenViking 时，默认只读核对状态，绝不覆盖配置、不另启冲突服务、不迁移目录。

## 6. 整体架构

```mermaid
flowchart TB
    APP["Home Agent.app（启动器长期不变）<br/>向导 + 菜单栏常驻"] -->|JSON 进度| ENGINE["安装引擎 home-agent setup --json"]
    ENGINE --> MANIFEST["release-manifest.json<br/>依赖锁 / ovsa / OpenViking / 语音模型<br/>plans + 已验证模型列表"]
    ENGINE --> OV["OpenViking 本机服务"]
    ENGINE --> OVSA["ovsa"]
    ENGINE --> MIKE["homeagent + home-mcp"]
    ENGINE --> VOICE["语音服务与管理页"]
    MANIFEST --> PLAN{"所选方案"}
    PLAN -->|国际版| G1["Codex · ChatGPT 登录<br/>OpenViking · OpenAI"]
    PLAN -->|国内版| G2["Pi · 方舟或已验证模型<br/>OpenViking · volcengine"]
    G1 --> OVSA
    G2 --> OVSA
    G1 --> OV
    G2 --> OV
```

各部分的安装位置：

| 内容 | 位置 |
|---|---|
| 程序（仅 DMG 模式） | `~/.home-agent/app/<版本>/`，用 `current` 指向当前版本 |
| 家庭数据 | `~/.home-agent/` |
| OpenViking | 独立的 uv 环境，数据在 `~/.openviking/` |
| ovsa | `~/.ov-superagent/` |
| Pi 的模型配置 | `~/.pi/agent/` |

## 7. 完整安装流程

| 步骤 | 用户看到什么 | 后台做什么 |
|---|---|---|
| ⓪ 打开 | DMG 背景图提示三步：拖入、双击、在系统设置里点「仍要打开」 | 无 |
| ① 本机检查 | 一页检查结果 | 检查硬件和系统版本，测试能否访问 ChatGPT、OpenAI 和方舟 |
| ② 选方案 | 国际版和国内版两张卡片，标出推荐项 | 无 |
| ③ 记忆服务 Key | 国际版填 OpenAI Key，国内版填方舟 Key（含实名、开通模型、创建 Key 的图文教程）。填完显示“✅ 可用” | 实际调用 embedding 和 VLM。模型没开通时给出直达开通链接 |
| ④ 大脑 | 国际版：点「用 ChatGPT 登录」。国内版：默认沿用方舟 Key，也可以从已验证列表里换模型，比如选 DeepSeek 后粘贴 DeepSeek Key | 国际版写入 Codex 登录信息；国内版写入 Pi 的 provider、模型和 Key。最后实际发一次带工具调用的测试请求 |
| ⑤ 自动安装 | 进度清单，可以离开，失败项能单独重试 | 见 8B |
| ⑥ 麦克风与试音 | 系统授权弹窗、电平条、试听 | 确认授权已生效 |
| ⑦ 叫醒 | 说“麦克，几点了”，屏幕实时显示识别结果 | 验收本机快指令 |
| ⑧ 第一个问题 | 说“麦克，明天天气怎么样” | 端到端验收 |
| ⑨ 家庭成员 | 套用模板后修改 | 复用 `upsert-member` |
| ⑩ 完成 | “试试这几句”和可选扩展入口 | 运行全量 doctor，菜单栏常驻 |

## 8. 组成部分

### A. 版本清单与依赖锁

- 新增 `pyproject.toml` 和 `uv.lock`，固定 Python 3.11，依赖分组。
- 新增 `release-manifest.json`，记录：
  - home-agent、ovsa、openviking 的版本和 SHA，以及 ovsa 内置的 Pi 版本
  - 语音模型的哈希、管理页产物的哈希
  - 国内镜像地址
- `plans` 字段，每个方案包含：运行时、登录或 provider 模板、OpenViking 模板、连通性检测、Key 校验、控制台直达链接。
- **`validated_models`（已验证模型列表）**，每项包含：运行时、provider、精确的模型 ID、推荐推理档位、验收日期、测得的首句延迟。

### B. 安装引擎 `home-agent setup`

- 无需交互，可以重复执行，支持断点续装，输出 JSON 进度。
- 安装顺序：
  1. 安装 uv 和 Python
  2. 部署程序与依赖
  3. 部署管理页
  4. 部署 OpenViking（见 C）
  5. 安装 ovsa 并按方案配置运行时（见 D）
  6. 运行 `setup-mike --runtime codex|pi`
  7. 挂载 home-mcp
  8. 下载语音模型
  9. 安装常驻服务
  10. 运行 doctor
- 用 curl 下载，避免文件被系统打上隔离标记。默认走国内镜像，下载后校验哈希。
- 检测到已有安装时走“接管”分支：只核对、只补缺，不覆盖。

### C. OpenViking 本机托管

- 装在独立的 uv 环境里，随机生成 `root_api_key`，按方案模板写入 embedding 和 VLM 配置。文件权限 0600，只监听 127.0.0.1。
- 创建家庭账号，以及家庭专用用户 → 生成 homeagent 的 `ov.conf`。之后每个个人助手对应一个独立的个人用户，满足 `validate_family_config` 的要求。
- 切换方案时如果 embedding 维度变了，需要重建索引。这属于数据迁移，单独执行，先备份。

### D. ovsa 与运行时

- 下载锁定版本的官方 ovsa 安装包并校验 SHA，不自己重写安装逻辑。
- **Codex（国际版）**：通过 ovsa 自带的 Codex 走 ChatGPT 登录。
- **Pi（国内版）**：不让用户在终端里执行 `/login`。由引擎非交互地写入 Pi 的 provider、模型配置和 Key（具体方式待验证）。Key 文件权限 0600，不进仓库，不进日志。麦克的模型 ID 按 ovsa 对 Pi 的格式传给 `setup-mike`。

### E. Home Agent 代码改动（支持 Pi）

| 文件 | 改动 |
|---|---|
| [mcp_config.py](../src/home_agent/mcp_config.py) | `config_path` 增加 `pi` → `<workspace>/.pi/mcp.json`（JSON 格式，`mcpServers` 键，和 agy 的解析逻辑共用） |
| [home_mcp_setup.py](../src/home_agent/home_mcp_setup.py) | `MCP_RUNTIMES` 增加 `pi`。规则写入 `AGENTS.md`（需验证 Pi 是否读取）。增加 `pi:` 模型 ID 前缀的解析和校验，并处理 Pi 工作区的信任 |
| [auto_capture.py](../src/home_agent/auto_capture.py) | 运行时为 Pi 时明确跳过，管理页提示“当前运行时暂不支持自动收录”。另外，国际版现有的 `auto_capture_codex` 会生成一个精简的 `CODEX_HOME`，要确认登录信息有没有被正确带过去 |
| [weixin_review.py](../src/home_agent/weixin_review.py) 和 `mount` | 个人实例的运行时是 Pi 时，**拒绝挂载微信共享流程**，并说明原因。避免在没有逐条判断的情况下写入家庭共享资料 |
| 管理页「语音与播报 → 标准麦克实例」 | 显示 Pi 运行时和模型，支持在已验证列表中更换 |
| tests | 为 mount、setup-mike、mcp_config 增加 Pi 用例。跑[记忆回归测试](development.md#记忆回归测试)，确认 Pi 下的共享资料路径不受影响 |
| [design.md](design.md) | 在实例架构一节补充“支持的运行时及能力差异” |

### F. 安装助手 App（不签名）

- Swift 外壳加 WKWebView 向导，用 ad-hoc 签名。外壳长期不变，业务逻辑放在 `~/.home-agent/app/`。
- 菜单栏提供：状态灯、管理页、重启、检查更新、导出诊断包、卸载。
- 常驻语音服务仅在 DMG 安装模式下由 App 拉起，以便把麦克风授权记在 App 名下（待验证）；Git 仓库开发模式下原有的 `admin_service.py` 与 `scripts/service.sh` LaunchAgent 保持原样不改。
- 另提供“一行命令安装”作为备选。以后申请到 Developer ID 后，只需在发布流程里加签名。

### G. 统一命令与 doctor

- 统一命令：`home-agent setup / doctor / start / stop / status / logs / member / models / plan / brain / upgrade / backup / uninstall`。`brain` 用来查看和更换麦克的大脑模型。
- doctor 的 L1 检查**按当前运行时分别进行**：
  - Codex：ChatGPT 登录状态。
  - Pi：provider 连通、Key 有效、模型可调用、工具调用测试通过。
  - 两者共同：OpenViking 服务和身份、homeagent 是否就绪、home-mcp 是否挂载、所用模型是否在已验证列表内（不在就显示黄色提示）。
- 支持 `--json`，App 和管理页共用同一份结果。

### H. 升级、文档、CI

- **升级**：备份 → 下载新版到新目录 → 迁移 → 重新挂载 → 切换 → 重启 → doctor，失败自动回滚。如果当前模型已从已验证列表中下架，先提示用户更换模型。
- **文档**：
  - `getting-started.md`、`first-open.md`、`plan-choose.md`
  - `key-openai.md`、`key-volcengine.md`
  - `brain-models.md`：已验证模型列表、各厂商的 Key 怎么申请、自定义模型的风险
  - `troubleshooting.md`
  - 历史文档移到 `docs/archive/`
- **CI**：在 macOS arm64 runner 上跑单元测试、管理页构建，以及安装引擎冒烟测试（**Codex 和 Pi 两条路径**都用 mock）。真实 Key 只在本机手动验收和模型验收时使用。

## 9. 实施前要先验证的事（P0）

1. **ovsa 的非交互配置**：OpenViking 连接、Codex 的 ChatGPT 登录、Pi 的 provider 和 Key 能否不经交互写入；ovsa 能否让不同实例使用不同的 Pi 模型。
2. **ovsa 中 Pi 对 MCP 的支持**：Pi 是原生加载工作区里的 `.pi/mcp.json`，还是需要 `pi-mcp-adapter` 扩展；工作区信任怎么处理；Pi 是否读取工作区的 `AGENTS.md`。
3. **Pi 下的 home-voice 链路**：`interim` 过渡语、`/new` 静默重置、`/ready` 报告的运行时和模型、owner-notices 是否都正常。
4. **OpenViking 的管理接口和两个模板**：OpenAI 单 Key 和方舟 volcengine 单 Key 能否分别跑通。
5. **模型验收**（决定已验证列表的初始内容）：在 Pi 上用方舟豆包 Seed、DeepSeek 等候选模型跑家庭验收场景，包括天气、日程和清单、传话、共享资料、学校通知联动，记录工具调用准确率和首句延迟。
6. **未签名 App 的麦克风授权**：授权是否归属 App，升级后是否保留。

## 10. 已确认的收敛决策

1. **国内版个人微信节奏**：v1 国内版仅开放客厅麦克（`Pi`），暂不开放个人微信助手挂载；等 P4 把 `family_review` 逐条判断移植到 `Pi` 后再开放，保持主测试路径干净并严守共享记忆边界。
2. **国内版默认大脑模型**：默认预选**火山方舟豆包 Seed**（与本机 OpenViking 共用同一个方舟 Key，纯小白只需配置 1 个 Key），同时将 **DeepSeek** 列入首批已验证模型列表，供已有 DeepSeek Key 的用户直接切换（具体精确模型 ID 由 P0 实测验收锁定）。

## 11. 风险

- **模型差异**：不同模型的工具调用和口语风格差别很大，所以要靠已验证列表来控制。自定义模型出了问题，不算缺陷。
- **Pi 的版本跟着 ovsa 走**：Pi 的挂载格式和配置可能随 ovsa 升级而变化，由版本清单锁定，升级后重新挂载。
- **方舟的上手门槛**：需要实名认证，并逐个开通模型。向导会逐项检测，给出直达链接。
- **网络和费用**：国际版在第 ① 步检测不通时停下，引导改用国内版。向导和文档里给出大致的月费估算，并引导用户设置额度上限。
- **现有开发机环境**：“接管”分支要先在现有环境上 dry-run 验证。

## 12. 分阶段计划

| 阶段 | 内容 | 验收 |
|---|---|---|
| **P0 地基与验证**（约 1.5 周） | A、G（不含升级）、预构建管理页、第 9 节的 6 项验证 | `uv sync` 一次装好；doctor 的 L0 和 L1 全绿；已验证模型列表的初版确定 |
| **P1 安装引擎与 Pi 接入**（约 2.5 周） | B、C、D、E | 在干净 Mac 的新用户下，Codex 和 Pi 两条路径都能通过一条命令加 Key，在 30 分钟内问出天气；记忆回归测试全部通过 |
| **P2 安装助手 App**（约 2 周） | F 的向导部分、方案和模型选择页、DMG | 一位不懂技术的家人用国内版，只用鼠标完成安装并问出天气 |
| **P3 常驻与发布**（约 1 周） | F 的菜单栏、H，发布 v1.0 | 升级、回滚、卸载、诊断包、切换方案和换模型都实测通过 |
| **P4 扩展**（按需） | Pi 的逐条判断移植（开放国内版微信助手）、Pi 版自动收录、声纹、阵列、HA、补签名 | 各项单独验收 |
