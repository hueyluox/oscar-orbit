#!/usr/bin/env python3
"""Oscar Orbit v2 主守护进程：CoreGraphics 高清推帧 + 双终端精准直达 + 官方 Hooks + Web/菜单栏统一引擎。"""

from __future__ import annotations

from collections import deque
from contextlib import nullcontext
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import mimetypes
import queue
import signal
import socket
import threading
import time
from typing import Any
from urllib.parse import urlparse

try:
    import objc
except Exception:  # pragma: no cover
    objc = None  # type: ignore[assignment]

try:
    import Quartz
except Exception:  # pragma: no cover
    Quartz = None  # type: ignore[assignment]


def _autorelease_pool():
    return objc.autorelease_pool() if objc is not None else nullcontext()

from .agy_discovery import AgyLocalDiscovery, read_annotation_title
from .config import (
    DISCOVERY_INTERVAL_SECONDS,
    HOOK_UDP_HOST,
    HOOK_UDP_PORT,
    HTTP_HOST,
    HTTP_PORT,
    ORCA_DISCOVERY_INTERVAL_SECONDS,
    RUN_STALE_SECONDS,
    SETTINGS_FILE,
    SIMULATOR_DIR,
    STATE_DIR,
    STATE_FILE,
    STATUS_DONE,
    STATUS_ERR,
    STATUS_IDLE,
    STATUS_RUN,
    STATUS_SWARM,
    STATUS_WAIT,
)
from .dial_renderer import render_dial_frames, sector_index_from_point
from .models import OrbitStateEngine, SessionRecord, clean_title
from .orca_discovery import OrcaLocalDiscovery, is_orca_running
from .terminal_bridge import TerminalBridge, _ax_trusted
from .thin_bridge import ThinDisplayBridge

TOOL_LABEL_CN = {
    "run_command": "正在执行命令",
    "execute": "正在执行命令",
    "read_file": "正在阅读文件",
    "write_file": "正在写入文件",
    "edit_file": "正在修改代码",
    "search_web": "正在联网检索",
    "ask_question": "等你回答选择题",
    "invoke_subagent": "子代理并行执行",
    "swarm": "多代理协同中",
    "call_mcp_tool": "正在调用工具",
    "generate_image": "正在生成图片",
}


class OrbitDaemon:
    """统一管理会话状态、双终端直达、CoreGraphics 高清渲染与 C152 推帧桥。"""

    def __init__(self, http_port: int = HTTP_PORT, udp_port: int = HOOK_UDP_PORT) -> None:
        self.http_port = http_port
        self.udp_port = udp_port
        self.engine = OrbitStateEngine()
        self.discovery = AgyLocalDiscovery()
        self.orca = OrcaLocalDiscovery()
        self.terminals = TerminalBridge()
        self.display = ThinDisplayBridge(
            on_input=self.handle_hardware_input,
            on_device_state=self._on_device_state,
        )
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._sse_clients: list[queue.Queue[str]] = []
        self._events_log: deque[dict[str, Any]] = deque(maxlen=20)
        self._last_broadcast_sig = ""
        self._last_render_key = ""
        self._last_render_ts = 0.0
        self._frame_seq = 0
        self._upright_jpg = b""
        self._device_jpg = b""
        self._slot_render_cache: dict[str, tuple[bytes, bytes]] = {}
        self._focus_feedback_until = 0.0
        self._focus_feedback_key = ""
        self._focus_feedback_text = ""
        self._last_manual_nav_ts = 0.0
        self._last_alert_buzz_ts = 0.0
        self._orca_native_to_key: dict[str, str] = {}
        self._orca_child_to_parent: dict[str, str] = {}
        self._orca_pane_to_key: dict[str, str] = {}
        self._orca_seen_keys: set[str] = set()
        self._orca_last_poll_ts: float = 0.0
        self._orca_running: bool = False
        self._orca_poll_hint: bool = False
        self._orca_cli_polls: int = 0
        self._haptic_mode = "normal"  # normal: 完成轻单震+急事双震 | urgent: 仅等回复/报错 | silent: 静音
        self._httpd: ThreadingHTTPServer | None = None
        self._load_settings()

    def _record_event(self, kind: str, detail: str) -> None:
        self._events_log.appendleft({"ts": time.strftime("%H:%M:%S"), "kind": kind, "detail": detail})

    def _load_settings(self) -> None:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        if SETTINGS_FILE.is_file():
            try:
                cfg = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
                if isinstance(cfg, dict):
                    if "autoTabTitles" in cfg:
                        self.engine.auto_tab_titles = bool(cfg["autoTabTitles"])
                    if cfg.get("hapticMode") in ("normal", "urgent", "silent"):
                        self._haptic_mode = str(cfg["hapticMode"])
            except Exception:
                pass

    def _save_settings(self) -> None:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        try:
            SETTINGS_FILE.write_text(
                json.dumps(
                    {
                        "autoTabTitles": self.engine.auto_tab_titles,
                        "hapticMode": self._haptic_mode,
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
        except OSError:
            pass

    def _on_device_state(self, info: dict[str, Any]) -> None:
        was_conn = bool(self.engine.device_info.get("connected"))
        with self._lock:
            self.engine.device_info.update(info)
            now_conn = bool(self.engine.device_info.get("connected"))
        if now_conn and not was_conn:
            self._record_event("device", f"C152 已连接 ({info.get('port', '')})")
            self._refresh_frame_and_broadcast(force_frame=True)
        else:
            self._refresh_frame_and_broadcast(force_frame=False)

    def handle_hardware_input(self, evt: dict[str, Any]) -> None:
        """统一处理来自 C152 的原始按键 (K L / K R) 和触摸 (T ex ey sx sy ms [local_slot])。"""
        kind = evt.get("kind")
        local_slot = evt.get("local_slot")
        if kind == "key":
            key = evt.get("key")
            self._last_manual_nav_ts = time.time()
            if isinstance(local_slot, int):
                snap = self.snapshot()
                sessions = snap.get("allSessions") or []
                if 0 <= local_slot < len(sessions):
                    label = "左键 → 秒切" if key == "L" else "右键 → 秒切"
                    self._record_event("key", f"{label} #{local_slot + 1} · {sessions[local_slot]['title']}")
                    self.handle_action({"op": "select", "key": sessions[local_slot]["key"]})
                    return
            if key == "L":
                self._record_event("key", "左键 → 往前切")
                self.handle_action({"op": "cycle", "dir": 1})
            elif key == "R":
                self._record_event("key", "右键 → 往后切")
                self.handle_action({"op": "cycle", "dir": -1})
            return
        if kind == "touch":
            self.handle_touch(
                int(evt.get("ex", 233)),
                int(evt.get("ey", 233)),
                int(evt.get("sx", 233)),
                int(evt.get("sy", 233)),
                int(evt.get("ms", 0)),
                local_slot=local_slot if isinstance(local_slot, int) else None,
            )

    def handle_touch(self, ex: int, ey: int, sx: int, sy: int, ms: int = 0, local_slot: int | None = None) -> dict[str, Any]:
        """Mac 端统一触控判定（真机 C152 与浏览器 466×466 画面完全共用此逻辑，零偏差）：
        1. 待机表盘态：任意轻点唤醒返回焦点大卡；
        2. 360° 外圈边缘环形选区（r >= 158px）：点哪块边缘弧线，立刻预览对应窗口！绝不误触发滑动；
        3. 内圈顶部时间区（y < 118）：切换待机纯时钟表盘；
        4. 内圈中央卡片 /「直达终端」按钮：一按直达对应 Mac 终端分屏。
        """
        dx = ex - sx
        dy = ey - sy
        self._last_manual_nav_ts = time.time()
        print(f"[touch] ({sx},{sy})->({ex},{ey}) dx={dx} dy={dy} ms={ms}", flush=True)

        snap = self.snapshot()
        # 1. 待机表盘态：任意轻点唤醒回到焦点大卡
        if snap["mode"] == "clock":
            self._record_event("touch", f"表盘轻点 ({ex},{ey}) → 返回焦点卡")
            if snap["demoPreset"] == "clock":
                return self.handle_action({"op": "set_demo", "preset": "live"})
            return self.handle_action({"op": "toggle_clock"})

        # 2. 外圈 360° 边缘直选：点哪段边缘弧线就立刻切出对应窗口（不受滑动手势干扰）
        sessions = snap.get("allSessions") or []
        sector = sector_index_from_point(ex, ey, len(sessions))
        if sector is not None and sector < len(sessions):
            target = sessions[sector]
            self._record_event("touch", f"边缘直选 #{sector + 1}/{min(len(sessions), 12)} → {target['title']}")
            return self.handle_action({"op": "select", "key": target["key"]})

        # 3. 内圈中央大幅横滑（兜底兼容，但不抢占外圈点选）
        if abs(dx) >= 64 and abs(dx) > abs(dy) * 1.35:
            direction = 1 if dx < 0 else -1
            self._record_event("touch", f"内圈左滑 ({dx}px) → 下一任务" if direction > 0 else f"内圈右滑 (+{dx}px) → 上一任务")
            return self.handle_action({"op": "cycle", "dir": direction})

        # 4. 内圈顶部时间与电量区 (y < 118)：切换待机表盘
        if ey < 118:
            self._record_event("touch", f"时间区轻点 ({ex},{ey}) → 切换表盘")
            return self.handle_action({"op": "toggle_clock"})

        # 5. 内圈中央焦点卡 + 主操作按钮：一按直达对应终端
        self._record_event("touch", f"轻点焦点卡 ({ex},{ey}) → 直达终端")
        return self.handle_action({"op": "focus"})

    def _user_idle_seconds(self) -> float:
        """读取 macOS 键鼠空闲时长（秒）：人离开电脑 >25s 时，即使焦点还停在原窗口也正常震动提醒。"""
        if Quartz is None:
            return 0.0
        try:
            return float(
                Quartz.CGEventSourceSecondsSinceLastEventType(
                    Quartz.kCGEventSourceStateCombinedSessionState,
                    Quartz.kCGAnyInputEventType,
                )
            )
        except Exception:
            return 0.0

    def _evaluate_buzz(self, buzz_req: tuple[int, int, int, int, str] | None, actively_watching: bool, ts: float) -> bool:
        if not buzz_req or actively_watching or self._haptic_mode == "silent":
            return False
        _, _, _, _, prio = buzz_req
        if prio != "urgent" and self._haptic_mode != "normal":
            return False
        # 紧急事件（等回复/报错）冷却 2.5 秒，普通完成冷却 6 秒，防多代理连环轰炸
        cooldown = 2.5 if prio == "urgent" else 6.0
        if (ts - self._last_alert_buzz_ts) >= cooldown:
            self._last_alert_buzz_ts = ts
            return True
        return False

    def apply_hook_event(self, payload: dict[str, Any], now: float | None = None) -> dict[str, Any]:
        ts = now if now is not None else time.time()
        event = str(payload.get("event") or "")
        conv_id = str(payload.get("conversationId") or "").strip()
        root_conv_id = str(payload.get("rootConversationId") or "").strip()
        tty = str(payload.get("tty") or "").strip()
        pid = int(payload.get("agyPid") or 0)
        tool_name = str(payload.get("toolName") or "").strip()
        tool_err = str(payload.get("toolError") or "").strip()
        term_reason = str(payload.get("terminationReason") or "").strip()
        fully_idle = payload.get("fullyIdle")
        last_input = str(payload.get("lastUserInput") or "").strip()
        model_name = str(payload.get("modelName") or "").strip()
        cwd = str(payload.get("cwd") or "").strip()
        orca_pane_key = str(payload.get("orcaPaneKey") or "").strip()
        orca_term_handle = str(payload.get("orcaTerminalHandle") or "").strip()
        is_orca_hook = bool(
            payload.get("isOrca")
            or payload.get("orcaStructured")
            or orca_pane_key
            or orca_term_handle
        )

        if not conv_id and not tty:
            return {"ok": False, "reason": "missing_id"}

        # 最佳震动方案：(intensity, ms, count, gap_ms, priority)
        # 盲摸一秒分辨三档：交付完成=极轻单拍(1下) | 等你回答=轻快双拍(2下) | 报错停住=沉稳三拍(3下)
        buzz_req: tuple[int, int, int, int, str] | None = None
        idle_secs = self._user_idle_seconds()
        with self._lock:
            # 1) Orca 子代理事件自动折叠回父会话，绝不冒出孤儿「未命名会话」卡
            parent_key = self._orca_child_to_parent.get(conv_id, "")
            if not parent_key and root_conv_id and conv_id and root_conv_id != conv_id:
                parent_key = self._orca_native_to_key.get(root_conv_id) or root_conv_id
            if parent_key:
                parent_rec = self.engine.sessions.get(parent_key)
                if parent_rec is not None:
                    parent_rec.last_event_at = ts
                    parent_rec.last_seen_at = ts
                    if parent_rec.status == STATUS_RUN and event in ("PreInvocation", "PreToolUse"):
                        parent_rec.status = STATUS_SWARM
                        parent_rec.subagent_count = max(1, parent_rec.subagent_count)
                        parent_rec.subtitle = f"{parent_rec.subagent_count} 个子代理并行"
                    return {"ok": True, "key": parent_rec.key, "status": parent_rec.status, "buzzed": False, "subagent": True}
                return {"ok": True, "ignored": "subagent", "buzzed": False}

            # 2) 将 Orca 主对话的 Antigravity conversationId 精准路由到同一张 orca:<sid> 卡片
            explicit_key = ""
            if conv_id:
                explicit_key = self._orca_native_to_key.get(conv_id, "")
            if not explicit_key and orca_pane_key:
                explicit_key = self._orca_pane_to_key.get(orca_pane_key, "")
            if not explicit_key and (not tty) and conv_id and (is_orca_hook or self._orca_running):
                looked = self.orca.lookup_orca_key_by_native_id(conv_id)
                if looked:
                    self._orca_native_to_key[conv_id] = looked
                    explicit_key = looked
                elif not self.orca.has_orca_session_marker(conv_id):
                    # 无 tty 且既不在 Orca 会话表又无 orca-sessions 标记 → Orca 内部子代理，直接跳过防污染表盘
                    return {"ok": True, "ignored": "orca_subagent", "buzzed": False}

            rec = self._find_or_create_session(
                conv_id=conv_id,
                tty=tty,
                pid=pid,
                ts=ts,
                explicit_key=explicit_key,
            )
            rec.alive = True
            rec.last_event_at = ts
            rec.last_seen_at = ts
            if explicit_key.startswith("orca:") or is_orca_hook:
                rec.terminal_app = "orca"
                if explicit_key.startswith("orca:") and not rec.orca_session_id:
                    rec.orca_session_id = explicit_key[5:]
                if not rec.orca_kind:
                    rec.orca_kind = "terminal" if orca_term_handle else "chat"
                if orca_term_handle:
                    rec.terminal_id = orca_term_handle
                if orca_pane_key:
                    rec.orca_pane_key = orca_pane_key
                if not rec.orca_agent_type:
                    rec.orca_agent_type = "antigravity"
                if rec.key not in self._orca_seen_keys:
                    self._orca_poll_hint = True
            if model_name:
                rec.model_name = model_name
            if cwd:
                rec.cwd = cwd

            ann_title = read_annotation_title(rec.conversation_id) if rec.conversation_id else ""
            if ann_title:
                rec.title = ann_title
            elif last_input and (not rec.title or rec.title == "未命名会话"):
                rec.title = clean_title(last_input, max_chars=24)

            prev_status = rec.status
            trigger_alert = False
            # 人在电脑前且正看着该窗口才视作“已盯屏”；若离开键鼠 >25s，照常提醒不漏事
            actively_watching = rec.is_foreground and (idle_secs < 25.0)

            if event == "SessionStart":
                rec.status = STATUS_IDLE
                rec.subtitle = "新会话已就绪"
            elif event == "PreInvocation":
                rec.status = STATUS_SWARM if rec.subagent_count > 0 else STATUS_RUN
                rec.subtitle = f"{rec.subagent_count} 个子代理协同" if rec.subagent_count > 0 else "正在思考…"
            elif event == "PreToolUse":
                rec.active_tool = tool_name
                if tool_name == "ask_question":
                    rec.status = STATUS_WAIT
                    rec.subtitle = "等你回答选择题"
                    trigger_alert = True
                    # 等你拍板：清晰轻快双拍（哒-哒）
                    buzz_req = (115, 38, 2, 90, "urgent")
                elif tool_name in ("invoke_subagent", "swarm"):
                    rec.subagent_count = max(1, rec.subagent_count + 1)
                    rec.status = STATUS_SWARM
                    rec.subtitle = f"{rec.subagent_count} 个子代理并行"
                else:
                    rec.status = STATUS_SWARM if rec.subagent_count > 0 else STATUS_RUN
                    rec.subtitle = TOOL_LABEL_CN.get(tool_name, f"执行 {tool_name}" if tool_name else "处理中…")
            elif event == "PostToolUse":
                if tool_name == "ask_question":
                    rec.active_tool = ""
                    rec.status = STATUS_RUN
                    rec.subtitle = "已收到选择，继续处理"
                elif tool_err:
                    # 瞬时工具报错通常会被 agent 自动重试修复，只更新提示，绝不瞎震动/抢屏
                    rec.status = STATUS_SWARM if rec.subagent_count > 0 else STATUS_RUN
                    rec.subtitle = "工具返回异常，处理中…"
                else:
                    rec.status = STATUS_SWARM if rec.subagent_count > 0 else STATUS_RUN
                    rec.subtitle = "整理工具结果…"
            elif event == "PostInvocation":
                rec.status = STATUS_SWARM if rec.subagent_count > 0 else STATUS_RUN
                rec.subtitle = "正在收尾…"
            elif event == "Stop":
                rec.active_tool = ""
                if term_reason == "ERROR" or tool_err:
                    rec.subagent_count = 0
                    rec.status = STATUS_ERR
                    rec.subtitle = clean_title(tool_err or "本轮执行出错", max_chars=18)
                    trigger_alert = True
                    # 真正报错停住：沉稳三连短重拍（哒-哒-哒，一摸即知出错）
                    buzz_req = (145, 52, 3, 85, "urgent")
                elif term_reason == "USER_CANCELED":
                    rec.subagent_count = 0
                    rec.status = STATUS_IDLE
                    rec.subtitle = "已取消，当前待命"
                elif fully_idle is False:
                    rec.status = STATUS_SWARM
                    rec.subtitle = "后台子代理运行中"
                else:
                    rec.subagent_count = 0
                    rec.status = STATUS_DONE
                    rec.unread_done = not actively_watching
                    rec.subtitle = "已交付，等你验收"
                    trigger_alert = not actively_watching
                    # 后台交付完成：极轻单拍（轻嗒一下，不惊扰）
                    buzz_req = (80, 28, 1, 80, "normal")

            if rec.status != prev_status:
                rec.state_changed_at = ts

            should_buzz = self._evaluate_buzz(buzz_req, actively_watching, ts)

            if trigger_alert:
                self.engine.trigger_alert(rec, ts)
                # 若 Oscar 刚手动翻页 8 秒内，或正在电脑前盯屏，不强行抢切卡片
                if (ts - self._last_manual_nav_ts) > 8.0 and not actively_watching:
                    self.engine.selected_key = rec.key
                self._record_event("hook", f"{clean_title(rec.title, 10)} → {rec.subtitle}")

        if should_buzz and buzz_req:
            self.display.request_haptic(buzz_req[0], buzz_req[1], buzz_req[2], buzz_req[3])
        # 仅在 vis_sig 实际发生变化时才重绘推帧，避免高频工具调用无谓递增 frameSeq
        self._refresh_frame_and_broadcast(force_frame=False)
        return {"ok": True, "key": rec.key, "status": rec.status, "buzzed": should_buzz}

    def _find_or_create_session(
        self,
        conv_id: str,
        tty: str,
        pid: int,
        ts: float,
        explicit_key: str = "",
    ) -> SessionRecord:
        if explicit_key and explicit_key in self.engine.sessions:
            rec = self.engine.sessions[explicit_key]
            if conv_id and not rec.conversation_id:
                rec.conversation_id = conv_id
            if tty:
                rec.tty = tty
            if pid:
                rec.pid = pid
            return rec

        if conv_id and conv_id in self.engine.sessions:
            rec = self.engine.sessions[conv_id]
            if explicit_key and explicit_key != conv_id:
                del self.engine.sessions[conv_id]
                rec.key = explicit_key
                self.engine.sessions[explicit_key] = rec
                if self.engine.selected_key == conv_id:
                    self.engine.selected_key = explicit_key
            if tty:
                rec.tty = tty
            if pid:
                rec.pid = pid
            return rec

        if tty:
            for existing_key, existing in list(self.engine.sessions.items()):
                if existing.tty == tty:
                    target_key = explicit_key or conv_id
                    if target_key and existing_key != target_key:
                        del self.engine.sessions[existing_key]
                        existing.key = target_key
                        if conv_id:
                            existing.conversation_id = conv_id
                        self.engine.sessions[target_key] = existing
                        if self.engine.selected_key == existing_key:
                            self.engine.selected_key = target_key
                    if pid:
                        existing.pid = pid
                    return existing

        key = explicit_key or conv_id or f"tty:{tty}"
        rec = SessionRecord(
            key=key,
            conversation_id=conv_id,
            pid=pid,
            tty=tty,
            started_at=ts,
            state_changed_at=ts,
            last_event_at=ts,
            last_seen_at=ts,
        )
        self.engine.sessions[key] = rec
        return rec

    def sync_orca_sessions(self, parsed: dict[str, Any], now: float | None = None) -> list[tuple[int, int, int, int]]:
        """把 Orca 巡检快照与内存会话状态机合并，处理去重、子代理清理和非 Hook 代理的震动提醒。"""
        ts = now if now is not None else time.time()
        idle_secs = self._user_idle_seconds()
        buzz_queue: list[tuple[int, int, int, int]] = []

        with self._lock:
            self._orca_running = bool(parsed.get("running", True))
            self._orca_native_to_key = dict(parsed.get("native_to_orca") or {})
            self._orca_child_to_parent = dict(parsed.get("child_to_parent") or {})
            self._orca_pane_to_key = dict(parsed.get("pane_to_orca") or {})

            # 清理先前尚未识别前混入的 Orca 子代理孤儿卡片
            for child_id in list(self._orca_child_to_parent.keys()):
                if child_id in self.engine.sessions and not self.engine.sessions[child_id].tty:
                    del self.engine.sessions[child_id]

            seen_orca: set[str] = set()
            for item in parsed.get("sessions") or []:
                orca_key = str(item.get("key") or "")
                if not orca_key:
                    continue
                seen_orca.add(orca_key)
                native_id = str(item.get("conversation_id") or "")

                # 若此前 Hook 先用 native_id 建了临时卡片，这里平滑合并进 orca:<sid>，保证零重复
                if native_id and native_id in self.engine.sessions and native_id != orca_key:
                    old = self.engine.sessions.pop(native_id)
                    if orca_key not in self.engine.sessions:
                        old.key = orca_key
                        self.engine.sessions[orca_key] = old
                    else:
                        cur = self.engine.sessions[orca_key]
                        if old.tty and not cur.tty:
                            cur.tty = old.tty
                        if old.pid and not cur.pid:
                            cur.pid = old.pid
                    if self.engine.selected_key == native_id:
                        self.engine.selected_key = orca_key

                is_new = orca_key not in self.engine.sessions
                rec = self.engine.sessions.get(orca_key)
                if rec is None:
                    rec = SessionRecord(
                        key=orca_key,
                        conversation_id=native_id,
                        terminal_app="orca",
                        started_at=float(item.get("state_started_at") or ts),
                        state_changed_at=float(item.get("state_started_at") or ts),
                        last_event_at=float(item.get("updated_at") or ts),
                        last_seen_at=ts,
                    )
                    self.engine.sessions[orca_key] = rec

                rec.alive = True
                rec.terminal_app = "orca"
                rec.last_seen_at = ts
                if native_id:
                    rec.conversation_id = native_id
                rec.orca_session_id = str(item.get("orca_session_id") or "")
                rec.orca_kind = str(item.get("orca_kind") or "chat")
                rec.orca_agent_type = str(item.get("orca_agent_type") or "")
                rec.orca_worktree_id = str(item.get("orca_worktree_id") or "")
                rec.orca_worktree_selector = str(item.get("orca_worktree_selector") or "")
                rec.orca_workspace_kind = str(item.get("orca_workspace_kind") or "")
                rec.orca_workspace_name = str(item.get("orca_workspace_name") or "")
                rec.orca_bot_name = str(item.get("orca_bot_name") or "")
                rec.orca_tab_title = str(item.get("orca_tab_title") or "")
                rec.orca_pane_key = str(item.get("orca_pane_key") or "")
                rec.orca_is_active_ws = bool(item.get("orca_is_active_ws"))
                if item.get("terminal_id"):
                    rec.terminal_id = str(item["terminal_id"])
                if item.get("cwd"):
                    rec.cwd = str(item["cwd"])
                if int(item.get("slot_order") or 0) > 0:
                    rec.slot_order = int(item["slot_order"])
                if item.get("title"):
                    rec.title = str(item["title"])

                orca_state = str(item.get("orca_state") or "idle")
                unread = bool(item.get("unread"))
                sub_cnt = int(item.get("active_subagents") or 0)
                tool_name = str(item.get("tool_name") or "")
                prev_status = rec.status
                actively_watching = rec.is_foreground and (idle_secs < 25.0)
                new_status = prev_status
                trigger_alert = False
                buzz_req: tuple[int, int, int, int, str] | None = None

                if orca_state == "waiting":
                    new_status = STATUS_WAIT
                    rec.subtitle = "等你回复或审批"
                    rec.last_event_at = ts
                    if not is_new and prev_status != STATUS_WAIT:
                        trigger_alert = True
                        buzz_req = (115, 38, 2, 90, "urgent")
                elif orca_state == "error":
                    rec.subagent_count = 0
                    rec.active_tool = ""
                    new_status = STATUS_ERR
                    rec.subtitle = "执行出现异常"
                    rec.last_event_at = ts
                    if not is_new and prev_status != STATUS_ERR:
                        trigger_alert = True
                        buzz_req = (145, 52, 3, 85, "urgent")
                elif orca_state in ("working", "swarm"):
                    rec.last_event_at = ts
                    # 保护 Antigravity Hook 刚标上的 ask_question 待答状态，不被 Orca 短暂 working 盖掉
                    if rec.status == STATUS_WAIT and rec.active_tool == "ask_question":
                        new_status = STATUS_WAIT
                    else:
                        rec.subagent_count = sub_cnt
                        new_status = STATUS_SWARM if sub_cnt > 0 else STATUS_RUN
                        if sub_cnt > 0:
                            rec.subtitle = f"{sub_cnt} 个子代理并行"
                        elif (rec.status != new_status) or (not rec.subtitle) or (rec.orca_agent_type != "antigravity"):
                            rec.subtitle = TOOL_LABEL_CN.get(tool_name, "正在处理任务")
                elif orca_state == "interrupted":
                    rec.subagent_count = 0
                    rec.active_tool = ""
                    new_status = STATUS_IDLE
                    rec.subtitle = "已取消，当前待命"
                elif orca_state == "done":
                    rec.subagent_count = 0
                    rec.active_tool = ""
                    if is_new:
                        new_status = STATUS_DONE if unread else STATUS_IDLE
                        rec.unread_done = unread
                        rec.subtitle = "已交付，等你验收" if unread else "当前待命"
                    elif prev_status in (STATUS_RUN, STATUS_SWARM, STATUS_WAIT):
                        new_status = STATUS_DONE
                        rec.unread_done = not actively_watching
                        rec.subtitle = "已交付，等你验收"
                        rec.last_event_at = ts
                        if not actively_watching:
                            trigger_alert = True
                            buzz_req = (80, 28, 1, 80, "normal")
                    elif prev_status == STATUS_IDLE and unread:
                        new_status = STATUS_DONE
                        rec.unread_done = True
                        rec.subtitle = "有未读回复"
                    else:
                        # 保留 STATUS_DONE / STATUS_ERR / STATUS_IDLE，等待聚焦或下一轮开启
                        new_status = prev_status
                else:
                    rec.subagent_count = 0
                    if is_new:
                        new_status = STATUS_IDLE
                        rec.subtitle = "当前待命"

                if new_status != prev_status:
                    rec.status = new_status
                    rec.state_changed_at = float(item.get("state_started_at") or ts) if is_new else ts

                if not is_new:
                    if self._evaluate_buzz(buzz_req, actively_watching, ts) and buzz_req:
                        buzz_queue.append(buzz_req[:4])
                    if trigger_alert:
                        self.engine.trigger_alert(rec, ts)
                        if (ts - self._last_manual_nav_ts) > 8.0 and not actively_watching:
                            self.engine.selected_key = rec.key
                        self._record_event("orca", f"{clean_title(rec.title, 10)} → {rec.subtitle}")

            self._orca_seen_keys = seen_orca

            # 移除已被用户关闭或退出 Orca 的纯 Orca 对话卡片
            for key, rec in list(self.engine.sessions.items()):
                if rec.terminal_app == "orca" and (not rec.tty) and key not in seen_orca:
                    del self.engine.sessions[key]

        return buzz_queue

    def poll_local_sessions(self) -> None:
        discovered = self.discovery.scan()
        proc_table = self.discovery.last_proc_table
        now = time.time()

        # 基于进程表与 DB/WAL 变更触发 Orca CLI 巡检（空闲零拉起，彻底消除每 3 秒 114 MB 子进程风暴）
        orca_parsed = None
        orca_alive = is_orca_running(proc_table)
        if not orca_alive:
            if self._orca_running or self._orca_seen_keys:
                orca_parsed = self.orca.scan(proc_table=proc_table)
                self._orca_last_poll_ts = now
                self._orca_poll_hint = False
        else:
            with self._lock:
                has_active_orca = any(
                    s.terminal_app == "orca" and s.status in (STATUS_RUN, STATUS_SWARM, STATUS_WAIT)
                    for s in self.engine.sessions.values()
                )
                hint = self._orca_poll_hint
            if self.orca.should_poll_cli(
                now=now,
                last_poll_ts=self._orca_last_poll_ts,
                has_active_orca=has_active_orca,
                force_hint=hint,
            ):
                orca_parsed = self.orca.scan(proc_table=proc_table)
                self._orca_last_poll_ts = time.time()
                self._orca_poll_hint = False
                self._orca_cli_polls += 1

        buzz_queue: list[tuple[int, int, int, int]] = []
        if orca_parsed is not None:
            buzz_queue = self.sync_orca_sessions(orca_parsed, now=now)

        with self._lock:
            seen_keys: set[str] = set(self._orca_seen_keys)
            for item in discovered:
                conv_id = item["conversation_id"]
                explicit_key = self._orca_native_to_key.get(conv_id, "") if conv_id else ""
                rec = self._find_or_create_session(
                    conv_id=conv_id,
                    tty=item["tty"],
                    pid=item["pid"],
                    ts=now,
                    explicit_key=explicit_key,
                )
                rec.alive = True
                rec.pid = item["pid"]
                rec.tty = item["tty"]
                rec.terminal_app = item["terminal_app"]
                rec.last_seen_at = now
                if item["title"]:
                    rec.title = item["title"]
                if rec.status == STATUS_RUN and (now - rec.last_event_at) > RUN_STALE_SECONDS:
                    rec.status = STATUS_IDLE
                    rec.subtitle = "当前待命"
                    rec.state_changed_at = now
                seen_keys.add(rec.key)

            for key, rec in list(self.engine.sessions.items()):
                if key not in seen_keys and (now - rec.last_event_at) > 20:
                    del self.engine.sessions[key]

            alive_list = [s for s in self.engine.sessions.values() if s.alive]

        self.terminals.sync_bindings_and_titles(
            alive_list,
            auto_tab_titles=self.engine.auto_tab_titles,
            proc_table=proc_table,
        )

        with self._lock:
            for rec in self.engine.sessions.values():
                if rec.is_foreground and rec.status == STATUS_DONE:
                    self.engine.mark_focused(rec.key)

        for intensity, dur_ms, count, gap_ms in buzz_queue:
            self.display.request_haptic(intensity, dur_ms, count, gap_ms)

        self._refresh_frame_and_broadcast(force_frame=False)

    def handle_action(self, action: dict[str, Any]) -> dict[str, Any]:
        op = str(action.get("op") or "").strip()
        result: dict[str, Any] = {"ok": True, "op": op}

        with self._lock:
            if op == "select":
                rec = (
                    self.engine.select_key(str(action["key"]))
                    if "key" in action
                    else self.engine.select_slot(int(action.get("slot", 0)))
                )
                result["selected"] = rec.key if rec else ""
            elif op == "focus":
                if "key" in action:
                    rec = self.engine.select_key(str(action["key"]))
                elif "slot" in action:
                    rec = self.engine.select_slot(int(action.get("slot", 0)))
                else:
                    rec = self.engine.select_key(self.engine.selected_key)
                if rec:
                    self.engine.mark_focused(rec.key)
                    if self.engine.demo_preset == "live":
                        with _autorelease_pool():
                            ok, msg = self.terminals.focus_session(rec)
                        result["focused"] = ok
                        result["message"] = f"{clean_title(rec.title, 12)} · {msg}"
                        self._record_event("focus", result["message"])
                        self._focus_feedback_key = rec.key
                        ok_label = "✓ 已直达 Orca" if rec.terminal_app == "orca" else "✓ 已直达终端"
                        self._focus_feedback_text = ok_label if ok else "未找到窗口"
                        self._focus_feedback_until = time.time() + 1.4
                        # 手表触摸本身已有轻触反馈，不再补发二次远程震动
                        threading.Timer(1.5, lambda: self._refresh_frame_and_broadcast(force_frame=False)).start()
                    else:
                        result["focused"] = True
                        result["message"] = f"演示态已聚焦「{rec.title}」"
                else:
                    result["ok"] = False
                    result["message"] = "未找到目标会话"
            elif op == "cycle":
                rec = self.engine.cycle_selection(int(action.get("dir", 1)))
                result["selected"] = rec.key if rec else ""
            elif op == "jump_urgent":
                urgent = self.engine.most_urgent_session()
                rec = None
                if urgent and urgent.status in (STATUS_WAIT, STATUS_ERR, STATUS_DONE):
                    rec = urgent
                elif self.engine.selected_key:
                    rec = self.engine.select_key(self.engine.selected_key)
                if rec is None:
                    rec = urgent
                if rec:
                    self.engine.select_key(rec.key)
                    self.engine.mark_focused(rec.key)
                    if self.engine.demo_preset == "live":
                        with _autorelease_pool():
                            ok, msg = self.terminals.focus_session(rec)
                        result["focused"] = ok
                        result["message"] = f"{clean_title(rec.title, 12)} · {msg}"
                        self._record_event("focus", result["message"])
                    else:
                        result["focused"] = True
                        result["message"] = f"演示态直达「{rec.title}」"
                else:
                    result["ok"] = False
                    result["message"] = "当前没有活跃会话"
            elif op == "page":
                page = self.engine.turn_page(int(action.get("dir", 1)))
                result["page"] = page
            elif op == "ack_alert":
                self.engine.ack_alert()
            elif op == "toggle_clock":
                self.engine.force_clock = not self.engine.force_clock
                result["forceClock"] = self.engine.force_clock
            elif op == "set_demo":
                preset = str(action.get("preset") or "live")
                if preset in ("live", "busy", "alert", "clock"):
                    self.engine.demo_preset = preset
                    self.engine.force_clock = preset == "clock"
                    if preset != "alert":
                        self.engine.ack_alert()
                    self.engine.page = 0
                    self.engine.selected_key = ""
                    result["preset"] = preset
                    self._record_event("mode", f"切换预设 → {preset}")
                else:
                    result["ok"] = False
            elif op == "toggle_tab_titles":
                self.engine.auto_tab_titles = (
                    bool(action["enabled"]) if "enabled" in action else (not self.engine.auto_tab_titles)
                )
                self._save_settings()
                result["autoTabTitles"] = self.engine.auto_tab_titles
            elif op == "set_haptic_mode":
                mode = str(action.get("mode") or "")
                if mode in ("normal", "urgent", "silent"):
                    self._haptic_mode = mode
                    self._save_settings()
                    result["hapticMode"] = mode
                    self._record_event("mode", f"震动模式 → {mode}")
                else:
                    result["ok"] = False
            else:
                result["ok"] = False
                result["message"] = f"未知指令: {op}"

        self._refresh_frame_and_broadcast(force_frame=True)
        return result

    def _attach_runtime_meta(self, snap: dict[str, Any], now: float) -> dict[str, Any]:
        snap["frameSeq"] = self._frame_seq
        snap["recentEvents"] = list(self._events_log)
        snap["hapticMode"] = self._haptic_mode
        if now < self._focus_feedback_until and self._focus_feedback_key == snap.get("selectedKey"):
            snap["focusFeedback"] = self._focus_feedback_text
        else:
            snap["focusFeedback"] = ""
        return snap

    def snapshot(self) -> dict[str, Any]:
        now = time.time()
        with self._lock:
            snap = self.engine.build_snapshot(now)
            return self._attach_runtime_meta(snap, now)

    def _card_sub_for_watch(self, item: dict[str, Any]) -> str:
        """运行/并行态在手表底图上使用稳定副标题，避免每调一次工具就作废全部 PSRAM 槽卡住动画。"""
        st = int(item.get("st") or 6)
        if st == STATUS_RUN:
            return "后台执行中"
        if st == STATUS_SWARM:
            ag = int(item.get("agents") or 0)
            return f"{ag} 个子代理并行" if ag > 0 else "子代理并行中"
        return str(item.get("sub") or "")

    def _visual_signature(self, snap: dict[str, Any], now: float) -> str:
        """决定是否需要更新手表画面（运行中不再因高频工具名抖动反复推图；状态/标题/电量/分钟变化立即更新）。"""
        minute_bucket = int(now // 60)
        clock_bucket = int(now // 15) if snap["mode"] == "clock" else minute_bucket
        items_sig = [
            (s["key"], s["st"], s["title"], self._card_sub_for_watch(s), s["term"])
            for s in snap.get("allSessions", [])[:12]
        ]
        dev = snap.get("device") or {}
        return json.dumps(
            [
                snap["mode"],
                snap["selectedKey"],
                snap.get("focusFeedback") or "",
                snap["busy"],
                snap["attention"],
                snap["total"],
                dev.get("batt"),
                bool(dev.get("chg")),
                minute_bucket,
                clock_bucket,
                items_sig,
            ],
            ensure_ascii=False,
            separators=(",", ":"),
        )

    def _refresh_frame_and_broadcast(self, force_frame: bool = False) -> None:
        now = time.time()
        with self._lock:
            snap = self._attach_runtime_meta(self.engine.build_snapshot(now), now)
            vis_sig = self._visual_signature(snap, now)
            need_render = force_frame or not self._upright_jpg or (vis_sig != self._last_render_key)

        if need_render:
            try:
                sessions = (snap.get("allSessions") or [])[:12]
                minute_bucket = int(now // 60)
                dev = snap.get("device") or {}
                # 外圈公共签名只包含全局时间/电量与各槽 (key, st)，绝不混入其他槽的副标题或标题！
                outer_sig = json.dumps(
                    [
                        minute_bucket,
                        dev.get("batt"),
                        bool(dev.get("chg")),
                        snap["busy"],
                        snap["attention"],
                        len(sessions),
                        [(s["key"], s["st"]) for s in sessions],
                    ],
                    ensure_ascii=False,
                    separators=(",", ":"),
                )

                active_idx = 0
                sel_key = snap.get("selectedKey") or ""
                for idx, item in enumerate(sessions):
                    if item.get("key") == sel_key:
                        active_idx = idx
                        break

                # 按「单槽独立签名」渲染并缓存：某槽改名/变副标题时，其余槽 0 变动、0 重推！
                deck_pairs: list[tuple[bytes, bytes]] = []
                if sessions and snap["mode"] != "clock":
                    stable_sessions = [
                        {**item, "sub": self._card_sub_for_watch(item), "elapsedText": ""}
                        for item in sessions
                    ]
                    for idx, item in enumerate(stable_sessions):
                        slot_sig = f"{idx}|{outer_sig}|{item['title']}|{item['sub']}|{item['term']}|{item.get('agents', 0)}"
                        pair = self._slot_render_cache.get(slot_sig)
                        if pair is None:
                            slot_snap = dict(snap)
                            slot_snap["allSessions"] = stable_sessions
                            slot_snap["selectedKey"] = item["key"]
                            slot_snap["focusFeedback"] = ""
                            pair = render_dial_frames(slot_snap, now)
                            if len(self._slot_render_cache) >= 64:
                                self._slot_render_cache.clear()
                            self._slot_render_cache[slot_sig] = pair
                        deck_pairs.append(pair)

                is_override = (snap["mode"] == "clock") or bool(snap.get("focusFeedback")) or not deck_pairs
                if is_override:
                    upright, device = render_dial_frames(snap, now)
                else:
                    upright, device = deck_pairs[active_idx]

                with self._lock:
                    self._upright_jpg = upright
                    self._device_jpg = device
                    self._last_render_key = vis_sig
                    self._last_render_ts = now
                    self._frame_seq += 1

                status_str = "".join(str(int(s.get("st") or 6)) for s in sessions)
                if deck_pairs:
                    self.display.submit_psram_deck(
                        active_slot=active_idx,
                        slot_jpgs=[d for _, d in deck_pairs],
                        override_jpg=device if is_override else None,
                        is_clock=(snap["mode"] == "clock"),
                        force=force_frame,
                        statuses=status_str,
                    )
                else:
                    self.display.submit_psram_deck(
                        active_slot=0,
                        slot_jpgs=[],
                        override_jpg=device,
                        is_clock=(snap["mode"] == "clock"),
                        force=force_frame,
                        statuses="",
                    )
            except Exception as exc:
                self._record_event("error", f"渲染失败: {exc}")

        with self._lock:
            snap = self._attach_runtime_meta(self.engine.build_snapshot(now), now)
            payload_json = json.dumps(snap, ensure_ascii=False, separators=(",", ":"))
            if not force_frame and payload_json == self._last_broadcast_sig:
                return
            self._last_broadcast_sig = payload_json
            clients = list(self._sse_clients)

        try:
            STATE_DIR.mkdir(parents=True, exist_ok=True)
            tmp = STATE_FILE.with_suffix(".tmp")
            tmp.write_text(payload_json, encoding="utf-8")
            tmp.replace(STATE_FILE)
        except OSError:
            pass

        dead: list[queue.Queue[str]] = []
        for q in clients:
            try:
                if q.full():
                    q.get_nowait()
                q.put_nowait(payload_json)
            except Exception:
                dead.append(q)
        if dead:
            with self._lock:
                for q in dead:
                    if q in self._sse_clients:
                        self._sse_clients.remove(q)

    def _udp_loop(self) -> None:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((HOOK_UDP_HOST, self.udp_port))
        sock.settimeout(0.5)
        try:
            while not self._stop.is_set():
                try:
                    data, _ = sock.recvfrom(8192)
                except socket.timeout:
                    continue
                except OSError:
                    break
                try:
                    payload = json.loads(data.decode("utf-8"))
                    if isinstance(payload, dict):
                        with _autorelease_pool():
                            self.apply_hook_event(payload)
                except Exception:
                    continue
        finally:
            sock.close()

    def _discovery_loop(self) -> None:
        while not self._stop.is_set():
            try:
                with _autorelease_pool():
                    self.poll_local_sessions()
            except Exception:
                pass
            self._stop.wait(DISCOVERY_INTERVAL_SECONDS)

    def _make_handler(self):
        daemon = self

        class OrbitHandler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _safe_write(self, data: bytes) -> None:
                try:
                    self.wfile.write(data)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass

            def _send_json(self, code: int, obj: Any) -> None:
                body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                try:
                    self.send_response(code)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass

            def do_GET(self) -> None:  # noqa: N802
                path = urlparse(self.path).path
                if path == "/api/health":
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "service": "oscar-orbit-v2",
                            "axTrusted": _ax_trusted(),
                            "orcaRunning": daemon._orca_running,
                            "orcaCliPolls": daemon._orca_cli_polls,
                            "ts": int(time.time()),
                        },
                    )
                    return
                if path == "/api/state":
                    self._send_json(200, daemon.snapshot())
                    return
                if path == "/api/frame.jpg":
                    with daemon._lock:
                        jpg = daemon._upright_jpg
                    if not jpg:
                        daemon._refresh_frame_and_broadcast(force_frame=True)
                        with daemon._lock:
                            jpg = daemon._upright_jpg
                    self.send_response(200)
                    self.send_header("Content-Type", "image/jpeg")
                    self.send_header("Content-Length", str(len(jpg)))
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self._safe_write(jpg)
                    return
                if path == "/api/events":
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("Connection", "keep-alive")
                    self.end_headers()
                    q: queue.Queue[str] = queue.Queue(maxsize=8)
                    with daemon._lock:
                        daemon._sse_clients.append(q)
                    try:
                        initial = json.dumps(daemon.snapshot(), ensure_ascii=False, separators=(",", ":"))
                        self.wfile.write(f"data: {initial}\n\n".encode("utf-8"))
                        self.wfile.flush()
                        while not daemon._stop.is_set():
                            try:
                                msg = q.get(timeout=15.0)
                                self.wfile.write(f"data: {msg}\n\n".encode("utf-8"))
                                self.wfile.flush()
                            except queue.Empty:
                                self.wfile.write(b": keepalive\n\n")
                                self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        pass
                    finally:
                        with daemon._lock:
                            if q in daemon._sse_clients:
                                daemon._sse_clients.remove(q)
                    return

                rel = "index.html" if path in ("/", "") else path.lstrip("/")
                target = (SIMULATOR_DIR / rel).resolve()
                if not str(target).startswith(str(SIMULATOR_DIR.resolve())) or not target.is_file():
                    self._send_json(404, {"ok": False, "error": "not_found"})
                    return
                body = target.read_bytes()
                ctype = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
                if ctype.startswith("text/") or ctype == "application/javascript":
                    ctype += "; charset=utf-8"
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self._safe_write(body)

            def do_POST(self) -> None:  # noqa: N802
                path = urlparse(self.path).path
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(min(length, 65536)) if length > 0 else b"{}"
                try:
                    data = json.loads(raw.decode("utf-8"))
                except Exception:
                    self._send_json(400, {"ok": False, "error": "invalid_json"})
                    return
                if path == "/api/action":
                    self._send_json(200, daemon.handle_action(data))
                    return
                if path == "/api/touch":
                    self._send_json(
                        200,
                        daemon.handle_touch(
                            int(data.get("ex", 233)),
                            int(data.get("ey", 233)),
                            int(data.get("sx", 233)),
                            int(data.get("sy", 233)),
                            int(data.get("ms", 120)),
                        ),
                    )
                    return
                if path == "/api/hook":
                    self._send_json(200, daemon.apply_hook_event(data))
                    return
                self._send_json(404, {"ok": False, "error": "not_found"})

        return OrbitHandler

    def serve_forever(self) -> None:
        self.poll_local_sessions()
        self._refresh_frame_and_broadcast(force_frame=True)
        self.display.start()
        threading.Thread(target=self._udp_loop, name="orbit-udp", daemon=True).start()
        threading.Thread(target=self._discovery_loop, name="orbit-discovery", daemon=True).start()

        class ReusableServer(ThreadingHTTPServer):
            allow_reuse_address = True

        self._httpd = ReusableServer((HTTP_HOST, self.http_port), self._make_handler())
        print(f"[oscar-orbit-v2] listening on http://{HTTP_HOST}:{self.http_port} (UDP :{self.udp_port})", flush=True)
        try:
            self._httpd.serve_forever(poll_interval=0.4)
        finally:
            self.shutdown()

    def shutdown(self) -> None:
        self._stop.set()
        self.display.stop()
        if self._httpd:
            self._httpd.server_close()


def main() -> int:
    daemon = OrbitDaemon()

    def _sig_handler(_signum: int, _frame: Any) -> None:
        daemon.shutdown()
        raise SystemExit(0)

    signal.signal(signal.SIGINT, _sig_handler)
    signal.signal(signal.SIGTERM, _sig_handler)
    daemon.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
