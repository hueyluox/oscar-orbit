"""Oscar Orbit 全局配置与配色语义常量。"""

from __future__ import annotations

from pathlib import Path

# 本地网络端口（仅绑定回环地址，绝不暴露公网）
HTTP_HOST = "127.0.0.1"
HTTP_PORT = 4660
HOOK_UDP_HOST = "127.0.0.1"
HOOK_UDP_PORT = 4661

# 路径定义
PROJECT_ROOT = Path(__file__).resolve().parent.parent
SIMULATOR_DIR = PROJECT_ROOT / "simulator"
STATE_DIR = Path.home() / ".local" / "state" / "oscar-orbit"
STATE_FILE = STATE_DIR / "state.json"
SETTINGS_FILE = STATE_DIR / "settings.json"
LOG_FILE = STATE_DIR / "daemon.log"

AGY_DATA_DIR = Path.home() / ".gemini" / "antigravity-cli"
AGY_ANNOTATIONS_DIR = AGY_DATA_DIR / "annotations"
ORCA_SESSIONS_DIR = AGY_DATA_DIR / "orca-sessions"
ORCA_APP_SUPPORT_DIR = Path.home() / "Library" / "Application Support" / "orca"
ORCA_SESSION_DB = ORCA_APP_SUPPORT_DIR / "agent-session-domain.db"
ORCA_LAST_STATUS_DB = ORCA_APP_SUPPORT_DIR / "agent-hooks" / "last-status.db"
ORCA_ORCHESTRATION_DB = ORCA_APP_SUPPORT_DIR / "orchestration.db"

# 状态码（与 firmware-thin/src/main.cpp 及 docs/PROTOCOL.md 严格一致）
STATUS_WAIT = 1    # 等待用户回复 / ask_question / 审批
STATUS_ERR = 2     # 工具报错 / 执行异常
STATUS_SWARM = 3   # 子代理 / Swarm 并行中
STATUS_RUN = 4     # 正在思考或调用工具
STATUS_DONE = 5    # 刚完成，尚未聚焦查看
STATUS_IDLE = 6    # 在线空闲

STATUS_NAME = {
    STATUS_WAIT: "wait",
    STATUS_ERR: "err",
    STATUS_SWARM: "swarm",
    STATUS_RUN: "run",
    STATUS_DONE: "done",
    STATUS_IDLE: "idle",
}

STATUS_LABEL_CN = {
    STATUS_WAIT: "待答",
    STATUS_ERR: "异常",
    STATUS_SWARM: "并行",
    STATUS_RUN: "运行",
    STATUS_DONE: "完成",
    STATUS_IDLE: "待命",
}

STATUS_DETAIL_CN = {
    STATUS_WAIT: "等你回复或选择",
    STATUS_ERR: "执行出现异常",
    STATUS_SWARM: "子代理并行中",
    STATUS_RUN: "正在处理任务",
    STATUS_DONE: "已交付，待查看",
    STATUS_IDLE: "当前待命",
}

# 排序优先级（越小越靠前）
STATUS_PRIORITY = {
    STATUS_WAIT: 0,
    STATUS_ERR: 1,
    STATUS_SWARM: 2,
    STATUS_RUN: 3,
    STATUS_DONE: 4,
    STATUS_IDLE: 5,
}

# 一键跳转“最需要处理”的优先级（优先待答 > 异常 > 完成待看 > 并行 > 运行 > 待命）
URGENT_PRIORITY = {
    STATUS_WAIT: 0,
    STATUS_ERR: 1,
    STATUS_DONE: 2,
    STATUS_SWARM: 3,
    STATUS_RUN: 4,
    STATUS_IDLE: 5,
}

# 轨道布局与节流参数
SLOTS_PER_PAGE = 8
IDLE_CLOCK_SECONDS = 180          # 全员空闲 3 分钟切入极简桌面表盘
ALERT_BANNER_SECONDS = 7.0        # 新提醒弹卡持续秒数
RUN_STALE_SECONDS = 150           # 无新事件超过此时间自动降为待命，防止卡死蓝灯
DISCOVERY_INTERVAL_SECONDS = 2.0  # 本地进程与终端状态巡检周期
ORCA_DISCOVERY_INTERVAL_SECONDS = 4.0  # Orca CLI 触发最小防抖间隔（避免短时间连续拉起 114 MB Node 子进程）
ORCA_ACTIVE_HEARTBEAT_SECONDS = 20.0  # Orca 有活跃任务时的低频兜底心跳（流式吐字期间不再每 4 秒拉 CLI）
ORCA_IDLE_HEARTBEAT_SECONDS = 60.0  # Orca 全待命且语义状态无变更时的极低频心跳
ORCA_BOT_DORMANT_SECONDS = 900.0  # Bot 常驻主页超过 15 分钟无活动且无未读时暂不上表盘

# 串口设备识别（严禁误连 Anker Billboard）
C152_ALLOWED_VIDS = {0x303A}      # Espressif 原生 USB CDC/JTAG
BLOCKED_SERIAL_SUBSTRINGS = ("SN23456789", "Bluetooth", "debug-console", "Anker")
