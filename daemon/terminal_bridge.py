"""双终端 100% 精准直达桥：iTerm2（主，原生 tty 精确绑定）+ Ghostty 1.3.1（固定 terminal id + OSC 标题精确探针）。"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import time
from typing import Any

from .config import (
    STATE_DIR,
    STATUS_DONE,
    STATUS_ERR,
    STATUS_IDLE,
    STATUS_RUN,
    STATUS_SWARM,
    STATUS_WAIT,
)
from .models import SessionRecord, clean_title

GHOSTTY_MAP_FILE = STATE_DIR / "ghostty_map.json"

TAB_PREFIX = {
    STATUS_WAIT: "●等",
    STATUS_ERR: "●错",
    STATUS_SWARM: "●并",
    STATUS_RUN: "●跑",
    STATUS_DONE: "●完",
    STATUS_IDLE: "○",
}

TTY_TAG_RE = re.compile(r"\[(\d{2,3})\]\s*$")


def _esc(text: str) -> str:
    return (text or "").replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")


def _osascript(script: str, timeout: float = 2.5) -> tuple[bool, str]:
    try:
        proc = subprocess.run(
            ["osascript", "-e", script],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return proc.returncode == 0, (proc.stdout or "").strip()
    except (OSError, subprocess.TimeoutExpired):
        return False, ""


def _tty_num(tty: str) -> str:
    m = re.search(r"(\d+)$", tty or "")
    return m.group(1) if m else ""


def _write_osc_title(tty_short: str, title: str) -> bool:
    """向终端输出流写入不可见的 OSC 2 窗口标题（绝不写入程序 stdin，无字符残留）。"""
    path = f"/dev/{tty_short}"
    if not os.path.exists(path):
        return False
    try:
        fd = os.open(path, os.O_WRONLY | os.O_NONBLOCK)
        try:
            seq = f"\033]2;{title}\007".encode("utf-8")
            os.write(fd, seq)
            return True
        finally:
            os.close(fd)
    except OSError:
        return False


class TerminalBridge:
    """iTerm2 主控 + Ghostty 1.3.1 精准多窗口直达控制器。"""

    def __init__(self) -> None:
        self._last_titles: dict[str, str] = {}
        self._ghostty_map: dict[str, str] = {}  # tty -> immutable Ghostty terminal UUID
        self._load_ghostty_map()

    def _load_ghostty_map(self) -> None:
        if GHOSTTY_MAP_FILE.is_file():
            try:
                data = json.loads(GHOSTTY_MAP_FILE.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    self._ghostty_map = {str(k): str(v) for k, v in data.items()}
            except Exception:
                pass

    def _save_ghostty_map(self) -> None:
        try:
            STATE_DIR.mkdir(parents=True, exist_ok=True)
            GHOSTTY_MAP_FILE.write_text(json.dumps(self._ghostty_map, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError:
            pass

    def frontmost_app(self) -> str:
        ok, out = _osascript(
            'tell application "System Events" to get name of first application process whose frontmost is true',
            timeout=1.5,
        )
        if not ok:
            return ""
        low = out.lower()
        if "iterm" in low:
            return "iterm"
        if "ghostty" in low:
            return "ghostty"
        return low

    def list_iterm_sessions(self) -> list[dict[str, Any]]:
        script = r'''
if application "iTerm" is not running then return ""
tell application "iTerm"
  set sep to character id 9
  set out to ""
  set curSid to ""
  try
    set curSid to id of current session of current tab of current window
  end try
  repeat with w in windows
    set wid to (id of w) as text
    repeat with t in tabs of w
      repeat with s in sessions of t
        try
          set sid to id of s
          set stty to tty of s
          set sname to name of s
          set isFg to "0"
          if sid is curSid then set isFg to "1"
          set out to out & wid & sep & sid & sep & stty & sep & isFg & sep & sname & linefeed
        end try
      end repeat
    end repeat
  end repeat
  return out
end tell
'''
        ok, out = _osascript(script, timeout=2.5)
        if not ok or not out:
            return []
        res = []
        for line in out.splitlines():
            parts = line.split("\t", 4)
            if len(parts) < 5:
                continue
            wid, sid, tty_path, is_fg, name = parts
            res.append(
                {
                    "app": "iterm",
                    "window_id": wid,
                    "terminal_id": sid,
                    "tty": tty_path.replace("/dev/", "").strip(),
                    "fg": is_fg == "1",
                    "name": name,
                }
            )
        return res

    def list_ghostty_terminals(self) -> list[dict[str, Any]]:
        script = r'''
if application "Ghostty" is not running then return ""
tell application "Ghostty"
  set sep to character id 9
  set out to ""
  set frontTermId to ""
  try
    set frontTermId to id of focused terminal of selected tab of front window
  end try
  repeat with term in terminals
    try
      set termId to id of term
      set termName to name of term
      set isFg to "0"
      if termId is frontTermId then set isFg to "1"
      set out to out & termId & sep & isFg & sep & termName & linefeed
    end try
  end repeat
  return out
end tell
'''
        ok, out = _osascript(script, timeout=2.5)
        if not ok or not out:
            return []
        res = []
        for line in out.splitlines():
            parts = line.split("\t", 2)
            if len(parts) < 3:
                continue
            tid, is_fg, name = parts
            res.append({"app": "ghostty", "terminal_id": tid, "fg": is_fg == "1", "name": name})
        return res

    def sync_bindings_and_titles(self, sessions: list[SessionRecord], auto_tab_titles: bool = True) -> None:
        front_app = self.frontmost_app()

        # 1) iTerm2（主力）：原生 tty 100% 精确绑定 + 批量同步干净中文标签
        iterm_by_tty = {item["tty"]: item for item in self.list_iterm_sessions() if item["tty"]}
        iterm_updates: list[tuple[str, str]] = []
        for rec in sessions:
            if rec.terminal_app != "iterm":
                continue
            info = iterm_by_tty.get(rec.tty)
            if info:
                rec.terminal_id = info["terminal_id"]
                rec.is_foreground = (front_app == "iterm") and bool(info["fg"])
                if auto_tab_titles and rec.title and rec.title != "未命名会话":
                    desired = f"{TAB_PREFIX.get(rec.status, '○')} {clean_title(rec.title, max_chars=12)}"
                    if self._last_titles.get(rec.tty) != desired:
                        iterm_updates.append((rec.tty, desired))
                        self._last_titles[rec.tty] = desired
            else:
                rec.is_foreground = False
        if iterm_updates:
            self._batch_set_iterm_titles(iterm_updates)

        # 2) Ghostty 1.3.1：用 OSC 2 唯一 tty 尾号精确识别并锁定 terminal_id（零盲猜）
        g_sessions = [s for s in sessions if s.terminal_app == "ghostty"]
        if not g_sessions:
            return

        g_terms = self.list_ghostty_terminals()
        live_by_id = {t["terminal_id"]: t for t in g_terms}

        # 清理失效映射
        changed = False
        for k, v in list(self._ghostty_map.items()):
            if v not in live_by_id:
                del self._ghostty_map[k]
                changed = True

        # 找出还没精确锁定的 Ghostty 会话，用 OSC 2 写入带尾号中文标题精确识别
        need_probe: list[SessionRecord] = []
        for rec in g_sessions:
            if rec.tty and self._ghostty_map.get(rec.tty) in live_by_id:
                rec.terminal_id = self._ghostty_map[rec.tty]
            elif rec.tty:
                need_probe.append(rec)

        if need_probe:
            probed_any = False
            for rec in need_probe:
                tag = _tty_num(rec.tty)
                if not tag:
                    continue
                desired = f"{TAB_PREFIX.get(rec.status, '○')} {clean_title(rec.title, max_chars=10)} [{tag}]"
                if _write_osc_title(rec.tty, desired):
                    self._last_titles[rec.tty] = desired
                    probed_any = True
            if probed_any:
                time.sleep(0.12)
                g_terms = self.list_ghostty_terminals()
                live_by_id = {t["terminal_id"]: t for t in g_terms}
                by_tag: dict[str, str] = {}
                for t in g_terms:
                    m = TTY_TAG_RE.search(t["name"] or "")
                    if m:
                        by_tag[m.group(1)] = t["terminal_id"]
                for rec in need_probe:
                    tag = _tty_num(rec.tty)
                    if tag in by_tag:
                        self._ghostty_map[rec.tty] = by_tag[tag]
                        rec.terminal_id = by_tag[tag]
                        changed = True

        if changed:
            self._save_ghostty_map()

        # 更新前景态与中文标题
        for rec in g_sessions:
            tid = self._ghostty_map.get(rec.tty) or rec.terminal_id
            rec.terminal_id = tid if tid in live_by_id else ""
            info = live_by_id.get(rec.terminal_id)
            rec.is_foreground = bool(info and info["fg"] and front_app == "ghostty")
            if auto_tab_titles and rec.tty and rec.title and rec.title != "未命名会话":
                tag = _tty_num(rec.tty)
                desired = f"{TAB_PREFIX.get(rec.status, '○')} {clean_title(rec.title, max_chars=10)} [{tag}]"
                if self._last_titles.get(rec.tty) != desired:
                    if _write_osc_title(rec.tty, desired):
                        self._last_titles[rec.tty] = desired

    def _batch_set_iterm_titles(self, updates: list[tuple[str, str]]) -> None:
        branches = []
        for tty_short, title in updates:
            tty_full = _esc(f"/dev/{tty_short}")
            safe_title = _esc(title)
            branches.append(f'if stty is "{tty_full}" then\n  tell s to set name to "{safe_title}"\nend if')
        script = f'''
if application "iTerm" is not running then return ""
tell application "iTerm"
  repeat with w in windows
    repeat with t in tabs of w
      repeat with s in sessions of t
        try
          set stty to tty of s
          {chr(10).join(branches)}
        end try
      end repeat
    end repeat
  end repeat
end tell
'''
        _osascript(script, timeout=2.5)

    def focus_session(self, session: SessionRecord) -> tuple[bool, str]:
        if session.terminal_app == "iterm":
            return self._focus_iterm(session.tty, session.terminal_id)
        if session.terminal_app == "ghostty":
            return self._focus_ghostty(session.terminal_id)
        if session.tty:
            ok, msg = self._focus_iterm(session.tty, session.terminal_id)
            if ok:
                return ok, msg
        if session.terminal_id:
            return self._focus_ghostty(session.terminal_id)
        return False, "未绑定可用终端窗口"

    def _focus_iterm(self, tty_short: str, session_id: str = "") -> tuple[bool, str]:
        tty_full = _esc(f"/dev/{tty_short}") if tty_short else ""
        safe_sid = _esc(session_id)
        script = f'''
if application "iTerm" is not running then return "not_running"
tell application "iTerm"
  repeat with w in windows
    repeat with t in tabs of w
      repeat with s in sessions of t
        try
          if ((tty of s) is "{tty_full}") or (("{safe_sid}" is not "") and ((id of s) is "{safe_sid}")) then
            select t
            select s
            select w
            activate
            return "ok"
          end if
        end try
      end repeat
    end repeat
  end repeat
  return "not_found"
end tell
'''
        ok, out = _osascript(script, timeout=2.5)
        if ok and out == "ok":
            return True, "已直达 iTerm2 对应分屏"
        return False, f"iTerm2 未找到该分屏 ({out or 'error'})"

    def _focus_ghostty(self, terminal_id: str) -> tuple[bool, str]:
        if not terminal_id:
            return False, "未锁定 Ghostty 分屏 ID"
        safe_id = _esc(terminal_id)
        # 必须通过不可变 terminal id 直接寻址，避免窗口激活重排导致索引漂移
        script = f'''
if application "Ghostty" is not running then return "not_running"
tell application "Ghostty"
  try
    set targetTerm to first terminal whose id is "{safe_id}"
    focus targetTerm
    activate
    delay 0.06
    set afterId to id of focused terminal of selected tab of front window
    if afterId is "{safe_id}" then
      return "ok"
    else
      return "mismatch:" & afterId
    end if
  on error errMsg
    return "err:" & errMsg
  end try
end tell
'''
        ok, out = _osascript(script, timeout=2.5)
        if ok and out == "ok":
            return True, "已精准直达 Ghostty 对应分屏"
        return False, f"Ghostty 切分屏未命中 ({out or 'error'})"
