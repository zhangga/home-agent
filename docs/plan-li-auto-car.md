# 理想 i6 车控与 Home Assistant 通用底座接入实施方案（规划稿）

> **文档定位**：本方案为 Home Agent 智能家居与车家联动的第一优先级实施蓝图，供在 Mac 端正式开工前核对与按里程碑推进。正式上线后，需将已生效的架构边界与验收条件同步回 [design.md](design.md)。
>
> **核心原则**：延续 [design.md](design.md) 的「体验优先、标准 MCP 即插即用、零侵入现有语音链路、零魔改 SuperAgent」。**只开放舒适类控车（空调、座椅加热/通风、方向盘加热），解锁、车窗、尾门等安全敏感动作第一版不暴露给模型。**

---

## 1. 已确认的决策

| 决策项 | 结论 |
|---|---|
| 实施优先级 | **第一优先级**（先于华为智慧屏及其他家电）；目前先完成规划落盘，待条件具备后在 Mac 端启动实测与开发 |
| Home Assistant 部署 | **Mac + OrbStack** 运行官方 Home Assistant Container（限制内存 1 GB，数据卷放在 `~/.home-agent/ha`，不进 Git）；未来如需接入大量本地 Zigbee/Matter 设备，可整包迁移至 NAS 或树莓派/小主机 HA OS，Home Agent 侧只需修改 HA 地址 |
| 车辆接入通道 | Home Assistant + 开源社区集成 [`C3H3-AI/ha-lixiang`](https://github.com/C3H3-AI/ha-lixiang)（MIT）；本仓库不自研、不内置任何车企私有逆向协议 |
| 理想账号 | 直接使用**当前登录的理想账号**登录 HA；主动提醒（晚间巡检、定时暖车结果）推送至对应车主成员的微信实例 |
| 控制白名单 | **空调（开关、目标温度、模式、快速制热/制冷、除霜）、座椅加热、座椅通风、方向盘加热**，以及一键预设（暖车 / 降温 / 全关） |
| 明确不开放的控制 | 车门解锁/上锁、车窗升降、前备箱/尾门、寻车鸣笛、哨兵开关、远程启动（均不进入实体白名单与 MCP 工具列表） |
| 底座通用化 | 将 HA REST/WebSocket 客户端抽离为通用 `ha/` 底座，方便后续零重写接入同家庭的小米路由器、格力空调等设备 |

---

## 2. 架构设计（对现有框架最小侵入）

```mermaid
flowchart LR
    subgraph AG["标准 SuperAgent 实例（ovsa 管理）"]
        M["麦克 · homeagent"]
        P["家长个人实例"]
    end

    M <--> CMCP["home_car MCP（独立 stdio 服务）"]
    P <--> CMCP
    M <--> HM["home-mcp（家庭事实，零侵入）"]

    subgraph CORE["Home Agent 本机扩展模块"]
        CAR["car/ 车控业务<br/>语义动作 · 白名单 · 保护 · 审计"]
        HA_SDK["ha/ 通用 HA 底座<br/>REST · 实体发现 · 健康检查"]
        DISP["HouseholdDispatcher<br/>（复用现有调度与 relays）"]
    end

    CMCP --> CAR
    DISP -. "可选钩子（每 5s 至多一次）" .-> CAR
    CAR --> HA_SDK
    CAR <--> DB[("household.db<br/>新增 car_commands / car_schedules")]
    DISP -- "客厅播报 / 微信 owner-notices" --> OUT["客厅音箱 / 微信 Bot"]

    HA_SDK -- "127.0.0.1 REST + 长期令牌" --> HA["Home Assistant Container<br/>（Mac + OrbStack）"]
    HA -- "ha-lixiang 集成" --> CAR_HW["理想 i6"]
    HA -. "后续复用" .-> OTHER["小米路由器 / 格力空调 / 海尔冰箱"]

    classDef new fill:#fff4e5,stroke:#c27803,color:#4a2b00
    class CMCP,CAR,HA_SDK,HA new
```

### 为什么这样分层

1. **车控阶段不引入额外的常驻 `DeviceHub` 进程**：HA 本身已持有车辆连接与状态缓存。`home_car` MCP 与调度器仅对 HA 做无状态 HTTP 请求；跨进程协调（定时任务领取、指令回读确认、手动刷新限流）复用现有 `household.db` 的 SQLite WAL 原子领取模式（与 `claim_due_schedules`、`claim_ready_relays` 一致）。
2. **`home_car` 与 `home-mcp` 解耦**：独立挂载给麦克与家长个人实例；儿童成员实例不挂载。即使 HA 停机或车辆离线，家庭记忆、课表、传话与核心语音链路完全不受影响。
3. **不直接把 Home Assistant 自带 MCP 挂给麦克**：HA 原始 MCP 会暴露全部实体与高危动作（如门锁、车窗）。我们只暴露严格白名单约束的语义工具。
4. **对现有语音链路几乎零改动**：不侵入唤醒、ASR、追问判断、TTS 与无线播报主路径；仅在每轮提问时把当前说话人角色轻量化写入 `household_state`（用于客厅拦截儿童声纹控车），只读模式下甚至无需该改动。

---

## 3. 上游 `ha-lixiang` 能力与 i6 平台前置条件

基于 `C3H3-AI/ha-lixiang`（v1.8.4+）源码与变更记录核实的关键事实：

| 项目 | 核实情况 | 对本方案的影响 |
|---|---|---|
| **只读车况** | 新平台走 VSS 信号服务（近 200 个信号：电量、续航、充电、门锁、四门四窗、车内外温度、空调/座椅状态、位置等），无需 LiMesh；默认每 60 秒轮询，车辆休眠时自动跳过 | HA 轮询间隔建议调至 **180–300 秒**；M1 只读能力无前置阻塞 |
| **i6（8797 平台）控车通道** | 8797 平台（`hmi_platform == "1"`）的传统 HTTP `cmd/send` 通道对车控一律返回错误码 `2001`；需在 HA 集成选项中将车控方式切换为实验性的 **LiMesh** 通道并完成授权配置 | **M0 阶段需由用户在 HA 侧确认 LiMesh 是否可用**；若暂不具备条件，自动走第 7 节「只读降级路径」 |
| **空调实体** | `climate` 实体（唯一 ID 后缀 `_climate_front`），模式支持 `off` / `cool` / `heat` / `auto`，温度 16–30 ℃，步长 0.5 | 通过 HA `climate.set_hvac_mode` 与 `climate.set_temperature` 控制 |
| **快速制热/制冷/除霜** | `switch` 实体，唯一 ID 后缀 `_switch_ac_heat_fast`、`_switch_ac_cool_fast`、`_switch_ac_defrost` | 通过 `switch.turn_on` / `switch.turn_off` 控制 |
| **座椅加热与通风** | `fan` 实体，三档 `low` / `medium` / `high`，按车型能力表自动创建（主驾 `seat_fl_heat` / `seat_fl_vent`、副驾 `seat_fr_heat` / `seat_fr_vent`、二排 `seat_sl_*` / `seat_sm_heat` / `seat_sr_*`；i6 无三排不会创建） | 通过 `fan.set_preset_mode` 与 `fan.turn_off` 控制；加热与通风互斥（同一座位开加热时先校验或按车端行为回读） |
| **方向盘加热** | 支持分档车型为 `fan` 实体（`_fan_wheel_heat`，三档 `low` / `medium` / `high`），不支持分档车型为 `switch` 实体（`_switch_wheel_heat`） | 实体发现阶段按实际域自动适配 |
| **全局只读门禁** | 集成选项内置 `enable_control` 开关，关闭时拒绝全部写操作 | 可作为紧急熔断开关，随时在 HA 网页一键切只读 |
| **回执特性** | LiMesh 在网络波动或车辆处于「预约充电未起充」状态时可能无明确回执，且集成不会自动重发 | **本方案必须做异步状态回读确认，且绝不自动重发指令** |
| **车辆通知事件** | 集成会把充电完成、低电量告警等车辆通知以 HA 事件 `lixiang_auto_notification` 抛出 | M4 可低成本订阅转发至车主微信 |

> **关键设计**：实体映射通过 HA WebSocket `config/entity_registry/list` 读取 `platform == "lixiang_auto"` 的 `unique_id` 后缀自动完成，不依赖用户在 HA 界面中可随意修改的 `entity_id`。

---

## 4. 功能清单与 MCP 工具契约（`home_car`）

### 4.1 家人自然语言交互场景

| 场景 | 示例说法 | 预期行为 |
|---|---|---|
| **车况查询（C1）** | “车还有多少电”“能跑多远”“车锁了吗”“窗户都关了吗”“充上电了吗，还要多久” | 调用 `car_status`，口播带数据新鲜度（如“4 分钟前的数据，还有 63%，表显续航约 380 公里”） |
| **空调控制（C2）** | “把车里空调打开调到 22 度”“车里快速制冷”“开一下前挡除霜”“关掉车里空调” | 调用 `car_climate`，先即时答复已提交，后台回读确认后回报结果 |
| **座椅加热/通风（C3）** | “开主驾座椅加热，中档”“前排座椅通风开高档”“后排座椅加热都关了” | 调用 `car_seat(mode="heat" \| "vent", seats=..., level=...)` |
| **方向盘加热（C4）** | “方向盘加热打开”“方向盘加热调低档 / 关掉” | 调用 `car_wheel_heat` |
| **一键预设（C5）** | “**帮我把车热一下**”“**车里降降温**”“车里空调和加热全关了” | 调用 `car_preset("warm_up" \| "cool_down" \| "off")` |
| **定时预热/降温（C6）** | “明早 7:45 帮我热车”“工作日每天 7:40 热车”“取消明早热车” | 调用 `schedule_car_action` / `list_car_schedules` / `cancel_car_schedule` |
| **晚间巡检（C7）** | 每天 21:30 自动检查 | 仅在**未锁车 / 有车窗未关 / 电量低于 20% 且未插枪**时推车主微信；正常不打扰；**只提醒不远程操作** |
| **晨报融合（C8）** | 早上客厅晨报 | 仅在需要时追加一句：低电量（< 25%）提醒充电；车外低温（≤ 3 ℃）或高温（≥ 32 ℃）且当日未设定时任务时询问是否提前开空调 |

### 4.2 MCP 工具定义

| 工具名 | 参数 | 说明 |
|---|---|---|
| `car_status` | `fields?`、`refresh?`、`include_location?` | 返回标准化 JSON：电量、续航、充电状态/剩余时长、插枪、门锁、四门四窗、车内外温度、空调模式与目标温度、各座位加热/通风档位、方向盘加热档位、`data_age_s`。`refresh=true` 跨进程限流（5 分钟最多 1 次）。`include_location=true` 仅返回“在家附近 / 离家约 x 公里”，不暴露经纬度 |
| `car_climate` | `action`（`on`/`off`）、`temperature?`（16–30）、`mode?`（`auto`/`heat`/`cool`）、`boost?`（`heat_fast`/`cool_fast`）、`defrost?`（bool）、`force?`（bool） | 温度越界自动钳制到 `[16, 30]` |
| `car_seat` | `mode`（`heat`/`vent`）、`seats`（`driver`/`passenger`/`rear_left`/`rear_middle`/`rear_right`/`front`/`rear`/`all`）、`level`（`off`/`low`/`medium`/`high`）、`force?` | 车型不存在或不支持该功能的座位自动跳过并在回执中说明 |
| `car_wheel_heat` | `level`（`off`/`low`/`medium`/`high`）、`force?` | 仅支持开关的车型中 `low`/`medium`/`high` 统一映射为开启 |
| `car_preset` | `name`（`warm_up`/`cool_down`/`off`）、`force?` | 按 `car.json` 预设组合顺序下发，单步间隔 1.5 秒 |
| `car_command_status` | `command_id?` | 查询最近指令与异步回读确认状态 |
| `schedule_car_action` | `time`（`HH:MM`）、`date?`、`recurrence?`（`none`/`daily`/`weekdays`/`weekends`/`weekly`）、`preset?` 或具体动作、`title?` | 写入 `car_schedules`，由调度器准点触发 |
| `list_car_schedules` / `cancel_car_schedule` | `schedule_id?` | 查看或取消定时任务 |

> 当配置为**只读模式**（`control_enabled: false`）时，`tools/list` 仅暴露 `car_status`（或控制类工具直接返回只读说明），模型不会误调用写接口。

### 4.3 默认预设（`~/.home-agent/car.json` 可配置）

```json
{
  "presets": {
    "warm_up": {
      "climate": {"mode": "heat", "temperature": 24},
      "seat_heat": {"driver": "medium"},
      "wheel_heat": "medium",
      "defrost_if_outside_below_c": 2
    },
    "cool_down": {
      "climate": {"mode": "cool", "temperature": 22},
      "seat_vent": {"driver": "medium"}
    },
    "off": {
      "climate": "off",
      "seat_heat": {"all": "off"},
      "seat_vent": {"all": "off"},
      "wheel_heat": "off"
    }
  },
  "control_enabled": true,
  "low_soc_guard_pct": 15,
  "patrol_enabled": true,
  "patrol_time": "21:30",
  "patrol_low_soc_pct": 20,
  "owner_member_ids": ["dad"]
}
```

### 4.4 指令下发与异步回读确认流程

```mermaid
sequenceDiagram
    participant U as 家人
    participant M as 麦克 / 个人实例
    participant C as home_car MCP
    participant H as HA + ha-lixiang
    participant D as HouseholdDispatcher
    participant R as 客厅音箱 / 微信

    U->>M: 帮我把车热一下
    M->>C: car_preset("warm_up")
    C->>C: 权限检查 · 低电量保护 · 10分钟限频
    C->>H: 读取当前快照（before_json）
    C->>H: 依次下发：空调 → 座椅 → 方向盘（单步超时 15s）
    C-->>M: 已提交（编号 c42），稍后回读确认
    M-->>U: 好，已经让车开始加热了，开好我告诉你
    Note over D: 30s 后原子领取 c42
    D->>H: 查 HA 状态；未翻转则按需 refresh（最晚至 120s）
    alt 目标状态已翻转
        D->>R: 车里空调开好了：车内 3℃ → 目标 24℃，主驾座椅与方向盘中档已开
    else 超时 / 失败 / 状态未变
        D->>R: 没确认车里空调开成，建议在理想 App 里看一下
    end
```

- **回报路由**：客厅语音发起 → 回报客厅音箱（若处于夜间免打扰或访客模式，自动转车主微信）；个人微信发起 → 回报发起人微信；定时任务 → 回报车主微信。全部走现有 `store.create_relay(...)`。
- **单次工具调用耗时**：严格控制在 15 秒内（小于 Codex MCP 默认 30 秒超时），绝不在工具调用里干等 2 分钟。
- **绝不自动重发**：HA 返回不确定错误时仍进入回读，最终以车辆真实状态为准。

### 4.5 权限与安全保护

| 保护层 | 规则 |
|---|---|
| **白名单隔离** | 代码与映射表只认识空调、除霜、座椅加热/通风、方向盘加热与只读状态；门锁/车窗/尾门等实体在发现阶段即被丢弃 |
| **访客模式** | 开启访客模式时，客厅入口的所有车控工具（含只读）均拒绝；家长个人微信入口不受影响 |
| **儿童声纹拦截** | 语音服务每轮将说话人写入 `household_state` 的 `voice.last_speaker = {id, role, at}`；90 秒内且角色为 `child` 时拒绝控制、允许查询电量/续航；未识别出声纹时照常放行（遵循“声纹不做门禁”） |
| **低电量保护** | 未插枪充电且电量 `< 15%` 时拒绝开空调/加热/通风并告知原因；家人明确确认后模型可传 `force=true` 覆盖 |
| **频率限制** | 全家全部写操作 10 分钟内最多 6 条（跨进程基于 `car_commands` 计数），防止模型循环误调 |
| **操作审计** | 每次写操作记录发起人、入口、动作、执行前快照、确认结果至 `car_commands`，管理页可查 |

---

## 5. 代码改动与新增清单

### 5.1 新增文件

| 文件 | 职责 |
|---|---|
| `src/home_agent/ha/__init__.py` | 通用 Home Assistant 底座导出 |
| `src/home_agent/ha/config.py` | 读写 `~/.home-agent/ha.json`（权限 `0600`，不进 Git）：`base_url`、`token`、超时与轮询参数 |
| `src/home_agent/ha/client.py` | 极简 HA REST 客户端（标准库 `urllib`，零新增第三方依赖）：`get_state`、`get_states`、`call_service`、`check_health` |
| `src/home_agent/ha/registry.py` | 基于已有 `websockets` 依赖的 HA WebSocket 一次性查询 `config/entity_registry/list`，供车控及后续家电自动发现实体 |
| `src/home_agent/car/__init__.py` | 车控模块入口 |
| `src/home_agent/car/config.py` | 读写 `~/.home-agent/car.json`（实体映射、预设、开关、巡检与车主配置） |
| `src/home_agent/car/discovery.py` | 筛出 `platform == "lixiang_auto"` 实体，按 `unique_id` 后缀生成白名单映射，自动剔除门锁/车窗/尾门等写实体 |
| `src/home_agent/car/vehicle.py` | 语义车控：`snapshot()`、`climate()`、`seat()`、`wheel_heat()`、`preset()` |
| `src/home_agent/car/policy.py` | 访客模式、儿童声纹、低电量、10 分钟限频四项守卫 |
| `src/home_agent/car/dispatch.py` | `CarDispatcher.tick()`：领取到期 `car_schedules`、待确认 `car_commands`、每日晚间巡检（内部节流，每 5 秒最多执行一次） |
| `src/home_agent/car_mcp.py` | `home_car` 标准 stdio MCP 服务 |
| `src/home_agent/car_setup.py` | CLI：`connect`（校验 HA URL 与从 stdin 读入的长期令牌）、`discover`（自动发现实体）、`probe`（打印当前车况）、`try`（手动单步测试，支持 `--dry-run`）、`mount <实例>` |
| `scripts/home-car-mcp.sh` | MCP 启动脚本（参照 [home-mcp.sh](../scripts/home-mcp.sh)） |
| `deploy/home-assistant/compose.yaml` | Mac + OrbStack 官方 HA Container 编排文件（见 6.1） |
| `web/src/car-panel.tsx` | 本机管理页「车辆」卡片（状态、预设、只读开关、最近审计记录） |
| `docs/car.md` | 面向用户的部署、配置、语音示例与排障手册（实现完成后交付） |
| `tests/test_ha_client.py`、`tests/test_car_*.py` | 完整单元测试（见 5.4） |

### 5.2 修改的现有文件（全部保持向后兼容）

| 文件 | 改动说明 |
|---|---|
| [src/home_agent/home_mcp.py](../src/home_agent/home_mcp.py) | 将 `handle_rpc_message` / `serve_stdio` 参数化（传入 `tools`、`server_name`、`server_version`），供 `car_mcp.py` 复用；已有工具行为不变 |
| [src/home_agent/home_store.py](../src/home_agent/home_store.py) | `_SCHEMA` 新增 `car_commands`、`car_schedules` 两张表；新增原子领取方法 `claim_due_car_schedules`、`claim_pending_car_confirmations`、`claim_car_patrol` 及刷新限流辅助；可选在 `get_morning_briefing` 数据中附带车辆提醒片段 |
| [src/home_agent/home_delivery.py](../src/home_agent/home_delivery.py) | `HouseholdDispatcher` 增加可选 `car_dispatcher` 参数，在 `tick()` 末尾调用；未配置车辆时零开销跳过 |
| [src/home_agent/home_mcp_setup.py](../src/home_agent/home_mcp_setup.py) | 支持把 `home_car` 写入 `agy`（`mcp_config.json`）与 `codex`（`config.toml` 的 `[mcp_servers.home_car]`），并为麦克与家长规则补充车控使用指引 |
| [src/home_agent/standard_wake.py](../src/home_agent/standard_wake.py) | 每轮提问时把当前说话人写入 `household_state` 的 `voice.last_speaker`（几行代码，异常静默） |
| [src/home_agent/admin_web.py](../src/home_agent/admin_web.py) | 新增 `/api/car/status`、`/api/car/commands`、`/api/car/settings`、`/api/car/refresh` |
| [docs/design.md](design.md)、[README.md](../README.md) | 验收通过后同步架构与使用说明 |

### 5.3 数据库新增表（`~/.home-agent/household.db`）

```sql
CREATE TABLE IF NOT EXISTS car_commands (
    id TEXT PRIMARY KEY,               -- 如 c20261229-xxxx
    action TEXT NOT NULL,              -- climate / seat / wheel_heat / preset
    params_json TEXT NOT NULL,
    requested_by TEXT NOT NULL,        -- member_id 或 family
    requested_name TEXT NOT NULL,
    source TEXT NOT NULL,              -- voice / weixin / schedule
    status TEXT NOT NULL,              -- submitted / confirming / confirmed / failed / unknown
    before_json TEXT NOT NULL DEFAULT '{}',
    detail TEXT NOT NULL DEFAULT '',
    notify_channel TEXT NOT NULL,      -- room / weixin
    notify_member_id TEXT,
    confirm_after TEXT NOT NULL,
    deadline TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS car_schedules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    action_json TEXT NOT NULL,         -- {"preset": "warm_up"} 或具体动作
    run_time TEXT NOT NULL,            -- HH:MM
    run_date TEXT,                     -- 一次性任务 YYYY-MM-DD
    recurrence TEXT NOT NULL DEFAULT 'none',
    next_run_at TEXT,
    status TEXT NOT NULL DEFAULT 'active',
    created_by TEXT NOT NULL,
    notify_member_id TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_car_commands_status ON car_commands(status, confirm_after);
CREATE INDEX IF NOT EXISTS idx_car_schedules_run ON car_schedules(status, next_run_at);
```

### 5.4 自动化测试覆盖

- `test_ha_client.py`：本地线程起假 HTTP 服务验证鉴权头、超时、4xx/5xx 归类、服务调用。
- `test_car_discovery.py`：构造 `ha-lixiang` 实体注册表（两排座椅、方向盘分档 `fan` vs 开关 `switch`、含锁/车窗/尾门实体），断言映射准确且高危实体完全被排除。
- `test_car_vehicle.py`：温度边界截断、座位别名展开（`front`/`rear`/`all`）、加热与通风参数、预设分步下发。
- `test_car_policy.py`：访客模式、儿童 90 秒拦截（超时放行、匿名放行）、低电量与 `force=true`、10 分钟 6 次限频。
- `test_car_dispatch.py`：时间注入验证回读确认状态机（翻转→`confirmed`、超时→`unknown`、绝不重发）；双 store 实例并发领取同一条定时任务仅执行一次；每日巡检仅推一次。
- `test_car_mcp.py`：JSON-RPC 端到端验证 `tools/list` 不含门锁/车窗工具、只读模式隐藏控制工具、结果含数据新鲜度；回归 [test_home_mcp.py](../tests/test_home_mcp.py) 全绿。

---

## 6. 到 Mac 上开工时的 M0 验证清单

正式写代码前，先在 Mac 上花约 1 小时完成 M0 环境摸底：

### 6.1 部署 Home Assistant（参考编排）

安装 OrbStack 后，使用以下 `compose.yaml`（正式开工时落盘到 `deploy/home-assistant/compose.yaml`）：

```yaml
services:
  homeassistant:
    image: ghcr.io/home-assistant/home-assistant:stable
    container_name: homeassistant
    restart: unless-stopped
    ports:
      - "127.0.0.1:8123:8123"
    environment:
      - TZ=Asia/Shanghai
    volumes:
      - ~/.home-agent/ha:/config
    mem_limit: 1g
```

> 说明：绑定 `127.0.0.1:8123`（仅本机访问；如需手机局域网看 HA 界面可改为 `8123:8123`）。

### 6.2 M0 验证项

1. 启动容器后打开 `http://127.0.0.1:8123` 完成初始化，并在 Mac 终端用 `memory_pressure` 观察叠加 ASR/TTS/ovsa 后的内存余量。
2. 安装 HACS 并添加自定义仓库 `https://github.com/C3H3-AI/ha-lixiang`（最新版），重启 HA。
3. 在「设置 → 设备与服务 → 添加集成」中搜索 `Li Auto`，用当前理想账号登录（完成短信验证），**将实时轮询间隔调整为 180–300 秒**。
4. 核对 i6 实体已创建：电量、续航、充电状态、门锁、四门车窗、车内外温度、空调、前/后排座椅加热与通风、方向盘加热。
5. （按需）评估并决定是否在集成选项中启用 LiMesh 车控通道：
   - **若启用成功**：在 HA「开发者工具 → 动作」中分别手动执行一次开关空调、主驾座椅加热/通风、方向盘加热，记录从下发到状态翻转的实际耗时，并观察 24 小时确认手机 App 登录态与车辆休眠正常。
   - **若暂不启用**：将 HA 集成的 `enable_control` 保持关闭，进入只读降级路径。
6. 在 HA 个人资料页生成**长期访问令牌**（Long-Lived Access Token），准备写入 `~/.home-agent/ha.json`。

---

## 7. 里程碑、工期与降级路径

| 里程碑 | 交付内容 | 预计耗时 | 验收标准 |
|---|---|---|---|
| **M0 环境摸底** | Mac + OrbStack 跑起 HA + `ha-lixiang`，完成 6.2 清单 | 用户实操约 1 小时 | HA 稳定读出 i6 全部车况；明确本次走「完整控制」还是「只读降级」 |
| **M1 HA 底座 + 只读车况** | `ha/` 通用客户端与注册表、`car/discovery`、`car_setup`、`car_status`、`home_car` MCP 与挂载、访客规则 | 1.5 天 | 客厅和家长微信问电量、续航、锁车、车窗均答对且带数据时间；访客模式在客厅被拒 |
| **M2 舒适控车与回读确认** | `car_climate`、`car_seat`（加热+通风）、`car_wheel_heat`、`car_preset`、四层保护、`car_commands`、异步回读与结果回报 | 2–2.5 天 | “帮我把车热一下”“车里降降温”2 分钟内收到真实状态回报；儿童声纹被拒；HA 关 `enable_control` 时如实提示 |
| **M3 定时任务、巡检与管理页** | `car_schedules`、`CarDispatcher`、21:30 晚间巡检、晨报车况提示、Web 管理页「车辆」卡片 | 2–2.5 天 | “明早 7:45 热车”按时执行并推微信回报；车未锁或未关窗时 21:30 收到提醒，正常不打扰 |
| **M4 可选增强** | 订阅 `lixiang_auto_notification` 转发充电完成/低电量告警；离家距离查询 | 按需（约 1 天） | 充满电或低电量时车主微信收到推送 |

- **核心开发量合计约 6–7 个开发日**（从 M0 打通后起算）。
- **只读降级路径**：若 M0 阶段暂不启用 LiMesh，直接交付 **M1 + M3 的只读部分**（车况问答、晚间巡检、晨报低电量/温差提醒、管理页车况卡片），开发量约 **3 天**；控制模块代码预留开关，日后条件满足时只需切换配置即可开启。

---

## 8. 后续复用到同家庭其他设备（共用 `ha/` 底座）

由于家庭现有设备跨品牌（小米路由器、格力空调、海尔冰箱、华为智慧屏、理想 i6），本次落地的 `src/home_agent/ha/` 底座可直接承接后续接入：

| 设备 | 建议 HA 集成 | 接入价值与备注 | 建议顺序 |
|---|---|---|---|
| **小米路由器** | `MiWiFi` 本地 API 集成（填路由器 IP 与密码） | 自动感知家庭成员手机在/离家状态：全家离家时提醒直转微信不空播、确认人回家再做晚间车锁巡检 | 车控跑通后即可顺手接入 |
| **格力空调** | 带 Wi-Fi → HA 官方内置 `Gree Climate`；无 Wi-Fi 老款 → 红外/空调伴侣 | 语音开关、调温、出门/晚安联动关空调；Mac 容器下需验证局域网广播发现或手动填 IP | P1 |
| **海尔冰箱** | 社区集成 `haier-ha/ha_haier_home`（云端） | 主要用于冰箱门忘关告警（视型号上报能力） | P3（低优先级） |
| **华为智慧屏** | 不走 HA，直连局域网 | 见 [plan-huawei-vision.md](plan-huawei-vision.md) | 第二优先级 |
