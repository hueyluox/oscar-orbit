#!/usr/bin/env python3
"""Oscar Orbit v2 主守护进程：CoreGraphics 高清推帧 + 双终端精准直达 + 官方 Hooks + Web/菜单栏统一引擎。"""

from __future__ import annotations

from collections import deque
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
    import Quartz
except Exception:  # pragma: no cover
    Quartz = None  # type: ignore[assignment]

from .agy_discovery import AgyLocalDiscovery, read_annotation_title
from .config import (
    DISCOVERY_INTERVAL_SECONDS,
    HOOK_UDP_HOST,
    HOOK_UDP_PORT,
    HTTP_HOST,
    HTTP_PORT,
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
from .terminal_bridge import TerminalBridge
from .thin_bridge import ThinDisplayBridge

TOOL_LABEL_CN = {
    "run_command": "正在执行命令",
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

    def apply_hook_event(self, payload: dict[str, Any], now: float | None = None) -> dict[str, Any]:
        ts = now if now is not None else time.time()
        event = str(payload.get("event") or "")
        conv_id = str(payload.get("conversationId") or "").strip()
        tty = str(payload.get("tty") or "").strip()
        pid = int(payload.get("agyPid") or 0)
        tool_name = str(payload.get("toolName") or "").strip()
        tool_err = str(payload.get("toolError") or "").strip()
        term_reason = str(payload.get("terminationReason") or "").strip()
        fully_idle = payload.get("fullyIdle")
        last_input = str(payload.get("lastUserInput") or "").strip()
        model_name = str(payload.get("modelName") or "").strip()
        cwd = str(payload.get("cwd") or "").strip()

        if not conv_id and not tty:
            return {"ok": False, "reason": "missing_id"}

        # 最佳震动方案：(intensity, ms, count, gap_ms, priority)
        # 盲摸一秒分辨三档：交付完成=极轻单拍(1下) | 等你回答=轻快双拍(2下) | 报错停住=沉稳三拍(3下)
        buzz_req: tuple[int, int, int, int, str] | None = None
        idle_secs = self._user_idle_seconds()
        with self._lock:
            rec = self._find_or_create_session(conv_id=conv_id, tty=tty, pid=pid, ts=ts)
            rec.alive = True
            rec.last_event_at = ts
            rec.last_seen_at = ts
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

            should_buzz = False
            if buzz_req and not actively_watching and self._haptic_mode != "silent":
                _, _, _, _, prio = buzz_req
                if prio == "urgent" or self._haptic_mode == "normal":
                    # 紧急事件（等回复/报错）冷却 2.5 秒，普通完成冷却 6 秒，防多代理连环轰炸
                    cooldown = 2.5 if prio == "urgent" else 6.0
                    if (ts - self._last_alert_buzz_ts) >= cooldown:
                        self._last_alert_buzz_ts = ts
                        should_buzz = True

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

    def _find_or_create_session(self, conv_id: str, tty: str, pid: int, ts: float) -> SessionRecord:
        if conv_id and conv_id in self.engine.sessions:
            rec = self.engine.sessions[conv_id]
            if tty:
                rec.tty = tty
            if pid:
                rec.pid = pid
            return rec

        if tty:
            for existing_key, existing in list(self.engine.sessions.items()):
                if existing.tty == tty:
                    if conv_id and existing_key != conv_id:
                        del self.engine.sessions[existing_key]
                        existing.key = conv_id
                        existing.conversation_id = conv_id
                        self.engine.sessions[conv_id] = existing
                    if pid:
                        existing.pid = pid
                    return existing

        key = conv_id or f"tty:{tty}"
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

    def poll_local_sessions(self) -> None:
        discovered = self.discovery.scan()
        now = time.time()
        with self._lock:
            seen_keys: set[str] = set()
            for item in discovered:
                rec = self._find_or_create_session(
                    conv_id=item["conversation_id"],
                    tty=item["tty"],
                    pid=item["pid"],
                    ts=now,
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

        self.terminals.sync_bindings_and_titles(alive_list, auto_tab_titles=self.engine.auto_tab_titles)

        with self._lock:
            for rec in self.engine.sessions.values():
                if rec.is_foreground and rec.status == STATUS_DONE:
                    self.engine.mark_focused(rec.key)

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
                        ok, msg = self.terminals.focus_session(rec)
                        result["focused"] = ok
                        result["message"] = f"{clean_title(rec.title, 12)} · {msg}"
                        self._record_event("focus", result["message"])
                        self._focus_feedback_key = rec.key
                        self._focus_feedback_text = "✓ 已直达终端" if ok else "未找到窗口"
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
                        self.apply_hook_event(payload)
                except Exception:
                    continue
        finally:
            sock.close()

    def _discovery_loop(self) -> None:
        while not self._stop.is_set():
            try:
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

            def _send_json(self, code: int, obj: Any) -> None:
                body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:  # noqa: N802
                path = urlparse(self.path).path
                if path == "/api/health":
                    self._send_json(200, {"ok": True, "service": "oscar-orbit-v2", "ts": int(time.time())})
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
                    self.wfile.write(jpg)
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
                self.wfile.write(body)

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
