"""Oscar Orbit v2 核心单测：焦点大卡渲染、触控手势、优先级排序、Hook 契约与串口协议。"""

from __future__ import annotations

import json
import subprocess
import sys
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from daemon.config import (  # noqa: E402
    IDLE_CLOCK_SECONDS,
    STATUS_DONE,
    STATUS_ERR,
    STATUS_IDLE,
    STATUS_RUN,
    STATUS_SWARM,
    STATUS_WAIT,
)
from daemon.dial_renderer import render_dial_frames  # noqa: E402
from daemon.models import OrbitStateEngine, SessionRecord, clean_title  # noqa: E402
from daemon.orca_discovery import OrcaLocalDiscovery, OrcaSessionDbCache, parse_orca_worktree_ps  # noqa: E402
from daemon.server import OrbitDaemon  # noqa: E402
from daemon.terminal_bridge import TerminalBridge, _label_match_score  # noqa: E402


class TestOrbitV2(unittest.TestCase):
    def test_clean_title(self) -> None:
        self.assertEqual(clean_title("  接口鉴权\n中间件重构  ", max_chars=8), "接口鉴权 中间…")
        self.assertEqual(clean_title("", max_chars=8), "未命名会话")

    def test_priority_and_full_cycle(self) -> None:
        eng = OrbitStateEngine()
        now = 10000.0
        eng.sessions["a"] = SessionRecord(key="a", tty="ttys001", title="任务A", status=STATUS_RUN, last_event_at=now)
        eng.sessions["b"] = SessionRecord(key="b", tty="ttys002", title="任务B", status=STATUS_WAIT, last_event_at=now - 5)
        eng.sessions["c"] = SessionRecord(key="c", tty="ttys003", title="任务C", status=STATUS_IDLE, last_event_at=now - 10)

        # 外圈固定按 tty 顺序稳定占位 [a, b, c]，不因状态变化乱跳位；但默认焦点仍落到最紧急的 b
        snap = eng.build_snapshot(now)
        self.assertEqual([s["key"] for s in snap["allSessions"]], ["a", "b", "c"])
        self.assertEqual(snap["selectedKey"], "b")
        # 状态变化后，外圈位置纹丝不动
        eng.sessions["c"].status = STATUS_ERR
        snap2 = eng.build_snapshot(now + 1)
        self.assertEqual([s["key"] for s in snap2["allSessions"]], ["a", "b", "c"])
        self.assertEqual(eng.most_urgent_session(now + 1).key, "b")
        # 验证左右键可顺滑遍历全部会话（从当前 b 出发：c -> a -> b）
        self.assertEqual(eng.cycle_selection(1).key, "c")
        self.assertEqual(eng.cycle_selection(1).key, "a")
        self.assertEqual(eng.cycle_selection(1).key, "b")

    def test_coregraphics_dial_renderer_all_modes(self) -> None:
        eng = OrbitStateEngine()
        for preset in ("busy", "alert", "clock"):
            eng.demo_preset = preset
            eng.force_clock = preset == "clock"
            snap = eng.build_snapshot(time.time())
            up, dev = render_dial_frames(snap)
            self.assertTrue(up.startswith(b"\xff\xd8") and up.endswith(b"\xff\xd9"))
            self.assertTrue(dev.startswith(b"\xff\xd8") and dev.endswith(b"\xff\xd9"))
            self.assertLess(len(dev), 65536)

    def test_touch_swipe_and_direct_tap(self) -> None:
        daemon = OrbitDaemon(http_port=0, udp_port=0)
        daemon.engine.demo_preset = "busy"
        snap0 = daemon.snapshot()
        all_keys = [s["key"] for s in snap0["allSessions"]]
        # 点 3 点钟方向外圈边缘 (435, 233) → 直接跳到 3 点钟对应窗口
        daemon.handle_touch(435, 233, 435, 233, 60)
        self.assertEqual(daemon.snapshot()["selectedKey"], all_keys[len(all_keys) // 4])
        # 点 9 点钟方向外圈边缘 (30, 233) → 直接跳到 9 点钟对应窗口
        daemon.handle_touch(30, 233, 30, 233, 60)
        self.assertEqual(daemon.snapshot()["selectedKey"], all_keys[(len(all_keys) * 3) // 4])
        # 点击内圈顶部时间区 (233, 86) 切换表盘（距离中心 147 < 178，安全在内圈）
        daemon.handle_touch(233, 86, 233, 86, 90)
        self.assertEqual(daemon.snapshot()["mode"], "clock")
        # 表盘轻点唤醒
        daemon.handle_touch(233, 233, 233, 233, 90)
        self.assertNotEqual(daemon.snapshot()["mode"], "clock")
        # 中央一键直达
        res = daemon.handle_touch(233, 310, 233, 310, 80)
        self.assertTrue(res.get("focused"))

    def test_hook_lifecycle(self) -> None:
        daemon = OrbitDaemon(http_port=0, udp_port=0)
        t = 30000.0
        daemon.apply_hook_event(
            {"event": "PreToolUse", "conversationId": "c1", "tty": "ttys001", "toolName": "ask_question", "lastUserInput": "确认部署方案"},
            now=t,
        )
        self.assertEqual(daemon.engine.sessions["c1"].status, STATUS_WAIT)
        daemon.apply_hook_event(
            {"event": "Stop", "conversationId": "c1", "tty": "ttys001", "terminationReason": "NO_TOOL_CALL", "fullyIdle": True},
            now=t + 10,
        )
        self.assertEqual(daemon.engine.sessions["c1"].status, STATUS_DONE)

    def test_haptic_rules_and_dual_keys(self) -> None:
        daemon = OrbitDaemon(http_port=0, udp_port=0)
        # 测试不改写用户本机 settings.json
        daemon._save_settings = lambda: None  # type: ignore[method-assign]
        daemon._haptic_mode = "normal"
        t = 40000.0
        # 1. 瞬时 PostToolUse 错误绝不误报震动
        res_err = daemon.apply_hook_event(
            {"event": "PostToolUse", "conversationId": "c2", "tty": "ttys002", "toolName": "run_command", "toolError": "exit 1"},
            now=t,
        )
        self.assertFalse(res_err.get("buzzed"))
        self.assertEqual(daemon.engine.sessions["c2"].status, STATUS_RUN)

        # 2. 人在电脑前且正看着该窗口时不震；离开键鼠超过 25 秒后同窗口照常提醒
        daemon._user_idle_seconds = lambda: 2.0  # type: ignore[method-assign]
        daemon.engine.sessions["c2"].is_foreground = True
        res_fg = daemon.apply_hook_event(
            {"event": "Stop", "conversationId": "c2", "tty": "ttys002", "terminationReason": "NO_TOOL_CALL", "fullyIdle": True},
            now=t + 2,
        )
        self.assertFalse(res_fg.get("buzzed"))

        daemon._user_idle_seconds = lambda: 40.0  # type: ignore[method-assign]
        res_away = daemon.apply_hook_event(
            {"event": "Stop", "conversationId": "c2", "tty": "ttys002", "terminationReason": "NO_TOOL_CALL", "fullyIdle": True},
            now=t + 4,
        )
        self.assertTrue(res_away.get("buzzed"))
        daemon._user_idle_seconds = lambda: 0.0  # type: ignore[method-assign]

        # 3. 后台完成轻震一次，6 秒冷却内同批不再连环轰炸
        daemon.engine.sessions["c2"].is_foreground = False
        res_bg1 = daemon.apply_hook_event(
            {"event": "Stop", "conversationId": "c2", "tty": "ttys002", "terminationReason": "NO_TOOL_CALL", "fullyIdle": True},
            now=t + 12,
        )
        self.assertTrue(res_bg1.get("buzzed"))
        res_bg2 = daemon.apply_hook_event(
            {"event": "Stop", "conversationId": "c3", "tty": "ttys003", "terminationReason": "NO_TOOL_CALL", "fullyIdle": True},
            now=t + 14,
        )
        self.assertFalse(res_bg2.get("buzzed"))

        # 4. 仅急事模式下普通完成不震，但 ask_question 仍震
        daemon.handle_action({"op": "set_haptic_mode", "mode": "urgent"})
        res_done_urg = daemon.apply_hook_event(
            {"event": "Stop", "conversationId": "c3", "tty": "ttys003", "terminationReason": "NO_TOOL_CALL", "fullyIdle": True},
            now=t + 30,
        )
        self.assertFalse(res_done_urg.get("buzzed"))
        res_wait_urg = daemon.apply_hook_event(
            {"event": "PreToolUse", "conversationId": "c3", "tty": "ttys003", "toolName": "ask_question"},
            now=t + 31,
        )
        self.assertTrue(res_wait_urg.get("buzzed"))

        # 5. 左键往前切、右键往后切对称闭环
        daemon.engine.demo_preset = "busy"
        k0 = daemon.snapshot()["selectedKey"]
        daemon.handle_hardware_input({"kind": "key", "key": "L"})
        k1 = daemon.snapshot()["selectedKey"]
        self.assertNotEqual(k1, k0)
        daemon.handle_hardware_input({"kind": "key", "key": "R"})
        self.assertEqual(daemon.snapshot()["selectedKey"], k0)

    def test_hook_relay_stdout_contract(self) -> None:
        relay = ROOT / "daemon" / "hook_relay.py"
        for event_name, expected_key in [("PreToolUse", "decision"), ("Stop", "decision"), ("PostToolUse", None)]:
            proc = subprocess.run(
                [sys.executable, str(relay)],
                input=json.dumps({"hookEventName": event_name, "conversationId": "test-conv"}),
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
            self.assertEqual(proc.returncode, 0)
            parsed = json.loads(proc.stdout.strip())
            if expected_key:
                self.assertEqual(parsed.get(expected_key), "allow")
            else:
                self.assertEqual(parsed, {})

    def test_orca_parse_filter_and_subagent_folding(self) -> None:
        now = 50000.0
        cache = OrcaSessionDbCache(db_path=Path("/nonexistent-orbit-test.db"))
        cache.sid_to_native = {"sid-chat-1": "native-1", "sid-chat-2": "native-2"}
        cache.native_to_sid = {"native-1": "sid-chat-1", "native-2": "sid-chat-2"}
        cache.sid_to_pos = {"sid-chat-1": 8, "sid-chat-2": 19}

        ps_payload = {
            "ok": True,
            "result": {
                "worktrees": [
                    {
                        "workspaceKind": "git",
                        "worktreeId": "repo::/Users/demo/workspace",
                        "displayName": "~",
                        "path": "/Users/demo/workspace",
                        "isActive": True,
                        "botHome": False,
                        "address": {"worktree": "id:repo::/Users/demo/workspace"},
                        "agents": [
                            {
                                "orcaSessionId": "sid-chat-1",
                                "paneKey": "structured-agent-session-sid-chat-1:leaf1",
                                "agentType": "antigravity",
                                "state": "working",
                                "conversationName": "窗口一长标题测试…",
                                "toolName": "execute",
                                "updatedAt": int(now * 1000),
                                "stateStartedAt": int((now - 20) * 1000),
                                "children": [
                                    {
                                        "providerId": "sub-conv-1",
                                        "kind": "agent",
                                        "state": "working",
                                    }
                                ],
                                "activity": {"listed": True, "status": "working", "unread": False},
                            },
                            {
                                "orcaSessionId": "sid-chat-2",
                                "paneKey": "structured-agent-session-sid-chat-2:leaf2",
                                "agentType": "codex",
                                "state": "done",
                                "conversationName": "后端重构",
                                "updatedAt": int((now - 300) * 1000),
                                "stateStartedAt": int((now - 300) * 1000),
                                "children": [],
                                "mainAgent": {"state": "done", "outcome": "success"},
                                "activity": {"listed": True, "status": "done", "unread": False},
                            },
                        ],
                    },
                    {
                        "workspaceKind": "folder-workspace",
                        "worktreeId": "folder:bot-idle",
                        "displayName": "BotIdle",
                        "bot": "BotIdle",
                        "botHome": True,
                        "isActive": False,
                        "agents": [
                            {
                                "orcaSessionId": "sid-bot-dormant",
                                "paneKey": "structured-agent-session-sid-bot-dormant:leaf3",
                                "agentType": "codex",
                                "state": "done",
                                "conversationName": "BotIdle",
                                "updatedAt": int((now - 7200) * 1000),
                                "stateStartedAt": int((now - 7200) * 1000),
                                "children": [],
                                "activity": {"listed": True, "status": "done", "unread": False},
                            },
                            {
                                "orcaSessionId": "sid-bot-busy",
                                "paneKey": "structured-agent-session-sid-bot-busy:leaf4",
                                "agentType": "antigravity",
                                "state": "working",
                                "conversationName": "BotActive",
                                "updatedAt": int(now * 1000),
                                "stateStartedAt": int((now - 5) * 1000),
                                "children": [],
                                "activity": {"listed": True, "status": "working", "unread": False},
                            },
                        ],
                    },
                ]
            },
        }

        parsed = parse_orca_worktree_ps(ps_payload, {}, cache, now=now)
        keys = [s["key"] for s in parsed["sessions"]]
        # 长期静默 Bot 主页被过滤，活跃 Bot 与普通工作区会话保留
        self.assertEqual(keys, ["orca:sid-chat-1", "orca:sid-chat-2", "orca:sid-bot-busy"])
        self.assertEqual(parsed["sessions"][0]["orca_state"], "swarm")
        self.assertEqual(parsed["sessions"][0]["active_subagents"], 1)
        self.assertEqual(parsed["child_to_parent"].get("sub-conv-1"), "orca:sid-chat-1")
        self.assertEqual(parsed["native_to_orca"].get("native-1"), "orca:sid-chat-1")

    def test_orca_iterm_coexistence_dedup_haptics_and_render(self) -> None:
        daemon = OrbitDaemon(http_port=0, udp_port=0)
        daemon._save_settings = lambda: None  # type: ignore[method-assign]
        daemon._user_idle_seconds = lambda: 0.0  # type: ignore[method-assign]
        daemon._haptic_mode = "normal"
        t = 60000.0

        # 1. iTerm2 会话与提前到达的 Orca Hook 共存
        daemon.engine.sessions["iterm-1"] = SessionRecord(
            key="iterm-1", tty="ttys002", terminal_app="iterm", title="iTerm任务", status=STATUS_IDLE, started_at=t
        )
        daemon.apply_hook_event(
            {"event": "PreInvocation", "conversationId": "native-early", "tty": "", "isOrca": True, "lastUserInput": "Orca提前任务"},
            now=t,
        )
        # 第一次 Orca 巡检把 native-early 平滑合并进 orca:sid-1（零重复），且已有 done 会话不误震
        parsed_1 = {
            "running": True,
            "native_to_orca": {"native-early": "orca:sid-1"},
            "child_to_parent": {"sub-ghost": "orca:sid-1"},
            "pane_to_orca": {},
            "sessions": [
                {
                    "key": "orca:sid-1",
                    "orca_session_id": "sid-1",
                    "conversation_id": "native-early",
                    "orca_kind": "chat",
                    "orca_agent_type": "antigravity",
                    "terminal_id": "",
                    "orca_pane_key": "structured-agent-session-sid-1:a",
                    "orca_worktree_id": "w1",
                    "orca_worktree_selector": "id:w1",
                    "orca_workspace_kind": "git",
                    "orca_workspace_name": "~",
                    "orca_bot_name": "",
                    "orca_tab_title": "Orca提前任务",
                    "orca_is_active_ws": True,
                    "cwd": "/Users/demo/workspace",
                    "title": "Orca提前任务",
                    "orca_state": "working",
                    "unread": False,
                    "active_subagents": 0,
                    "tool_name": "execute",
                    "slot_order": 10,
                    "updated_at": t,
                    "state_started_at": t,
                },
                {
                    "key": "orca:sid-2",
                    "orca_session_id": "sid-2",
                    "conversation_id": "",
                    "orca_kind": "chat",
                    "orca_agent_type": "codex",
                    "terminal_id": "",
                    "orca_pane_key": "structured-agent-session-sid-2:b",
                    "orca_worktree_id": "w1",
                    "orca_worktree_selector": "id:w1",
                    "orca_workspace_kind": "git",
                    "orca_workspace_name": "~",
                    "orca_bot_name": "",
                    "orca_tab_title": "Codex任务",
                    "orca_is_active_ws": True,
                    "cwd": "/Users/demo/workspace",
                    "title": "Codex任务",
                    "orca_state": "working",
                    "unread": False,
                    "active_subagents": 0,
                    "tool_name": "",
                    "slot_order": 16,
                    "updated_at": t,
                    "state_started_at": t,
                },
            ],
        }
        buzz_init = daemon.sync_orca_sessions(parsed_1, now=t + 1)
        self.assertEqual(buzz_init, [])
        self.assertNotIn("native-early", daemon.engine.sessions)
        self.assertIn("orca:sid-1", daemon.engine.sessions)

        # 2. 外圈顺序固定：[iTerm ttys002, orca pos=10, orca pos=16]
        snap = daemon.engine.build_snapshot(t + 2)
        self.assertEqual([s["key"] for s in snap["allSessions"]], ["iterm-1", "orca:sid-1", "orca:sid-2"])

        # 3. 子代理 Hook 被折叠回父会话，绝不新增孤儿卡
        res_sub = daemon.apply_hook_event(
            {"event": "PreToolUse", "conversationId": "sub-ghost", "tty": "", "toolName": "run_command"},
            now=t + 3,
        )
        self.assertTrue(res_sub.get("subagent"))
        self.assertNotIn("sub-ghost", daemon.engine.sessions)
        self.assertEqual(daemon.engine.sessions["orca:sid-1"].status, STATUS_SWARM)

        # 4. Antigravity ask_question 进入 WAIT 后，不被 Orca 短暂 working 巡检覆盖
        daemon.apply_hook_event(
            {"event": "PreToolUse", "conversationId": "native-early", "tty": "", "toolName": "ask_question"},
            now=t + 10,
        )
        self.assertEqual(daemon.engine.sessions["orca:sid-1"].status, STATUS_WAIT)
        daemon.sync_orca_sessions(parsed_1, now=t + 11)
        self.assertEqual(daemon.engine.sessions["orca:sid-1"].status, STATUS_WAIT)

        # 5. 非 Hook 代理（Codex）从 working 变为 done 时，Orca 巡检自身触发 1 拍完成震动
        parsed_2 = json.loads(json.dumps(parsed_1))
        parsed_2["sessions"][1]["orca_state"] = "done"
        buzz_done = daemon.sync_orca_sessions(parsed_2, now=t + 20)
        self.assertEqual(daemon.engine.sessions["orca:sid-2"].status, STATUS_DONE)
        self.assertEqual(len(buzz_done), 1)

        # 6. 验证 Orca 卡片可正常渲染为 <65KB JPEG，且标签匹配支持截断前缀
        daemon.engine.selected_key = "orca:sid-2"
        up, dev = render_dial_frames(daemon.engine.build_snapshot(t + 21))
        self.assertTrue(up.startswith(b"\xff\xd8") and len(dev) < 65536)
        self.assertGreaterEqual(_label_match_score("调试 M5 桌面硬件与终端分屏切换兼容性…", ["调试 M5 桌面硬件与终端分屏切换兼容性测试任务"]), 65)

    def test_render_dial_frames_no_memory_leak_in_persistent_thread(self) -> None:
        """回归防线：在永不退出的后台线程连续渲染 150 帧，稳态内存不得线性泄漏。"""
        import gc
        import os
        import threading

        def _footprint_kb() -> int:
            out = subprocess.check_output(
                ["top", "-l", "1", "-pid", str(os.getpid()), "-stats", "pid,mem"],
                text=True,
                timeout=5,
            )
            pid_s = str(os.getpid())
            for line in out.splitlines():
                parts = line.split()
                if parts and parts[0] == pid_s:
                    raw = parts[1].rstrip("+-")
                    if raw.endswith("G"):
                        return int(float(raw[:-1]) * 1024 * 1024)
                    if raw.endswith("M"):
                        return int(float(raw[:-1]) * 1024)
                    if raw.endswith("K"):
                        return int(float(raw[:-1]))
            return 0

        eng = OrbitStateEngine()
        eng.demo_preset = "busy"
        snap_busy = eng.build_snapshot(time.time())
        eng.demo_preset = "clock"
        eng.force_clock = True
        snap_clock = eng.build_snapshot(time.time())

        phase1_done = threading.Event()
        phase2_start = threading.Event()
        phase2_done = threading.Event()
        stop_evt = threading.Event()

        def _worker() -> None:
            t0 = time.time()
            # 预热 30 帧（排除字体/ImageIO 首次初始化）
            for i in range(30):
                render_dial_frames(snap_busy if i % 3 else snap_clock, t0 + i)
            phase1_done.set()
            phase2_start.wait(timeout=10)
            # 稳态连续渲染 120 帧（修复前仅此阶段就会暴涨 >500 MB）
            for i in range(120):
                render_dial_frames(snap_busy if i % 4 else snap_clock, t0 + 100 + i)
            phase2_done.set()
            stop_evt.wait(timeout=10)

        t = threading.Thread(target=_worker, daemon=True)
        t.start()
        try:
            self.assertTrue(phase1_done.wait(timeout=15))
            gc.collect()
            m_before = _footprint_kb()
            phase2_start.set()
            self.assertTrue(phase2_done.wait(timeout=30))
            gc.collect()
            m_after = _footprint_kb()
        finally:
            stop_evt.set()
            t.join(timeout=3)

        self.assertGreater(m_before, 0)
        # 120 帧稳态增长严格小于 12 MB（修复前 >500 MB，单层修复仍 >12 MB）
        self.assertLess(m_after - m_before, 12 * 1024, f"内存异常增长: {m_before}KB -> {m_after}KB")

    def test_orca_wal_change_trigger_avoids_idle_cli_storm(self) -> None:
        """回归防线：Orca 状态库与 WAL 未变化时，空闲期绝不高频拉起 114 MB 的 orca CLI。"""
        import tempfile

        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "agent-session-domain.db"
            wal = Path(str(db) + "-wal")
            db.write_bytes(b"v1")
            wal.write_bytes(b"w1")
            disc = OrcaLocalDiscovery(db_path=db, watch_dbs=(db,))

            t = 70000.0
            # 首次必须拉取
            self.assertTrue(disc.should_poll_cli(now=t, last_poll_ts=0.0, has_active_orca=False))
            disc._last_cli_state_sig = disc.state_files_signature()

            # 防抖窗口内（<4s），即使 WAL 变化也绝不重复拉起
            wal.write_bytes(b"w2-changed")
            self.assertFalse(disc.should_poll_cli(now=t + 2.0, last_poll_ts=t, has_active_orca=True))

            # 超过 4s 防抖后，WAL 真的变了才允许拉起
            self.assertTrue(disc.should_poll_cli(now=t + 5.0, last_poll_ts=t, has_active_orca=False))
            disc._last_cli_state_sig = disc.state_files_signature()

            # WAL 没变且空闲：30 秒内不拉起，满 60 秒才做一次极低频心跳
            self.assertFalse(disc.should_poll_cli(now=t + 35.0, last_poll_ts=t + 5.0, has_active_orca=False))
            self.assertTrue(disc.should_poll_cli(now=t + 66.0, last_poll_ts=t + 5.0, has_active_orca=False))

            # 有活跃任务时 20 秒兜底心跳
            self.assertFalse(disc.should_poll_cli(now=t + 19.0, last_poll_ts=t + 5.0, has_active_orca=True))
            self.assertTrue(disc.should_poll_cli(now=t + 26.0, last_poll_ts=t + 5.0, has_active_orca=True))

    def test_terminal_bridge_self_contained_memory_stability(self) -> None:
        """回归防线：TerminalBridge 在无外层 autorelease_pool 的后台线程连跑 300 轮原生检测，内存不得泄漏。"""
        import gc
        import os
        import threading

        def _footprint_kb() -> int:
            out = subprocess.check_output(
                ["top", "-l", "1", "-pid", str(os.getpid()), "-stats", "pid,mem"],
                text=True,
                timeout=5,
            )
            pid_s = str(os.getpid())
            for line in out.splitlines():
                parts = line.split()
                if parts and parts[0] == pid_s:
                    raw = parts[1].rstrip("+-")
                    if raw.endswith("G"):
                        return int(float(raw[:-1]) * 1024 * 1024)
                    if raw.endswith("M"):
                        return int(float(raw[:-1]) * 1024)
                    if raw.endswith("K"):
                        return int(float(raw[:-1]))
            return 0

        tb = TerminalBridge()
        done1 = threading.Event()
        go2 = threading.Event()
        done2 = threading.Event()
        stop = threading.Event()

        def _worker() -> None:
            for _ in range(30):
                tb.frontmost_app()
            done1.set()
            go2.wait(timeout=10)
            t0 = time.time()
            for _ in range(300):
                tb.frontmost_app()
            # 原生 NSWorkspace 300 轮应远小于 1 秒（osascript 300 轮会超过 200 秒）
            self.assertLess(time.time() - t0, 1.5)
            done2.set()
            stop.wait(timeout=10)

        th = threading.Thread(target=_worker, daemon=True)
        th.start()
        try:
            self.assertTrue(done1.wait(timeout=10))
            gc.collect()
            m1 = _footprint_kb()
            go2.set()
            self.assertTrue(done2.wait(timeout=10))
            gc.collect()
            m2 = _footprint_kb()
        finally:
            stop.set()
            th.join(timeout=3)

        self.assertGreater(m1, 0)
        self.assertLess(m2 - m1, 8 * 1024, f"TerminalBridge 内存异常增长: {m1}KB -> {m2}KB")


if __name__ == "__main__":
    unittest.main()
