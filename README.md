# Oscar Orbit

**Antigravity CLI (`agy`) 专属无线像素风桌面指挥表** —— 面向 macOS（iTerm2 + Ghostty 1.3.1）与 **M5Stack StopWatch C152** 打造的纯本地多会话监控与一键直达终端系统。

![Oscar Orbit Pixel-Art Watch Showcase](docs/previews/hero-showcase.png)

## 为什么做它

同时开 5～10 个 `agy` 终端窗口跑并行任务时，切来切去确认“哪个在跑、哪个在等我选方案、哪个报错了”非常打断节奏。**Oscar Orbit** 把所有本地 `agy` 会话映射成桌面圆屏外圈的一圈固定像素色环：
- 扫一眼外圈颜色和 50 FPS 旋转流光，立刻知道全局状态；
- 点外圈对应钟点边缘或按左右键，**~50ms 本地秒切**查看详情；
- 点中央「直达终端」直接把 Mac 焦点切回对应的 iTerm2 / Ghostty 分屏。

## 核心特性（v2.8）

- **100% 本地安全**：仅读取 Antigravity 官方本地 Hooks（`~/.gemini/config/hooks.json`）与本机进程 / `annotations/*.pbtxt` 短标题，**零 OAuth 访问、零外网轮询**。
- **全屏 8-bit 像素风**：Mac 原生 CoreGraphics 在 `233×233` 像素网格绘制后 2× 最近邻整数放大至 `466×466` 满屏贴边表盘，搭配手绘 5×7 像素时钟、充电闪电胶囊与 3D 街机按钮。
- **ESP32-S3 双核异步解码 + 50 FPS 局部脏矩形流光**：Core 0 后台静默把最多 12 个窗口槽预解码进 C152 的 8MB PSRAM；Core 1 专注 50 FPS 局部脏矩形刷新运行/并行像素流光（单次刷屏 `<2ms`），彻底告别卡顿与帧阻塞。
- **固定钟点外圈 + ~50ms 秒切**：外圈按终端 `tty` 编号固定位置（只变颜色不乱跳位），左右实体键与 **360° 外圈边缘直点**直接从 PSRAM 切换，零解码、零等网。
- **克制盲辨震动**：1 拍交付完成 / 2 拍等你选择 / 3 拍报错停住；支持「正常 / 仅急事 / 静音」三档，正盯屏操作键鼠时自动静默，离开键鼠 25 秒自动恢复提醒。
- **95%/80% 桌面护电停充 + 拔电自动真息屏 + Wi-Fi 无线 OTA**：插线充至 95% 自动由 `M5PM1` 芯片断开充电回路（掉至 80% 恢复），消除满电浮充打嗝电感低频蜂鸣并保护电芯，拔线/重启前自动恢复充电使能；拔电 35 秒降亮、3 分钟 AMOLED 真息屏，轻点/按键/来急事瞬醒；后续升级固件走本机随机 `device_token` 鉴权的局域网 Wi-Fi OTA（~8 秒完成，免插数据线）。
- **三端同源**：C152 实体手表 + 1:1 高清浏览器控制台（`http://127.0.0.1:4660`）+ 原生 SwiftUI Mac 顶部菜单栏状态圆点与悬浮胶囊。

## 硬件与环境要求

- **硬件**：M5Stack StopWatch C152（ESP32-S3 + 8MB OPI PSRAM + 466×466 圆形 AMOLED + CST820 触控 + 线性马达）
- **主机**：macOS 14+（Apple Silicon 或 Intel）
- **终端**：iTerm2（原生 `tty` 精准定位）或 Ghostty 1.3.1+
- **依赖**：Python 3.10+（需安装 `pyobjc-framework-Quartz` / `pyobjc-framework-Cocoa`）、Xcode Command Line Tools（用于编译 Swift 菜单栏应用）、PlatformIO（用于编译烧录 C152 固件）

## 快速开始

### 1. 安装依赖与编译菜单栏应用

```bash
git clone https://github.com/hueyluox/oscar-orbit.git
cd oscar-orbit

# 安装 macOS CoreGraphics Python 绑定（如尚未安装）
python3 -m pip install pyobjc-framework-Cocoa pyobjc-framework-Quartz

# 编译原生 macOS 菜单栏状态圆点与悬浮胶囊
bash menubar/build.sh
```

### 2. 注册本地 Antigravity Hooks 与开机自启

```bash
# 安全写入 ~/.gemini/config/hooks.json（自动保留现有配置并生成备份）
python3 scripts/install_hooks.py

# 安装并拉起 macOS LaunchAgent（守护进程 + 菜单栏）
bash scripts/install_autostart.sh

# 打开 1:1 浏览器工作台（无手表时也可直接用合成演示模式预览）
open http://127.0.0.1:4660
```

### 3. 首次烧录 C152 固件并无线配网

```bash
# 插上 USB-C 数据线，用 PlatformIO 编译并首次刷入固件
cd firmware-thin
pio run -t upload
cd ..

# 通过 USB 写入 2.4GHz Wi-Fi 与本机随机 device_token 到手表 NVS（凭据绝不写入代码）
python3 scripts/setup_wifi.py "<你的2.4G_WiFi名称>" "<WiFi密码>"
```

配网成功后直接拔掉数据线即可无线使用。此后修改固件只需一条命令即可无线升级：

```bash
cd firmware-thin && pio run && cd ..
python3 scripts/ota_flash.py
```

## 日常命令

```bash
# 手动启停服务
bash scripts/start_orbit.sh
bash scripts/stop_orbit.sh

# 卸载开机自启 / 移除 Hooks
bash scripts/uninstall_autostart.sh
python3 scripts/install_hooks.py --uninstall

# 运行单元测试
python3 -m unittest discover -s tests -v
```

## 目录结构

```text
oscar-orbit/
├── daemon/                 # 状态机、CoreGraphics 像素表盘渲染、Wi-Fi/PSRAM 桥、双终端控制、Hooks UDP 中继、HTTP/SSE 服务
├── firmware-thin/          # C152 固件（orbit-thin-v2.8-chg-guard：双核异步解码、12 槽 PSRAM、50fps 像素流光、95%/80% 护电停充、AMOLED 真息屏、Wi-Fi OTA）
├── menubar/                # 原生 SwiftUI macOS 菜单栏圆点与置顶悬浮胶囊源码及打包脚本
├── simulator/              # 与真机 100% 同源渲染帧与触控热区的本地浏览器控制台
├── scripts/                # 开机自启、Hooks 安装、Wi-Fi 配网、Wi-Fi 无线 OTA 刷机脚本
├── docs/                   # 通信协议文档（PROTOCOL.md）与像素风预览图
└── tests/                  # 核心状态机、渲染、触控、震动规则与 Hook 契约单测
```

详细通信协议见 [docs/PROTOCOL.md](docs/PROTOCOL.md)。

## License

[MIT](LICENSE)
