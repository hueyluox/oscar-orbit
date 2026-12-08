#!/usr/bin/env python3
"""Antigravity CLI 官方 Hook 极速中继脚本（UDP 非阻塞上报，<15ms 退出，绝不卡慢 agy）。"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time

UDP_HOST = "127.0.0.1"
UDP_PORT = 4661


def _find_parent_agy() -> tuple[int, str]:
    """轻量向上追溯最近的 agy 进程 PID 与 TTY（失败直接忽略）。"""
    try:
        out = subprocess.check_output(["ps", "-axo", "pid=,ppid=,tty=,comm="], text=True, timeout=0.4)
        table: dict[int, tuple[int, str, str]] = {}
        for line in out.splitlines():
            parts = line.split(None, 3)
            if len(parts) == 4:
                table[int(parts[0])] = (int(parts[1]), parts[2].strip(), parts[3].strip())
        cur = os.getppid()
        for _ in range(8):
            row = table.get(cur)
            if not row:
                break
            ppid, tty, comm = row
            if os.path.basename(comm) == "agy":
                return cur, tty.replace("/dev/", "") if tty != "??" else ""
            if ppid <= 1 or ppid == cur:
                break
            cur = ppid
    except Exception:
        pass
    return 0, ""


def _safe_stdout(event_name: str) -> None:
    """严格遵循 Antigravity hooks.md 返回契约，绝不拦截任何工具或执行流。"""
    if event_name in ("PreToolUse", "Stop"):
        sys.stdout.write('{"decision":"allow"}\n')
    else:
        sys.stdout.write("{}\n")
    sys.stdout.flush()


def main() -> int:
    raw = ""
    try:
        raw = sys.stdin.read()
    except Exception:
        raw = ""

    payload: dict = {}
    if raw.strip():
        try:
            payload = json.loads(raw)
        except Exception:
            payload = {}

    event_name = str(payload.get("hookEventName") or (sys.argv[1] if len(sys.argv) > 1 else ""))
    try:
        agy_pid, tty = _find_parent_agy()
        tool_call = payload.get("toolCall") if isinstance(payload.get("toolCall"), dict) else {}
        orca_structured = bool(os.environ.get("ORCA_STRUCTURED_SESSION"))
        orca_pane_key = str(os.environ.get("ORCA_PANE_KEY") or os.environ.get("ORCA_AGENT_PANE") or "")
        orca_term_handle = str(os.environ.get("ORCA_TERMINAL_HANDLE") or "")
        is_orca = bool(
            orca_structured
            or orca_pane_key
            or orca_term_handle
            or os.environ.get("__CFBundleIdentifier") == "com.stablyai.orca"
        )
        root_conv_id = ""
        src_meta = os.environ.get("ANTIGRAVITY_SOURCE_METADATA") or ""
        if src_meta:
            try:
                parsed_meta = json.loads(src_meta)
                if isinstance(parsed_meta, dict):
                    root_conv_id = str(parsed_meta.get("rootConversationId") or "")
            except Exception:
                pass
        compact = {
            "ts": time.time(),
            "event": event_name,
            "conversationId": str(payload.get("conversationId") or os.environ.get("ANTIGRAVITY_CONVERSATION_ID") or ""),
            "rootConversationId": root_conv_id,
            "cwd": str(payload.get("cwd") or ""),
            "modelName": str(payload.get("modelName") or ""),
            "lastUserInput": str(payload.get("lastUserInput") or "")[:120],
            "toolName": str(tool_call.get("name") or ""),
            "toolError": str(payload.get("error") or "")[:120],
            "terminationReason": str(payload.get("terminationReason") or ""),
            "fullyIdle": payload.get("fullyIdle"),
            "agyPid": agy_pid,
            "tty": tty,
            "isOrca": is_orca,
            "orcaStructured": orca_structured,
            "orcaPaneKey": orca_pane_key,
            "orcaTerminalHandle": orca_term_handle,
        }
        data = json.dumps(compact, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        # UDP 报文截断保护，单包始终远小于 MTU
        if len(data) < 4096:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                sock.sendto(data, (UDP_HOST, UDP_PORT))
            finally:
                sock.close()
    except Exception:
        pass

    _safe_stdout(event_name)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
