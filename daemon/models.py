"""Oscar Orbit 会话数据模型、状态机排序与快照序列化。"""

from __future__ import annotations

from dataclasses import dataclass, field
import math
import re
import time
from typing import Any

from .config import (
    ALERT_BANNER_SECONDS,
    IDLE_CLOCK_SECONDS,
    SLOTS_PER_PAGE,
    STATUS_DETAIL_CN,
    STATUS_DONE,
    STATUS_ERR,
    STATUS_IDLE,
    STATUS_LABEL_CN,
    STATUS_NAME,
    STATUS_PRIORITY,
    STATUS_RUN,
    STATUS_SWARM,
    STATUS_WAIT,
    URGENT_PRIORITY,
)


def clean_title(raw: str, max_chars: int = 16) -> str:
    """清洗并裁剪会话中文短标题，避免换行、文件路径和过长标点撑爆圆屏。"""
    text = (raw or "").strip()
    if not text:
        return "未命名会话"
    # 去掉首尾引号和多余空白
    text = re.sub(r"[\r\n\t]+", " ", text)
    text = re.sub(r"\s{2,}", " ", text).strip(" \"'“”`")
    if len(text) > max_chars:
        text = text[: max_chars - 1].rstrip() + "…"
    return text or "未命名会话"


def format_elapsed(seconds: int) -> str:
    """将运行秒数格式化为紧凑中文/数字耗时。"""
    sec = max(0, int(seconds))
    if sec < 60:
        return f"{sec}s"
    if sec < 3600:
        return f"{sec // 60}m{sec % 60:02d}s"
    return f"{sec // 3600}h{(sec % 3600) // 60:02d}m"


@dataclass
class SessionRecord:
    """单个 Antigravity CLI 会话的统一内存态。"""

    key: str                          # 稳定主键：优先 orca:<sid> 或 conversation_id，否则 tty:<tty>
    conversation_id: str = ""
    pid: int = 0
    tty: str = ""                     # 例如 ttys004
    terminal_app: str = "other"       # iterm | ghostty | orca | other
    terminal_id: str = ""             # iTerm2 session id / Ghostty terminal id / Orca terminal handle
    slot_order: int = 0               # 非 tty 会话（如 Orca 对话）的稳定槽位序号
    orca_session_id: str = ""         # Orca orcaSessionId
    orca_kind: str = ""               # chat | terminal
    orca_agent_type: str = ""         # antigravity | codex | claude | dsh 等
    orca_worktree_id: str = ""
    orca_worktree_selector: str = ""
    orca_workspace_kind: str = ""     # git | folder-workspace
    orca_workspace_name: str = ""
    orca_bot_name: str = ""
    orca_tab_title: str = ""          # Orca 标签栏实际展示标题，供精准 AX 点击
    orca_pane_key: str = ""
    orca_is_active_ws: bool = False
    title: str = "未命名会话"
    subtitle: str = "当前待命"
    status: int = STATUS_IDLE
    active_tool: str = ""
    subagent_count: int = 0
    model_name: str = ""
    cwd: str = ""
    started_at: float = field(default_factory=time.time)
    state_changed_at: float = field(default_factory=time.time)
    last_event_at: float = field(default_factory=time.time)
    last_seen_at: float = field(default_factory=time.time)
    is_foreground: bool = False
    unread_done: bool = False
    alive: bool = True

    def elapsed_seconds(self, now: float | None = None) -> int:
        ref = now if now is not None else time.time()
        if self.status in (STATUS_RUN, STATUS_SWARM, STATUS_WAIT):
            return max(0, int(ref - self.state_changed_at))
        return max(0, int(ref - self.last_event_at))

    def to_slot_dict(self, slot_index: int, now: float) -> dict[str, Any]:
        return {
            "i": slot_index,
            "key": self.key,
            "id": (self.conversation_id[:8] if self.conversation_id else self.key[:8]),
            "st": self.status,
            "stName": STATUS_NAME.get(self.status, "idle"),
            "stLabel": STATUS_LABEL_CN.get(self.status, "待命"),
            "title": clean_title(self.title, max_chars=16),
            "fullTitle": self.title or "未命名会话",
            "sub": clean_title(self.subtitle or STATUS_DETAIL_CN.get(self.status, ""), max_chars=18),
            "term": self.terminal_app,
            "tty": self.tty,
            "pid": self.pid,
            "elapsed": self.elapsed_seconds(now),
            "elapsedText": format_elapsed(self.elapsed_seconds(now)),
            "agents": self.subagent_count,
            "model": self.model_name,
            "fg": self.is_foreground,
            "agentType": self.orca_agent_type,
            "workspace": self.orca_workspace_name,
            "orcaKind": self.orca_kind,
        }


def _tty_sort_key(rec: SessionRecord) -> tuple[int, int, float, str]:
    """外圈稳定占位排序：终端按 tty 编号固定，Orca 对话按标签序号固定，状态变化时永不乱跳位。"""
    m = re.search(r"(\d+)$", rec.tty or "")
    if m:
        return (0, int(m.group(1)), rec.started_at, rec.key)
    if rec.slot_order > 0:
        return (1, int(rec.slot_order), rec.started_at, rec.key)
    return (2, 0, rec.started_at, rec.key)


class OrbitStateEngine:
    """管理全部会话的优先级排序、分页、弹卡、空闲表盘与演示模式。"""

    def __init__(self) -> None:
        self.sessions: dict[str, SessionRecord] = {}
        self.selected_key: str = ""
        self.page: int = 0
        self.force_clock: bool = False
        self.demo_preset: str = "live"  # live | busy | alert | clock
        self.last_active_ts: float = time.time()
        self.alert_payload: dict[str, Any] | None = None
        self.alert_until: float = 0.0
        self.auto_tab_titles: bool = True
        self.device_info: dict[str, Any] = {
            "connected": False,
            "port": "",
            "build": "",
            "batt": None,
            "chg": False,
        }

    def sort_sessions(self, items: list[SessionRecord]) -> list[SessionRecord]:
        """外圈稳定占位排序：按终端 tty 序号固定钟点位置（只变颜色不乱跳位，方便肌肉记忆与 PSRAM 缓存命中）。"""
        return sorted(items, key=_tty_sort_key)

    def _active_items(self, now: float) -> list[SessionRecord]:
        if self.demo_preset != "live":
            return self._build_demo_sessions(now, self.demo_preset)
        alive_items = [s for s in self.sessions.values() if s.alive]
        return self.sort_sessions(alive_items)

    def _build_demo_sessions(self, now: float, preset: str) -> list[SessionRecord]:
        """内置合成状态数据，便于无真机或全空闲时预览全部视觉态。"""
        if preset == "clock":
            return [
                SessionRecord(
                    key="demo-idle-1",
                    conversation_id="886a8cbf-demo",
                    tty="ttys001",
                    terminal_app="iterm",
                    title="API 鉴权模块重构",
                    subtitle="当前待命",
                    status=STATUS_IDLE,
                    state_changed_at=now - 420,
                    last_event_at=now - 420,
                )
            ]

        base = [
            SessionRecord(
                key="demo-1",
                conversation_id="886a8cbf-demo",
                tty="ttys001",
                terminal_app="iterm",
                title="API 鉴权模块重构",
                subtitle="等你确认回调方案",
                status=STATUS_WAIT if preset in ("busy", "alert") else STATUS_RUN,
                state_changed_at=now - 38,
                last_event_at=now - 4,
            ),
            SessionRecord(
                key="demo-2",
                conversation_id="59c38f8c-demo",
                tty="ttys002",
                terminal_app="iterm",
                title="前端设计系统像素化",
                subtitle="3 个子代理并行审查",
                status=STATUS_SWARM,
                subagent_count=3,
                state_changed_at=now - 142,
                last_event_at=now - 2,
                is_foreground=True,
            ),
            SessionRecord(
                key="demo-3",
                conversation_id="6b34cf37-demo",
                tty="ttys003",
                terminal_app="iterm",
                title="日志分析与性能基准",
                subtitle="正在跑数据分析脚本",
                status=STATUS_RUN,
                active_tool="run_command",
                state_changed_at=now - 64,
                last_event_at=now - 1,
            ),
            SessionRecord(
                key="demo-4",
                conversation_id="4743c3b1-demo",
                tty="ttys004",
                terminal_app="iterm",
                title="支付回调对账单测",
                subtitle="14/14 单测全绿，待验收",
                status=STATUS_DONE,
                unread_done=True,
                state_changed_at=now - 15,
                last_event_at=now - 15,
            ),
            SessionRecord(
                key="demo-5",
                conversation_id="0a5cd0d9-demo",
                tty="ttys005",
                terminal_app="ghostty",
                title="局域网终端远程安装配置",
                subtitle="SSH 连接超时",
                status=STATUS_ERR if preset == "busy" else STATUS_IDLE,
                state_changed_at=now - 28,
                last_event_at=now - 28,
            ),
            SessionRecord(
                key="demo-6",
                conversation_id="8b6ebc03-demo",
                tty="ttys006",
                terminal_app="iterm",
                title="本地构建缓存整理",
                subtitle="当前待命",
                status=STATUS_IDLE,
                state_changed_at=now - 310,
                last_event_at=now - 310,
            ),
            SessionRecord(
                key="demo-7",
                conversation_id="03e52380-demo",
                tty="ttys007",
                terminal_app="iterm",
                title="AI 配置文件与工作流优化",
                subtitle="当前待命",
                status=STATUS_IDLE,
                state_changed_at=now - 640,
                last_event_at=now - 640,
            ),
            SessionRecord(
                key="demo-8",
                conversation_id="9f0f0efa-demo",
                tty="ttys008",
                terminal_app="iterm",
                title="Oscar Orbit 桌面指挥表",
                subtitle="正在编译核心组件",
                status=STATUS_RUN,
                state_changed_at=now - 19,
                last_event_at=now - 1,
            ),
            SessionRecord(
                key="demo-9",
                conversation_id="e7efeb2d-demo",
                tty="ttys009",
                terminal_app="ghostty",
                title="CI 流水线巡检",
                subtitle="当前待命",
                status=STATUS_IDLE,
                state_changed_at=now - 900,
                last_event_at=now - 900,
            ),
        ]
        return self.sort_sessions(base)

    def trigger_alert(self, session: SessionRecord, now: float | None = None) -> None:
        """在出现待答、异常或新完成事件时触发短暂弹卡。"""
        ts = now if now is not None else time.time()
        self.alert_payload = {
            "key": session.key,
            "st": session.status,
            "stName": STATUS_NAME.get(session.status, "idle"),
            "stLabel": STATUS_LABEL_CN.get(session.status, ""),
            "title": clean_title(session.title, max_chars=14),
            "sub": clean_title(session.subtitle or STATUS_DETAIL_CN.get(session.status, ""), max_chars=16),
            "term": session.terminal_app,
        }
        self.alert_until = ts + ALERT_BANNER_SECONDS
        self.force_clock = False

    def ack_alert(self) -> None:
        self.alert_payload = None
        self.alert_until = 0.0

    def most_urgent_session(self, now: float | None = None) -> SessionRecord | None:
        items = self._active_items(now if now is not None else time.time())
        if not items:
            return None
        ordered = sorted(
            items,
            key=lambda s: (
                URGENT_PRIORITY.get(s.status, 9),
                -s.last_event_at,
                s.tty or s.key,
            ),
        )
        return ordered[0]

    def select_key(self, key: str) -> SessionRecord | None:
        now = time.time()
        items = self._active_items(now)
        for idx, item in enumerate(items):
            if item.key == key or item.conversation_id.startswith(key):
                self.selected_key = item.key
                self.page = idx // SLOTS_PER_PAGE
                self.force_clock = False
                return item
        return None

    def select_slot(self, slot_index: int) -> SessionRecord | None:
        now = time.time()
        items = self._active_items(now)
        start = self.page * SLOTS_PER_PAGE
        real_idx = start + slot_index
        if 0 <= real_idx < len(items):
            self.selected_key = items[real_idx].key
            self.force_clock = False
            return items[real_idx]
        return None

    def cycle_selection(self, direction: int = 1) -> SessionRecord | None:
        """实体左键 / 左右滑动：按优先级顺序在全部在线会话间顺滑切换。"""
        now = time.time()
        items = self._active_items(now)
        if not items:
            return None
        keys = [s.key for s in items]
        if self.selected_key in keys:
            nxt = (keys.index(self.selected_key) + (1 if direction >= 0 else -1)) % len(items)
        else:
            nxt = 0
        chosen = items[nxt]
        self.selected_key = chosen.key
        self.page = nxt // SLOTS_PER_PAGE
        self.force_clock = False
        return chosen

    def turn_page(self, direction: int = 1) -> int:
        now = time.time()
        items = self._active_items(now)
        pages = max(1, math.ceil(len(items) / SLOTS_PER_PAGE))
        self.page = (self.page + (1 if direction >= 0 else -1)) % pages
        start = self.page * SLOTS_PER_PAGE
        if start < len(items):
            self.selected_key = items[start].key
        self.force_clock = False
        return self.page

    def mark_focused(self, key: str) -> None:
        """用户手动切入某个任务后，消除它的“已完成未读”绿标。"""
        rec = self.sessions.get(key)
        if rec and rec.status == STATUS_DONE:
            rec.status = STATUS_IDLE
            rec.unread_done = False
            rec.subtitle = "已查看，待命"
            rec.state_changed_at = time.time()
        if self.alert_payload and self.alert_payload.get("key") == key:
            self.ack_alert()

    def build_snapshot(self, now: float | None = None) -> dict[str, Any]:
        """生成面向 C152、模拟器与 Mac 菜单栏的统一快照。"""
        ts = now if now is not None else time.time()
        items = self._active_items(ts)
        total = len(items)
        pages = max(1, math.ceil(total / SLOTS_PER_PAGE)) if total else 1
        if self.page >= pages:
            self.page = max(0, pages - 1)

        counts = {
            "wait": 0,
            "err": 0,
            "swarm": 0,
            "run": 0,
            "done": 0,
            "idle": 0,
        }
        any_busy = False
        for item in items:
            name = STATUS_NAME.get(item.status, "idle")
            counts[name] = counts.get(name, 0) + 1
            if item.status != STATUS_IDLE:
                any_busy = True

        if any_busy:
            self.last_active_ts = ts

        # 维护默认选中项（首次无选中时优先落到最紧急会话，而非盲选 0 号槽）
        all_keys = [s.key for s in items]
        if not items:
            self.selected_key = ""
        elif self.selected_key not in all_keys:
            urgent = self.most_urgent_session(ts)
            self.selected_key = urgent.key if urgent else items[0].key
            self.page = all_keys.index(self.selected_key) // SLOTS_PER_PAGE

        start = self.page * SLOTS_PER_PAGE
        page_items = items[start : start + SLOTS_PER_PAGE]
        slots = [s.to_slot_dict(i, ts) for i, s in enumerate(page_items)]
        all_sessions = [s.to_slot_dict(i, ts) for i, s in enumerate(items)]

        sel_slot = 0 if slots else -1
        for i, s in enumerate(page_items):
            if s.key == self.selected_key:
                sel_slot = i
                break

        # 判断视图模式：alert > clock > work
        alert = self.alert_payload if (self.alert_payload and ts < self.alert_until) else None
        if self.demo_preset == "alert" and items:
            alert = {
                "key": items[0].key,
                "st": items[0].status,
                "stName": STATUS_NAME.get(items[0].status, "wait"),
                "stLabel": STATUS_LABEL_CN.get(items[0].status, "待答"),
                "title": clean_title(items[0].title, max_chars=14),
                "sub": clean_title(items[0].subtitle, max_chars=16),
                "term": items[0].terminal_app,
            }

        if self.demo_preset == "clock" or self.force_clock:
            mode = "clock"
        elif alert is not None:
            mode = "alert"
        elif not any_busy and (ts - self.last_active_ts) >= IDLE_CLOCK_SECONDS:
            mode = "clock"
        else:
            mode = "work"

        # 汇总需要关注的数量（待答 + 异常 + 完成未读）
        need_attention = counts["wait"] + counts["err"] + counts["done"]
        busy_count = counts["run"] + counts["swarm"]

        return {
            "v": 1,
            "ts": int(ts),
            "mode": mode,
            "demo": self.demo_preset != "live",
            "demoPreset": self.demo_preset,
            "page": self.page,
            "pages": pages,
            "sel": sel_slot,
            "selectedKey": self.selected_key,
            "total": total,
            "busy": busy_count,
            "attention": need_attention,
            "counts": counts,
            "alert": alert,
            "slots": slots,
            "allSessions": all_sessions,
            "autoTabTitles": self.auto_tab_titles,
            "device": dict(self.device_info),
        }

    def build_serial_snapshot(self, now: float | None = None) -> dict[str, Any]:
        """生成面向 C152 串口的精简帧，严格控制字节数在单片机缓冲安全范围内。"""
        full = self.build_snapshot(now)
        compact_slots = [
            {
                "i": s["i"],
                "st": s["st"],
                "t": clean_title(s["fullTitle"], max_chars=16),
                "sub": clean_title(s["sub"], max_chars=12),
                "el": s["elapsed"],
                "ag": s["agents"],
                "fg": 1 if s["fg"] else 0,
            }
            for s in full["slots"]
        ]
        compact_alert = None
        if full["alert"]:
            compact_alert = {
                "st": full["alert"]["st"],
                "t": clean_title(full["alert"]["title"], max_chars=12),
                "sub": clean_title(full["alert"]["sub"], max_chars=14),
            }
        return {
            "v": 1,
            "ts": full["ts"],
            "mode": full["mode"],
            "page": full["page"],
            "pages": full["pages"],
            "sel": full["sel"],
            "tot": full["total"],
            "busy": full["busy"],
            "att": full["attention"],
            "alert": compact_alert,
            "slots": compact_slots,
        }
