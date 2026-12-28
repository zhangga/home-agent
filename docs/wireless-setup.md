# 无线推流与主机发现指南（ESP32-S3 mDNS 方案）

本文说明客厅麦克风（ReSpeaker XVF3800 + XIAO ESP32-S3）如何通过家庭 2.4 GHz Wi-Fi 自动定位接收端 Mac，以及**后续更换电脑时如何迁移**。

客厅问答优先看[无线播报与配对指南](wifi-playback.md)。配对后仍使用同一个 UDP 端口，Mac 从收到音频的套接字发回回答。更换电脑时，除主机名以外，还须安全迁移原配对文件或重新配对并烧录。

## 1. 为什么采用 mDNS 自动发现

无线推流阶段，ESP32-S3 通过 UDP 将 16 kHz 双声道 PCM 音频推送到 Mac 的 `12345` 端口（Mac 端 `UdpAudioReceiver` 监听 `0.0.0.0:12345`）。

如果固件只写死 Mac 的局域网 IP，一旦光猫/路由器重启或 DHCP 租约变化，Mac 拿到新 IP 后音频流就会中断。同时，部分运营商光猫不方便或无法登录后台配置 DHCP 静态绑定。

因此本项目在 [esp32/src/main.cpp](../esp32/src/main.cpp) 中采用 **mDNS 优先 + 静态 IP 兜底** 的主机发现方案：

- **自动解析 Mac 地址**：macOS 原生通过 Bonjour 广播本机的 `<LocalHostName>.local` 域名。ESP32-S3 连上 Wi-Fi 后通过 `ESPmDNS` 解析 `MAC_HOST_MDNS` 对应的局域网 IPv4 地址，无需给路由器绑静态 IP。
- **不阻塞音频推流**：mDNS 定时查询运行在独立的 FreeRTOS 后台任务（Core 0），与 Core 1 的 I²S 采集及 20 ms UDP 发包完全隔离，目标 IP 通过原子变量无锁更新，不会造成音频卡顿或丢包。
- **自动追踪 IP 变化**：
  - 正常运行时，后台每 **30 秒** 刷新一次 `<LocalHostName>.local`；如果 Mac 的 IP 变了，自动无缝切换推流目标。
  - 开机尚未解析到，或路由器重启导致 Wi-Fi 重连后，切换为每 **5 秒** 快速重试，直到重新确认目标 Mac。
  - 单次 mDNS 查询超时时，保留上一次有效 IP，不会清空目标地址。
- **静态 IP 兜底**：如果启动阶段 mDNS 暂时未解析到，会先回退使用 `MAC_HOST_IP`（如已配置），同时继续在后台重试 mDNS；把 `MAC_HOST_MDNS` 设为空字符串 `""` 时，可完全关闭 mDNS、退回纯静态 IP 模式。
- **开发板自广播名称**：ESP32-S3 在局域网中以 `home-agent-mic.local` 注册，方便在 Mac 上直接 `ping home-agent-mic.local` 检查设备在线状态。

## 2. 本机配置文件说明

实际 Wi-Fi 凭证与目标主机配置保存在 `esp32/include/local_secrets.h`（已被 `.gitignore` 忽略，**不提交到仓库**），模板见 [esp32/include/local_secrets.example.h](../esp32/include/local_secrets.example.h)：

| 宏名称 | 说明 | 示例 |
|---|---|---|
| `WIFI_SSID` | 家庭 2.4 GHz Wi-Fi 名称（ESP32-S3 不支持 5 GHz） | `"YOUR_24G_WIFI_SSID"` |
| `WIFI_PASSWORD` | 家庭 2.4 GHz Wi-Fi 密码 | `"YOUR_24G_WIFI_PASSWORD"` |
| `MAC_HOST_MDNS` | **优先使用**：目标 Mac 的本地主机名（不含 `.local`；若误写 `.local` 固件也会自动去掉）。留空 `""` 则禁用 mDNS | `"your-mac-hostname"` |
| `MAC_HOST_IP` | **兜底地址**：mDNS 尚未解析到或被禁用时使用的局域网 IP，可留空 `""` | `"192.168.1.100"` |
| `MAC_UDP_PORT` | Mac 端 UDP 音频接收端口，需与 `scripts/service.sh` 的 `HOME_AGENT_UDP_PORT` 一致 | `12345` |

在目标 Mac 上查看当前本地主机名：

```bash
scutil --get LocalHostName
```

也可以在 **系统设置 → 通用 → 共享 → 本地主机名** 中查看或修改。

## 3. 更换电脑 / 迁移到新 Mac

以后把接收主机换成新的 MacBook、Mac mini 或其他支持 mDNS 的主机时，**记住本项目是通过 Mac 的本地主机名（`<LocalHostName>.local`）定位主机的**。有两种迁移方式：

### 方式一：让新 Mac 沿用旧主机名（推荐，无需重烧 ESP32）

新 Mac 沿用原 Mac 的 `LocalHostName`，并在已配对时迁移密钥，ESP32-S3 即可在下一次成功解析后切换到新电脑：

1. 在新 Mac 上拉取仓库、安装 Python 虚拟环境、配置 `.local/hotwords.txt`，并安装常驻接收服务：
   ```bash
   ./scripts/service.sh install
   ./scripts/service.sh status
   ```
2. **避免局域网重名**：先在旧 Mac 上停止服务（`./scripts/service.sh uninstall`），并把旧 Mac 的本地主机名改成别的名称（或断开旧 Mac 网络）。否则局域网里同时出现两个同名主机时，macOS 会自动给新 Mac 追加 `-2` 后缀，导致 ESP32 找不到或发错机器。
3. 在新 Mac 上把本地主机名改为旧 Mac 之前使用的名称（两种方式任选其一）：
   - 图形界面：**系统设置 → 通用 → 共享 → 本地主机名 → 编辑**
   - 终端命令：
     ```bash
     sudo scutil --set LocalHostName <旧主机名>
     ```
4. 验证新 Mac 已用该名称广播 mDNS：
   ```bash
   scutil --get LocalHostName
   dns-sd -G v4 "$(scutil --get LocalHostName).local"
   ```
   按 `Ctrl+C` 退出 `dns-sd`，确认返回了新 Mac 的局域网 IPv4 地址。
5. 等待约 30 秒（或给 ESP32 断电重启），在新 Mac 上执行 `./scripts/service.sh status` 或查看 `logs/asr.out.log`，确认已正常收到音频流。

### 方式二：保留新 Mac 的名字，修改固件配置并重烧 ESP32

如果不想改动新 Mac 的系统名称（或者希望新旧两台电脑用不同名字区分）：

1. 在新 Mac 上查出它的本地主机名：
   ```bash
   scutil --get LocalHostName
   ```
2. 复制或编辑 `esp32/include/local_secrets.h`，将 `MAC_HOST_MDNS` 改为新 Mac 的本地主机名（建议同步更新或清空兜底的 `MAC_HOST_IP`）。
3. 用可传数据的 USB-C 线连接开发板上 **XIAO ESP32-S3 一侧的 USB-C 口**（注意不要插到靠近 3.5 mm 插孔的 XMOS 口）。
4. 编译并烧录固件：
   ```bash
   .venv/bin/pio run -d esp32 -t upload
   ```
5. 查看串口日志，确认出现 `[mDNS] Resolved <新主机名>.local -> <新IP>` 以及 `[STREAM] ... target=<新IP>`：
   ```bash
   .venv/bin/pio device monitor -d esp32 -b 115200
   ```
6. 确认无误后拔掉电脑数据线，恢复茶几端 5V USB 电源供电即可。

## 4. 验证与常见问题排查

| 检查项 | 命令或方法 | 正常表现 |
|---|---|---|
| Mac 本地主机名与 mDNS 广播 | `dns-sd -G v4 "$(scutil --get LocalHostName).local"` | 输出包含当前 Wi-Fi 网卡的 `192.168.x.x` 记录 |
| ESP32 在线状态 | `ping -c 3 home-agent-mic.local` | 能解析到 ESP32 的局域网 IP 且有回包 |
| Mac 侧常驻服务与 UDP 监听 | `./scripts/service.sh status` | 进程为 `running`，UDP `*:12345` 处于监听状态 |
| 实时串口日志（插 USB 时） | `.venv/bin/pio device monitor -d esp32 -b 115200` | 启动可见 `[mDNS] Resolved ...`，每 5 秒打印 `[STREAM] ... target=<Mac IP>` |

**常见排查点**：

- **出现 `-2` 后缀导致连不上**：同一局域网存在同名设备（例如旧 Mac 没改名，或同一台 Mac 同时连着有线网和 Wi-Fi）。确认 `scutil --get LocalHostName` 没有自动变成 `<名称>-2`。
- **Mac 与 ESP32 不在同一网段（双层 NAT / 跨子网）**：mDNS（`224.0.0.251`）是局域网二层组播，无法跨越路由器的 NAT 网段。如果 Mac 连在光猫 Wi-Fi（如 `192.168.1.x`）而 ESP32 连在下游路由器 Wi-Fi（如 `192.168.31.x`），虽然单播兜底 IP 可能仍能单向推送，但 mDNS 解析会超时。检查串口日志 `[WiFi] Connected! IP=...` 与 Mac 本机 IP 的前三段是否一致；若不一致，将两台设备连到同一个路由器（同路由器的 2.4 GHz 和 5 GHz 一般属于同一网段，可互通 mDNS），或将下游路由器设为 AP/有线中继模式。
- **mDNS 始终超时（`UNRESOLVED`）**：若确认已处于同一网段仍超时，检查路由器/光猫是否开启了「AP 隔离 / 客户端隔离 / 禁止组播转发」。如果当前网络确实拦截了 mDNS 组播，可将 `MAC_HOST_MDNS` 留空，改用 `MAC_HOST_IP` 配合路由器静态分配或本机固定 IP。
- **ESP32 日志显示 `target` 正确但 Mac 收不到包**：检查 macOS **系统设置 → 网络 → 防火墙** 是否拦截了 `.venv` 中的 Python 入站 UDP 流量，以及 `MAC_UDP_PORT` 与 `HOME_AGENT_UDP_PORT` 是否均为 `12345`。
