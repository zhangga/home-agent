# 理想 i6 接入评估

2026-12-29 初评 · Home Agent `fd71886` · 对照[现有规划稿](plan-li-auto-car.md)和[项目设计](design.md#可选插件)。初评只检查了代码和公开资料。2026-12-30 补充了实车只读核验和前排空调评估。

**Home Assistant（HA）是可选插件，理想 i6 是插件下的第一项可选能力。** 已实现 [P0 插件管理、P1 HA 连接和托管、P2 理想 i6 只读查询](plugins.md)。除[模拟车辆回归测试](plugins.md#用真实集成和模拟车辆复验)外，已用隔离助手通过独立 HA [查询实车只读车况](plugins.md#实车只读核验)。P3 评估前排空调，P3.1 已接通[空调只读回读](plugins.md#p31-空调只读回读)，P3.2 已完成 [App 手动操作与实车观察](plugins.md#p32-app-手动操作与实车观察)。[P3.3 前排空调控制](plugins.md#p33-前排空调控制)已在模拟车辆验证，实车控制仍关闭。

[HA 官方 MCP](https://www.home-assistant.io/integrations/mcp_server/)可以选择工具集，设备控制范围可按已公开实体限制，管理员工具集则有更广的权限。推荐独立 `home_car` 的原因是它能按客厅和个人实例区分权限，统一处理车况时效、重复请求与车辆回执。沿用[标准实例挂载方式](../src/home_agent/home_mcp_setup.py#L147-L196)即可，无需改动语音识别和播放链路。

## P3 前排空调只读评估

**集成支持这辆 i6 对应的空调通道，当前配置仍只读。** 经车主允许，核对绑定车辆后，复用独立 HA 已有会话，通过 `ha-lixiang` v1.8.14 在一次查询中读取了三个信号。没有重新登录、续期、申请车控权限、唤醒车辆或下发指令。账号能否控车、车辆能否执行仍未验证。

| 核验项 | 证据与判断 |
|---|---|
| 平台 | `Vehicle.HU.Diag.Hpcm` 返回 `hmi_platform=6`。按[平台判据](https://github.com/C3H3-AI/ha-lixiang/blob/v1.8.14/custom_components/lixiang_auto/li_api.py#L1096-L1146)和[命令分流](https://github.com/C3H3-AI/ha-lixiang/blob/v1.8.14/custom_components/lixiang_auto/li_api.py#L3359-L3383)，前排空调走原有 HTTP 通道，启用 LiMesh 也不会改变该分支。只有值为 `1` 才适用 [8797 全部走 LiMesh 的规则](https://github.com/C3H3-AI/ha-lixiang/pull/178)。不能按车名推断平台或芯片型号。 |
| 回读 | `Vehicle.Cabin.AC.FOffStatus` 和 `Vehicle.Cabin.AC.SetTemp` 有各自的上报时间。2026-12-30 [P3.2 实测](plugins.md#p32-app-手动操作与实车观察)确认，经 App 手动开机、调温和关机后，变化信号均在数秒内上云、在 HA 180 秒轮询下 1 轮内（≤ 3 分钟）读到；但 `ac_on` 与 `battery_level` 均为变化触发上报，未变化时不刷新时间，且关机后 3 秒 `SetTemp` 会自动恢复为车内此前设定值并生成新时间。 |
| 评估时的独立 HA | P2 注册了 12 个传感器和 10 个二元传感器。没有前排 `climate` 实体，P2 轮询不含上述三个信号。P3.1 在原批次中只增加开关和设定温度。专用 HA 账号只读，`home_car` 只挂载 `car_status`。 |

**离线复验。** 用[固定版本的模拟测试](../tests/verify_ha_lixiang.py)验证分流、写入门禁和状态回读。按[测试环境说明](plugins.md#用真实集成和模拟车辆复验)准备好 Python 和源码后执行下面的命令。此模式不启动 HA，禁用网络，唤醒与发送端均由模拟对象替代。

```sh
"$sandbox/core/bin/python" -I -B tests/verify_ha_lixiang.py "$sandbox/ha-lixiang" --climate-offline
```

- [平台 6 的前排空调](https://github.com/C3H3-AI/ha-lixiang/blob/v1.8.14/custom_components/lixiang_auto/climate.py#L251-L345)可构造开、关和调温操作。关闭时单独设温只改变本地预设，开关状态未知时却可能触发开机。制冷和制热生成相同的开机请求，不承诺强制制冷或制热。
- 原有通道[默认先尝试唤醒](https://github.com/C3H3-AI/ha-lixiang/blob/v1.8.14/custom_components/lixiang_auto/li_api.py#L3308-L3383)，[认证失效时存在重试](https://github.com/C3H3-AI/ha-lixiang/blob/v1.8.14/custom_components/lixiang_auto/policy.py#L127-L132)。不能通过试调温验证权限，应用层不应追加重发。
- [HA 显示的目标温度](https://github.com/C3H3-AI/ha-lixiang/blob/v1.8.14/custom_components/lixiang_auto/climate.py#L199-L221)可能来自默认值或临时预估。P3.1 仅读取带车辆信号时间的传感器，实测三项时间不同，均为旧记录。真实控制需另行授权，逐项确认新上报的值与时间，缺少证据时返回“未确认”。

### P3.3 模拟验证的范围

开机、调温和关闭各使用一次专用 HA 服务，主程序没有新增后台任务。授权、参数、状态和车辆归属在助手与 HA 两端校验。模拟用例加载真实集成及 HA 的权限系统，使用原版通道选择逻辑，在底层替换云端发送函数。专用扩展跳过原版空调实体的主动唤醒、预设和乐观更新。开机带温度要同时确认两条独立的新上报。实车只读副本没有这个服务，不能直接用来控制。

当前改用标准 MCP 两步口头/文字确认（`car_climate` 生成短期 `confirmation_id` 并复述，等下一轮明确答复后再经 `confirm_car_climate` 提交，拒绝同轮提前确认与重放；兼容 `ovsa 0.6.0` 的客厅麦克和个人微信），手动追问结果。5 分钟观察窗口、10 分钟最多 6 次请求和 15% 电量下限是本地保护策略。[P3.2 实测](plugins.md#p32-app-手动操作与实车观察)已确认 180 秒轮询下 1 轮内（≤ 3 分钟）可读到变更，落在 5 分钟观察窗口内；同时也发现 `ac_on` 与 `battery_level` 按变化触发上报。助手端与 HA 扩展已据此修订前置时效上限（关闭 ≤ 30 天、调温 ≤ 2 小时、关机 ≤ 24 小时、电量 ≤ 7 天）和调温回读校验，同时保留 5 分钟提交后回读窗口。实车试点待车辆停稳后升级 HA 扩展并核实云端权限、24 小时会话稳定性与账号续期行为。下文的多步预设、后台持续回读和主动通知保留为后续规划。

## Home Assistant 插件如何管理

沿用[周边插件设计](roadmap.md#周边能力按需启用)，管理页只需提供一个「Home Assistant」入口。家庭共用一份连接配置，助手按需挂载各自可用的工具。车况查询无需额外的 Home Agent 常驻进程，但提供数据的 HA 实例需要运行。

```text
Home Agent
└─ Home Assistant 插件（默认关闭）
   ├─ 管理页 → 配置连接、检查状态、按实例授权
   ├─ 理想 i6 → 向获准的助手提供 home_car MCP
   └─ 共享 HA 客户端 → 已有或托管的 HA 实例
                       ├─ ha-lixiang → 理想云 → i6
                       └─ 其他集成 → 家电
```

[HA 官方区分集成与独立应用](https://www.home-assistant.io/docs/apps-and-integrations/)。`ha-lixiang` 是安装在 HA 内部的自定义集成，HA Container 也能加载。HACS 和手动复制是两种安装方式。Home Agent 的 HA 插件只负责连接、状态检查、能力开关和可选的部署管理，无需再封装一份理想登录协议或要求用户另装 HA 的 MCP Server。

| 模式 | 启用时 | 停用与升级 |
|---|---|---|
| 接入已有 HA，优先复用 | 由用户选定地址并授权。NAS、HA OS、用户自行维护的容器都按此模式处理。未发现目标实体时提示去 HA 完成集成配置。 | 停止本项目的请求、订阅和自动化。保留外部 HA、集成及其他家庭自动化。实例管理员负责安装、重启和升级。 |
| 项目托管 HA，仅在没有现成实例且明确选择时 | 项目在独立 [Compose 项目](https://docs.docker.com/compose/how-tos/project-name/)中启动一份专用容器，固定已验证的镜像版本，持久化 `/config`。引导用户在 HA 页面完成首次设置、安装集成与登录。 | 只有专用实例提供启停入口。先展示受影响的其他设备和自动化，明确停机时[预留 60 秒正常退出](https://www.home-assistant.io/installation/linux/#allow-time-for-a-clean-shutdown)，保留配置卷。[升级前备份](https://www.home-assistant.io/common-tasks/container/)，HA 与社区集成分别验证版本兼容性。 |

**首版验证顺序**

1. **先验证共享连接。** 默认关闭。不配 HA 时，主程序不探测端口、不启动容器、不增加设备表。启用后用 [HA REST 接口](https://contributors.home-assistant.io/core/internals/rest-api/)区分网络不可达、令牌无效和核心尚未就绪。`GET /api/` 验证接口可达与认证，`GET /api/core/state` 查运行状态。旧版缺少后者时再读 `/api/config` 的 `state`。连接失败不自动新建实例。
2. **再启用理想汽车。** 分别显示 HA 是否可用、目标车辆是否已配置、车况更新时间和当前助手可执行的动作。只读起步，车控权限单独开启。车辆配置、任务与审计由理想模块保管，家庭数据库保持原样。
3. **分别验证各层开关。** 关闭理想工具后，查车入口和对应任务停止，其他设备仍可用。断开 HA 插件后，所有依赖这个连接的 Home Agent 工具和任务都停用。若需停止理想云轮询，在 HA 中禁用对应配置条目并检查卸载结果。停止托管 HA 容器必须单独操作，即使最后一个 Home Agent 工具已关闭，HA 仍可能运行其他自动化。

首版将理想账号和集成设置留在 HA 管理页。HA 的[条目禁用命令](https://github.com/home-assistant/core/blob/2026.12.4/homeassistant/components/config/config_entries.py#L535-L575)需要管理员权限，失败时可能提示重启。[重启 HA 会中断运行中的自动化](https://www.home-assistant.io/common-tasks/general/restarting/)。麦克和车主的日常 MCP 工具均不提供集成管理、容器控制或通用服务调用。

## 接入前先决定账号能否交给社区集成

[理想汽车 App](https://apps.apple.com/cn/app/id1370245656) 支持远程控车。本次未找到面向个人开发者、允许 Mac 直接发起 i6 车控的官方 API 或 MCP 文档。试用社区方案前，车主需要了解两件事。

- **即使只查询车况，集成也会保存登录信息。** 密码登录流程把[手机号、密码和令牌](https://github.com/C3H3-AI/ha-lixiang/blob/v1.8.14/custom_components/lixiang_auto/config_flow.py#L173-L180)写入 [HA 配置条目](https://github.com/C3H3-AI/ha-lixiang/blob/v1.8.14/custom_components/lixiang_auto/config_flow.py#L727-L743)。上游说明[未获理想官方授权，存在服务条款风险](https://github.com/C3H3-AI/ha-lixiang/blob/v1.8.14/README.md#L12-L14)，[重登可能影响手机 App 会话](https://github.com/C3H3-AI/ha-lixiang/blob/v1.8.14/README.md#L362-L375)。若不能接受，停在模拟验证，实际操作继续使用官方 App。
- **控车还要单独授权。** [8797 平台](https://github.com/C3H3-AI/ha-lixiang/blob/v1.8.14/README.md#L59-L74)的车控依赖实验性 LiMesh。首次启用需要[凭据和 key，授权配置在 HA 本地未加密保存](https://github.com/C3H3-AI/ha-lixiang/blob/v1.8.14/docs/LIMESH.md#L7-L35)。本次核验的 i6 前排空调无需配置这项授权。建议只在车主控制的 HA 中配置，限制配置卷、日志和备份的读取权限。Home Agent 只使用专用 HA 访问令牌，返回给模型和写入审计的字段都应排除密码、令牌、VIN、位置及完整实体属性。

## 哪些功能值得做

本次以 [ha-lixiang v1.8.14](https://github.com/C3H3-AI/ha-lixiang/tree/v1.8.14) 为基线，提交为 `0b48021`。[组件通过云端轮询](https://github.com/C3H3-AI/ha-lixiang/blob/v1.8.14/custom_components/lixiang_auto/manifest.json#L19-L26)，断网或车辆休眠时只能给出上次可用的数据。

| 项目 | 核查结果 |
|---|---|
| 车况查询，优先做 | [VSS 车况查询与 LiMesh 控制相互独立](https://github.com/C3H3-AI/ha-lixiang/blob/v1.8.14/README.md#L39-L70)。先核对电量、[纯电续航及 CLTC/WLTC 口径](https://github.com/C3H3-AI/ha-lixiang/blob/v1.8.14/custom_components/lixiang_auto/signals.py#L1243-L1260)、充电、插枪、车内外温度。门锁和车窗只读。[门锁二元传感器的 on 表示未锁](https://github.com/C3H3-AI/ha-lixiang/blob/v1.8.14/custom_components/lixiang_auto/binary_sensor.py#L194-L210)。缺失、过期或无法确认时间时，不回答“已全部锁好”。 |
| 空调 | [实体声明 16–30 ℃、步长 1 ℃](https://github.com/C3H3-AI/ha-lixiang/blob/v1.8.14/custom_components/lixiang_auto/climate.py#L50-L60)。[上游 8797 实车验证](https://github.com/C3H3-AI/ha-lixiang/pull/178)涵盖开关、调温。[开机参数随平台变化](https://github.com/C3H3-AI/ha-lixiang/blob/v1.8.14/custom_components/lixiang_auto/climate.py#L312-L336)，本车见 [P3 评估](#p3-前排空调只读评估)。 |
| 座椅和方向盘 | [新款 i6 有方向盘三档实测](https://github.com/C3H3-AI/ha-lixiang/pull/181)，[8797 要求 OTA ≥ 9.2.0](https://github.com/C3H3-AI/ha-lixiang/blob/v1.8.14/custom_components/lixiang_auto/wheel_heat.py#L13-L26)。核实本车[座椅及方向盘实体](https://github.com/C3H3-AI/ha-lixiang/blob/v1.8.14/custom_components/lixiang_auto/fan.py#L219-L243)。方向盘开关、快冷、快热和除霜的 [unique_id](https://github.com/C3H3-AI/ha-lixiang/blob/v1.8.14/custom_components/lixiang_auto/switch.py#L395) 使用 `_sw_*`，按 `_switch_*` 会漏配。 |
| 执行确认 | [离线](https://github.com/C3H3-AI/ha-lixiang/blob/v1.8.14/custom_components/lixiang_auto/coordinator.py#L755-L765)或[轮询失败](https://github.com/C3H3-AI/ha-lixiang/blob/v1.8.14/custom_components/lixiang_auto/coordinator.py#L1056-L1065)可能保留旧值。[目标温度](https://github.com/C3H3-AI/ha-lixiang/blob/v1.8.14/custom_components/lixiang_auto/climate.py#L199-L221)可先显示请求值长达 150 秒。120 秒内不能仅凭界面判成功。按字段核对[车辆上报时间](https://github.com/C3H3-AI/ha-lixiang/blob/v1.8.14/custom_components/lixiang_auto/sensor.py#L830-L840)和目标值，[开关回读](https://github.com/C3H3-AI/ha-lixiang/blob/v1.8.14/custom_components/lixiang_auto/climate.py#L371-L397)不能证明调温成功。无新证据则报“未确认”，不重发。 |

**一个容易误判的例子**　“把车里调到 22 度”包含开机和设温两个结果。上游将 [`ac_on` 留在组件内部，`ac_set_temp` 才有独立传感器](https://github.com/C3H3-AI/ha-lixiang/blob/v1.8.14/custom_components/lixiang_auto/signals.py#L205-L224)。如果只能读到 22 ℃ 的新设定值，就答“设定温度已更新为 22 度，空调是否启动还没确认”。不要把设温当成车内已达到 22 ℃。规划中 180–300 秒轮询、5 分钟限刷和 120 秒确认期限也无法保证每次得到新数据。

极速制冷、制热和除霜需分别验证。[理想前部空调手册](https://manuals.lixiang.com/zh-cn/W042025MAX/20260730172103/topic-2025-2439BAF1-004.html)说明调温会退出极速模式。先不组合成“极速制热到 24 度并除霜”。车门上锁或解锁、车窗升降、尾门、车辆启动、定位和拍照不纳入首版。

## 现有规划需要调整的四处

1. **只读模式从两端落实。** 集成[默认允许控制](https://github.com/C3H3-AI/ha-lixiang/blob/v1.8.14/custom_components/lixiang_auto/config_flow.py#L1121-L1130)，[配置读取异常时可能放行](https://github.com/C3H3-AI/ha-lixiang/blob/v1.8.14/custom_components/lixiang_auto/gate.py#L44-L63)。先关闭 HA 的 `enable_control`，本地也默认禁写。独立挂载 `home_car`，只提供 `car_status`，在 [`tools/call`](../src/home_agent/home_mcp.py#L877-L900) 也强制校验。按车辆、域和实体标识分开绑定读写清单，映射不唯一时拒绝操作。不给模型任意 HA 服务调用、刷新或唤醒权限。
2. **客厅先只读，访客模式停用查车。** [未知声纹默认标记为成人](../src/home_agent/standard_wake.py#L524-L530)，[客厅请求共用 room 身份](../src/home_agent/home_voice_connector.py#L927-L944)，家人还可接力追问。90 秒内最近的说话人不能代表这次发令者。写操作仅给可验证来源的车主个人实例，绑定关系独立于[可修改的成员档案](../src/home_agent/home_mcp.py#L599-L613)。来源不明或电量数据过期时拒绝开启，不提供模型可自行传入的 `force`。
3. **受理与执行分开。** [语音服务](../src/home_agent/asr_pipeline.py#L361-L366)和 [MCP 进程](../src/home_agent/home_mcp.py#L984-L992)都能启动家庭调度器。多步预设每步最多等 15 秒，整次调用就可能超过 15 秒。建议启用异步控制时由车控插件独立启动一个后台进程，供所有获准实例共用。MCP 确认后台可用后，将请求写入插件数据库并回“已受理”。后台按车串行执行、去重和回读。执行前复核插件开关、权限与状态。超时或重启后若不确定是否已发，只查结果，不重发。错过时间的预热任务跳过。
4. **车主私信单独投递。** [家庭传话历史](../src/home_agent/home_store.py#L1243-L1247)未按收件人过滤。即使关闭音箱兜底，其他实例仍能[查询传话正文](../src/home_agent/home_mcp.py#L626-L629)。车况和巡检结果应走绑定车主的 [owner-notices](../src/home_agent/home_delivery.py#L34-L68)，不进共享传话历史。

## 验证顺序与工作量

| 阶段 | 通过条件 | 粗估投入 |
|---|---|---|
| 环境和账号 | 选定已有或专用的 HA，确认接受上述账号风险后，先关闭理想集成写入。对照官方 App 验证同一辆车的字段和时间，覆盖在线、休眠和断网。观察手机会话和休眠至少 24 小时。 | HA 环境可用后约半天，观察另计 |
| 只读接入 | 新增最小 HA 客户端、实体映射和 `car_status`。用假 HA 验证旧值、缺字段、多车、访客及直接调用写工具均按预期处理，再接客厅和车主微信。 | 1.5–2 个开发日 |
| 空调试点 | 按实际平台选择通道。[LiMesh 授权检查](https://github.com/C3H3-AI/ha-lixiang/blob/v1.8.14/docs/LIMESH.md#L22-L24)不能证明原有 HTTP 通道的控制权限。取得单独授权后，车主在场、车辆停稳时逐项验证开机、调温和关闭，对照 App 或车机记录真实变化。测试超时不重发，旧值不报成功。未通过的动作继续禁用。 | 另计 2–3 个开发日，授权等待另计 |
| 后续扩展 | 按实车支持的座位及档位逐项放开。晚间巡检可独立于车控上线。定时暖车等到回读、进程重启和错过时间的处理都验证后再做。 | 据实车结果重估 |

上述估算从可用的 HA 实例起算，不含托管容器的安装、启停、备份、升级和管理页开发。

**评估阶段验证范围（开发前）**　Apple Silicon Mac 已有 Python 3.11 和 Docker Desktop。当前工作树缺少[启动脚本要求的 `.venv`](../scripts/home-mcp.sh#L3-L5)。在隔离临时副本中，`test_home_mcp` 和 `test_home_mcp_setup` 合计 21 项通过，仅覆盖既有基础能力。规划稿示例通过 `docker compose config`，当前 `desktop-linux` 套接字不可用，未检测到 OrbStack，也没有启动 HA。HA 官方提供 [macOS 虚拟机安装方式](https://www.home-assistant.io/installation/macos/)，[容器指南要求 Docker Engine](https://www.home-assistant.io/installation/linux/)，明确排除 Docker Desktop。[OrbStack 提供 Docker Engine 与 Compose](https://docs.orbstack.dev/docker/)，规划中的组合、1 GB 限额和整机内存余量仍待实测。

## ha-lixiang 的运行与停用

- **运行位置。** v1.8.14 由运行中的 HA 实例加载，可以复用已有实例。[上游支持 HACS 或手动安装](https://github.com/C3H3-AI/ha-lixiang/blob/v1.8.14/README.md#L141-L160)，未提供独立车控服务。
- **后台请求。** 即使没人问车况，HA 的[数据协调器](https://github.com/C3H3-AI/ha-lixiang/blob/v1.8.14/custom_components/lixiang_auto/coordinator.py#L188-L207)也会在有实体监听时轮询。登录条件满足时，[通知另启定时器](https://github.com/C3H3-AI/ha-lixiang/blob/v1.8.14/custom_components/lixiang_auto/notify.py#L103-L111)，调低车况刷新频率不会同步降低通知频率。
- **停用范围。** 停用 `home_car` MCP 只切断对应助手的调用入口。关闭 `enable_control` 只限制受保护的写操作。要停止该车后台轮询，在 HA 禁用对应的理想配置条目，确认[卸载实体并停止通知轮询](https://github.com/C3H3-AI/ha-lixiang/blob/v1.8.14/custom_components/lixiang_auto/__init__.py#L1680-L1699)成功。其他设备可继续使用同一 HA 实例。
