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
from daemon.server import OrbitDaemon  # noqa: E402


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


if __name__ == "__main__":
    unittest.main()
