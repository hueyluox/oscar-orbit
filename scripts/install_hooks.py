#!/usr/bin/env python3
"""安全安装或卸载 Antigravity CLI 全局 hooks.json 中的 oscar-orbit 钩子（保留已有其他配置并先备份）。"""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import sys
import time

HOOKS_PATH = Path.home() / ".gemini" / "config" / "hooks.json"
RELAY_SCRIPT = Path(__file__).resolve().parent.parent / "daemon" / "hook_relay.py"
PYTHON_BIN = sys.executable or "/opt/homebrew/bin/python3"
HOOK_KEY = "oscar-orbit"


def build_orbit_hook_entry() -> dict:
    cmd = f'"{PYTHON_BIN}" "{RELAY_SCRIPT}"'
    handler = {"type": "command", "command": cmd, "timeout": 3}
    # 按 Antigravity 官方 hooks.md 规范：
    # PreToolUse / PostToolUse 为 matcher 分组列表；其余事件为 handler 直接列表
    return {
        "enabled": True,
        "SessionStart": [handler],
        "PreInvocation": [handler],
        "PostInvocation": [handler],
        "PreToolUse": [{"matcher": "*", "hooks": [handler]}],
        "PostToolUse": [{"matcher": "*", "hooks": [handler]}],
        "Stop": [handler],
    }


def backup_existing() -> Path | None:
    if not HOOKS_PATH.is_file():
        return None
    stamp = time.strftime("%Y%m%d-%H%M%S")
    bak = HOOKS_PATH.with_name(f"hooks.json.bak-{stamp}")
    shutil.copy2(HOOKS_PATH, bak)
    return bak


def main() -> int:
    uninstall = "--uninstall" in sys.argv
    HOOKS_PATH.parent.mkdir(parents=True, exist_ok=True)
    data: dict = {}
    if HOOKS_PATH.is_file():
        try:
            loaded = json.loads(HOOKS_PATH.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data = loaded
        except Exception as exc:
            print(f"读取现有 hooks.json 失败，未修改: {exc}", file=sys.stderr)
            return 1

    bak = backup_existing()
    if uninstall:
        data.pop(HOOK_KEY, None)
        HOOKS_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"已从 {HOOKS_PATH} 移除 {HOOK_KEY}（备份：{bak or '无'}）")
        return 0

    data[HOOK_KEY] = build_orbit_hook_entry()
    HOOKS_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"已安装 {HOOK_KEY} 到 {HOOKS_PATH}（备份：{bak or '新建'}）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
