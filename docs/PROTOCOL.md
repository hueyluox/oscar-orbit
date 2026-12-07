# Oscar Orbit 通信协议（v2.8 无线薄客户端 + 双核 PSRAM + 桌面护电）

本协议服务于同一本地引擎（`daemon.server`）下的三端：
- **M5Stack StopWatch C152**（局域网 Wi-Fi TCP `:4662` 为主，USB CDC `115200` 为备）
- **466×466 网页控制台**（`http://127.0.0.1:4660/`，HTTP + SSE + 同源 `/api/frame.jpg`）
- **macOS 原生菜单栏与悬浮胶囊**（`OscarOrbitBar.app`，HTTP + SSE）

安全边界：全部会话识别仅读取本地 Antigravity 官方 Hooks（UDP `127.0.0.1:4661`）与本地 `annotations/*.pbtxt` 短标题；Wi-Fi 仅在局域网直连 Mac 并使用本机随机 `device_token` 鉴权，**零 OAuth 访问、零外网请求**。

---

## 1. 状态枚举与颜色语义

外圈槽位按终端 `tty` 编号（`ttys000 < ttys001 < ...`）稳定占位，状态变化只变颜色不乱跳位。

| 状态码 | 标识 | 中文 | 语义 | 像素风外圈动效 | 震动（正常模式） |
|---:|---|---|---|---|---|
| `1` | `wait` | 待答 | `ask_question` 或需要确认 | 琥珀金双像素脉冲 | 2 拍（115/38ms ×2） |
| `2` | `err` | 异常 | 本轮因报错中止（`Stop`） | 珊瑚红脉冲 | 3 拍（145/52ms ×3） |
| `3` | `swarm` | 并行 | 子代理 / Swarm 并行执行 | 丁香紫 50fps 旋转像素流光 | 静默 |
| `4` | `run` | 运行 | 正在思考或执行工具 | 晴空蓝 50fps 旋转像素流光 | 静默 |
| `5` | `done` | 完成 | 交付完成、尚未聚焦查看 | 玉石绿常亮 | 1 拍（80/28ms） |
| `6` | `idle` | 待命 | 会话在线但当前空闲 | 静灰绿静态 | 静默 |

---

## 2. 鉴权与下行指令（Mac → C152）

Wi-Fi 连接建立后，C152 首行必须发送：
```text
AUTH <device_token>\n
```
校验通过后，Mac 与 C152 即可收发行协议（二进制帧紧跟在对应命令行换行符之后，全部带 `CRC32` 校验）：

| 指令 | 格式 | 行为与回执 |
|---|---|---|
| 预缓存槽位 | `C <slot> <total> <len> <crc32_hex>\n<jpeg_bytes>` | 后台送入 ESP32-S3 **Core 0** 独立解码到 PSRAM 槽位 `slotBuf[0..11]`（466×466 RGB565），不阻塞 Core 1 动画；回 `COK <slot>` / `CERR ...` |
| 瞬时切槽 | `S <slot> [total]\n` | 直接从 PSRAM 拷贝 `slotBuf[slot]` 到显存，~50ms 零解码切换；若该槽未缓存回 `SMISS <slot>`，成功回 `SOK <slot>` |
| 立即推帧 | `F <len> <crc32_hex> [clockFlag]\n<jpeg_bytes>` | 解码并直接显示（用于时钟模式、弹卡或未命中缓存兜底）；回 `FOK <decodeMs> <pushMs>` / `FERR ...` |
| 外圈动画状态 | `A <digits>\n` | 例如 `A 4631656`（每位对应一个外圈槽位状态码 `1..6`），驱动 Core 1 以 50 FPS 局部脏矩形刷像素流光与呼吸灯；回 `AOK` |
| 触觉马达 | `H <intensity> <ms>\n` | `intensity: 0..255`，`ms: 0..300`，自动唤醒屏幕；回 `HOK` |
| 亮度 | `B <0..255>\n` | 设置屏幕亮度；回 `BOK` |
| 触控方向 | `O <0..7>\n` | 持久化触控旋转映射至 NVS；回 `OOK` |
| Wi-Fi 配网 | `NET <ssid>\t<pass>\t<host>\t<mdns>\t<port>\t<tok>\n` | 写入手表 NVS 并立即重连 2.4GHz Wi-Fi；回 `NETOK` |
| 无线 OTA | `OTA <size> <crc32_hex>\n<firmware_bin>` | 流式写入 OTA 分区、核对 CRC32 后自动重启；回 `OTAOK` / `OTAERR ...` |
| 护电停充 | `CHG AUTO` / `CHG ON` / `CHG OFF` | 切换 M5PM1 桌面护电池策略（默认 `AUTO`：插线 `>=95%` 关 `CHG_EN`、`<=80%` 恢复；拔线/重启自动恢复 `CHG_EN=1`）；回 `CHGOK ...` |
| 诊断与维护 | `INFO` / `I` / `PING` / `WIFI?` / `BOOTLOADER` | 返回电量/外接供电/护电停充/电压/RSSI/PSRAM 缓存状态、固件版本或进入 USB 下载模式 |

---

## 3. 上行事件（C152 → Mac）

| 事件 | 格式 | 说明 |
|---|---|---|
| 本地按键/切换 | `K L\n` / `K R\n` | 左键顺切、右键逆切（若目标槽位已在 PSRAM 中则先本地秒切再上报 `S <slot>`） |
| 本地已切换槽位 | `S <slot>\n` | C152 通过实体键或 360° 外圈边缘直点完成本地 PSRAM 秒切后同步给 Mac |
| 触控手势 | `T <x0> <y0> <x1> <y1> <durMs>\n` | 屏幕触控起止坐标与按压时长（Mac 端负责处理中央「直达终端」、顶部切表盘等交互） |
| 设备遥测 | `I <json>\n` | 启动时、插拔线/电量/护电状态变化时与周期上报：`fw`, `batt`, `chg`, `ext`, `actChg`, `chgGuard`, `vbat`, `vbus`, `link`, `ip`, `rssi`, `slots` 等 |

---

## 4. 本地 HTTP / SSE 接口（`127.0.0.1:4660`）

- `GET /api/health`：存活与当前会话计数
- `GET /api/state`：完整快照（会话、选中态、硬件遥测、PSRAM 缓存状态、`frameSeq`）
- `GET /api/events`：SSE 实时状态流
- `GET /api/frame.jpg`：当前正向 466×466 像素风表盘图像（与手表真机 100% 同源）
- `POST /api/action`：`select` / `focus` / `cycle` / `jump_urgent` / `toggle_clock` / `set_haptic_mode` / `set_demo` / `toggle_tab_titles`
- `POST /api/touch`：与手表共用的触控坐标分发接口
