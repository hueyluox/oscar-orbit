"""三终端精准直达桥：iTerm2（原生 tty）+ Ghostty 1.3.1（固定 terminal id）+ Orca（官方 CLI + AX 分屏直达）。"""

from __future__ import annotations

from contextlib import nullcontext
import json
import os
from pathlib import Path
import re
import subprocess
import time
from typing import Any

try:
    import AppKit
except Exception:  # pragma: no cover
    AppKit = None  # type: ignore[assignment]

try:
    import ApplicationServices as AS
except Exception:  # pragma: no cover
    AS = None  # type: ignore[assignment]

try:
    import objc
except Exception:  # pragma: no cover
    objc = None  # type: ignore[assignment]


def _autorelease_pool():
    return objc.autorelease_pool() if objc is not None else nullcontext()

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
from .orca_discovery import find_orca_cli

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


def _normalize_label(text: str) -> str:
    s = re.sub(r"\s+", " ", (text or "").strip())
    s = s.rstrip("…. ").strip()
    return s.lower()


def _label_match_score(tab_label: str, candidates: list[str]) -> int:
    """对 Orca 标签标题与目标会话标题做容错打分（兼容长标题被截断为 …）。"""
    tl = _normalize_label(tab_label)
    if not tl:
        return 0
    best = 0
    for raw in candidates:
        cand = _normalize_label(raw)
        if not cand:
            continue
        if tl == cand:
            return 100
        shorter = min(len(tl), len(cand))
        if shorter >= 6 and (tl.startswith(cand) or cand.startswith(tl)):
            best = max(best, 85)
        elif shorter >= 8 and (tl in cand or cand in tl):
            best = max(best, 70)
        else:
            # 比较共享前缀（应对 Orca 界面截断位置与 JSON 截断位置相差几字的情况）
            prefix_len = 0
            for a, b in zip(tl, cand):
                if a == b:
                    prefix_len += 1
                else:
                    break
            if prefix_len >= 8:
                best = max(best, 65)
    return best


def _ax_attr(el: Any, name: str) -> Any:
    if AS is None or el is None:
        return None
    try:
        err, val = AS.AXUIElementCopyAttributeValue(el, name, None)
        return val if err == 0 else None
    except Exception:
        return None


def _ax_rect(el: Any) -> tuple[float, float, float, float] | None:
    if AS is None or el is None:
        return None
    pos = _ax_attr(el, "AXPosition")
    sz = _ax_attr(el, "AXSize")
    if pos is None or sz is None:
        return None
    try:
        ok1, pt = AS.AXValueGetValue(pos, AS.kAXValueCGPointType, None)
        ok2, size = AS.AXValueGetValue(sz, AS.kAXValueCGSizeType, None)
        if ok1 and ok2:
            return (float(pt.x), float(pt.y), float(size.width), float(size.height))
    except Exception:
        return None
    return None


def _orca_pid() -> int:
    try:
        out = subprocess.check_output(["pgrep", "-x", "Orca"], text=True, timeout=1.0).strip()
        if out:
            return int(out.splitlines()[0])
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
    return 0


def _ax_trusted() -> bool:
    if AS is None:
        return False
    try:
        return bool(AS.AXIsProcessTrusted())
    except Exception:
        return False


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
    """iTerm2 + Ghostty 1.3.1 + Orca 多窗口精准直达控制器。"""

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
        # 优先使用原生 NSWorkspace（~0.01ms、零子进程），彻底取代每 2 秒 694ms 的 osascript
        if AppKit is not None:
            try:
                with _autorelease_pool():
                    app = AppKit.NSWorkspace.sharedWorkspace().frontmostApplication()
                    if app is not None:
                        name = str(app.localizedName() or "").lower()
                        bid = str(app.bundleIdentifier() or "").lower()
                        if "iterm" in name or "iterm" in bid:
                            return "iterm"
                        if "ghostty" in name or "ghostty" in bid:
                            return "ghostty"
                        if "orca" in name or "stablyai.orca" in bid:
                            return "orca"
                        return name
            except Exception:
                pass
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
        if "orca" in low:
            return "orca"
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

    def sync_bindings_and_titles(
        self,
        sessions: list[SessionRecord],
        auto_tab_titles: bool = True,
        proc_table: dict[int, tuple[int, str, str]] | None = None,
    ) -> None:
        if not sessions:
            self._last_titles.clear()
            return

        front_app = self.frontmost_app()

        # 清理已退出终端的标题缓存，保证长期运行字典有界
        live_ttys = {s.tty for s in sessions if s.tty}
        for stale in list(self._last_titles.keys()):
            if stale not in live_ttys:
                del self._last_titles[stale]

        # 1) iTerm2（主力）：仅当存在 iTerm 会话时才查询 AppleScript，避免空跑 120ms 子进程
        i_sessions = [s for s in sessions if s.terminal_app == "iterm"]
        if i_sessions:
            iterm_by_tty = {item["tty"]: item for item in self.list_iterm_sessions() if item["tty"]}
            iterm_updates: list[tuple[str, str]] = []
            for rec in i_sessions:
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
        if g_sessions:
            self._sync_ghostty(g_sessions, front_app, auto_tab_titles)

        # 3) Orca：仅在 Orca 位于前台时轻量探测当前聚焦分屏（~20ms、自带 autorelease_pool）
        o_sessions = [s for s in sessions if s.terminal_app == "orca"]
        if o_sessions:
            self._sync_orca_foreground(o_sessions, front_app, proc_table=proc_table)

    def _sync_ghostty(self, g_sessions: list[SessionRecord], front_app: str, auto_tab_titles: bool) -> None:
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

    def _scan_orca_active_tabs_fast(self, win: Any) -> list[dict[str, Any]]:
        """超轻量扫描各分屏顶部激活标签（直接跳过 pane-card 与对话正文，~15ms）。"""
        tabs: list[dict[str, Any]] = []

        def _walk(el: Any, depth: int = 0, tab_group_rect: tuple[float, float, float, float] | None = None) -> None:
            if depth > 25:
                return
            role = str(_ax_attr(el, "AXRole") or "")
            cls = list(_ax_attr(el, "AXDOMClassList") or [])
            if any(str(c) == "pane-card" for c in cls):
                return
            desc = str(_ax_attr(el, "AXDescription") or "")
            if desc in ("对话", "Conversation"):
                return
            cur_rect = tab_group_rect
            if any(str(c) == "group/tab-group" for c in cls):
                cur_rect = _ax_rect(el) or tab_group_rect

            if (
                role == "AXButton"
                and _ax_attr(el, "AXRoleDescription") == "sortable"
                and "h-pill" in cls
                and "bg-pill-active-bg" in cls
            ):
                label = ""
                for ch in (_ax_attr(el, "AXChildren") or []):
                    if _ax_attr(ch, "AXRole") == "AXStaticText":
                        label = str(_ax_attr(ch, "AXValue") or "").strip()
                        break
                if not label:
                    label = str(_ax_attr(el, "AXTitle") or "").strip()
                tabs.append(
                    {
                        "label": label,
                        "rect": _ax_rect(el),
                        "group_rect": cur_rect,
                    }
                )
                return
            for ch in (_ax_attr(el, "AXChildren") or []):
                _walk(ch, depth + 1, cur_rect)

        _walk(win)
        return tabs

    def _detect_orca_focused_tab_label(self, orca_pid: int = 0) -> str:
        """定位 Orca 当前聚焦控件所属分屏的激活标签名（自带 autorelease_pool，防后台线程泄漏）。"""
        if not _ax_trusted():
            return ""
        pid = orca_pid or _orca_pid()
        if not pid:
            return ""
        with _autorelease_pool():
            app = AS.AXUIElementCreateApplication(pid)
            focused = _ax_attr(app, "AXFocusedUIElement")
            if focused is None:
                return ""

            # 情况 1：焦点本身就在某个 group/tab-group 内（例如刚点中标签栏）
            cur = focused
            tab_group = None
            for _ in range(18):
                if cur is None:
                    break
                cls = list(_ax_attr(cur, "AXDOMClassList") or [])
                if any("group/tab-group" == str(c) for c in cls):
                    tab_group = cur
                    break
                cur = _ax_attr(cur, "AXParent")
            if tab_group is not None:
                active_tabs = self._scan_orca_active_tabs_fast(tab_group)
                if active_tabs:
                    return active_tabs[0]["label"]

            # 情况 2（常见）：焦点在聊天正文/输入框 pane-card 内，用聚焦控件坐标落入哪个分屏矩形反查
            frect = _ax_rect(focused)
            wins = _ax_attr(app, "AXWindows") or []
            if not frect or not wins:
                return ""
            fx = frect[0] + frect[2] * 0.5
            fy = frect[1] + frect[3] * 0.5
            active_tabs = self._scan_orca_active_tabs_fast(wins[0])
            for tab in active_tabs:
                grect = tab.get("group_rect")
                if not grect:
                    continue
                gx, gy, gw, gh = grect
                if gx - 8 <= fx <= gx + gw + 8 and gy - 8 <= fy <= gy + gh + 8:
                    return tab["label"]
            return ""

    def _sync_orca_foreground(
        self,
        o_sessions: list[SessionRecord],
        front_app: str,
        proc_table: dict[int, tuple[int, str, str]] | None = None,
    ) -> None:
        if front_app != "orca":
            for rec in o_sessions:
                rec.is_foreground = False
            return

        orca_pid = 0
        if proc_table:
            for pid, (_ppid, _tty, comm) in proc_table.items():
                if os.path.basename(comm) == "Orca" or "/Orca.app/Contents/MacOS/Orca" in comm:
                    orca_pid = pid
                    break

        focused_label = self._detect_orca_focused_tab_label(orca_pid=orca_pid)
        if not focused_label:
            # 若无法确定单个聚焦分屏（如未授 AX 权限或焦点不在具体分屏），仅当当前活跃工作区只有 1 个会话时视作前台
            active_ws_sessions = [s for s in o_sessions if s.orca_is_active_ws]
            single = active_ws_sessions[0].key if len(active_ws_sessions) == 1 else ""
            for rec in o_sessions:
                rec.is_foreground = (rec.key == single)
            return

        best_key = ""
        best_score = 0
        for rec in o_sessions:
            if not rec.orca_is_active_ws:
                continue
            sc = _label_match_score(focused_label, [rec.orca_tab_title, rec.title])
            if sc > best_score:
                best_score = sc
                best_key = rec.key
        for rec in o_sessions:
            rec.is_foreground = bool(best_key and rec.key == best_key)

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
        if session.terminal_app == "orca":
            return self._focus_orca(session)
        if session.tty:
            ok, msg = self._focus_iterm(session.tty, session.terminal_id)
            if ok:
                return ok, msg
        if session.terminal_id:
            return self._focus_ghostty(session.terminal_id)
        return False, "未绑定可用终端窗口"

    def _activate_orca_app(self) -> bool:
        if AppKit is not None:
            try:
                with _autorelease_pool():
                    apps = AppKit.NSRunningApplication.runningApplicationsWithBundleIdentifier_("com.stablyai.orca")
                    if apps:
                        if apps[0].activateWithOptions_(AppKit.NSApplicationActivateIgnoringOtherApps):
                            return True
            except Exception:
                pass
        ok, _ = _osascript('tell application "Orca" to activate', timeout=2.0)
        return ok

    def _scan_orca_ax_tabs_and_composers(self, win: Any) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """剪枝扫描 Orca 窗口标签页与各分屏输入框（跳过聊天正文消息树，~150ms）。"""
        tabs: list[dict[str, Any]] = []
        composers: list[dict[str, Any]] = []

        def _walk(el: Any, depth: int = 0, tab_group_rect: tuple[float, float, float, float] | None = None) -> None:
            if depth > 25:
                return
            role = str(_ax_attr(el, "AXRole") or "")
            desc = str(_ax_attr(el, "AXDescription") or "")
            title = str(_ax_attr(el, "AXTitle") or "")
            if desc in ("对话", "Conversation") or title in ("对话", "Conversation"):
                return
            cls = list(_ax_attr(el, "AXDOMClassList") or [])
            cur_rect = tab_group_rect
            if any(str(c) == "group/tab-group" for c in cls):
                cur_rect = _ax_rect(el) or tab_group_rect

            if role == "AXButton" and _ax_attr(el, "AXRoleDescription") == "sortable" and "h-pill" in cls:
                label = ""
                for ch in (_ax_attr(el, "AXChildren") or []):
                    if _ax_attr(ch, "AXRole") == "AXStaticText":
                        label = str(_ax_attr(ch, "AXValue") or "").strip()
                        break
                if not label:
                    label = title
                tabs.append(
                    {
                        "el": el,
                        "label": label,
                        "active": "bg-pill-active-bg" in cls,
                        "rect": _ax_rect(el),
                        "group_rect": cur_rect,
                    }
                )
                return
            if role == "AXTextArea":
                composers.append({"el": el, "rect": _ax_rect(el)})
                return
            for ch in (_ax_attr(el, "AXChildren") or []):
                _walk(ch, depth + 1, cur_rect)

        _walk(win)
        return tabs, composers

    def _switch_orca_sidebar_ax(self, win: Any, session: SessionRecord) -> bool:
        """在 Orca 左侧栏切换 Bot 或文件夹工作区（不依赖 worktree activate）。"""
        target_bot = (session.orca_bot_name or "").strip()
        target_ws = (session.orca_workspace_name or "").strip()
        is_bot_group = (session.orca_session_id or "").startswith("bot-group-member-")

        def _collect_texts(el: Any, depth: int = 0) -> list[str]:
            if depth > 4:
                return []
            res: list[str] = []
            if _ax_attr(el, "AXRole") == "AXStaticText":
                v = str(_ax_attr(el, "AXValue") or "").strip()
                if v:
                    res.append(v)
            for ch in (_ax_attr(el, "AXChildren") or []):
                res.extend(_collect_texts(ch, depth + 1))
            return res

        def _find_and_press(el: Any, depth: int = 0) -> bool:
            if depth > 22:
                return False
            role = str(_ax_attr(el, "AXRole") or "")
            desc = str(_ax_attr(el, "AXDescription") or "")
            title = str(_ax_attr(el, "AXTitle") or "")
            if desc in ("对话", "Conversation") or title in ("对话", "Conversation"):
                return False

            if target_bot and role == "AXGroup":
                children = _ax_attr(el, "AXChildren") or []
                direct_texts = [
                    str(_ax_attr(c, "AXValue") or "").strip()
                    for c in children
                    if _ax_attr(c, "AXRole") == "AXStaticText"
                ]
                if target_bot in direct_texts:
                    # 机器人主聊天：点击其「主聊天」按钮；群聊成员：优先点击包含群聊名的容器或回退主聊天
                    for c in children:
                        if _ax_attr(c, "AXRole") == "AXButton":
                            bt = str(_ax_attr(c, "AXTitle") or _ax_attr(c, "AXDescription") or "")
                            if (not is_bot_group) and ("主聊天" in bt or "Home" in bt):
                                return AS.AXUIElementPerformAction(c, "AXPress") == 0
                    for c in children:
                        if _ax_attr(c, "AXRole") == "AXButton":
                            bt = str(_ax_attr(c, "AXTitle") or "")
                            if "主聊天" in bt or "Home" in bt:
                                return AS.AXUIElementPerformAction(c, "AXPress") == 0

            if (not target_bot) and target_ws and role == "AXList" and (desc in ("工作树", "Worktrees") or title in ("工作树", "Worktrees")):
                for row in (_ax_attr(el, "AXChildren") or []):
                    texts = _collect_texts(row, 0)
                    if target_ws in texts:
                        # 尝试直接按该工作区行或其内部非折叠按钮
                        if AS.AXUIElementPerformAction(row, "AXPress") == 0:
                            return True
                        for sub in (_ax_attr(row, "AXChildren") or []):
                            if _ax_attr(sub, "AXRole") == "AXGroup":
                                if AS.AXUIElementPerformAction(sub, "AXPress") == 0:
                                    return True

            for ch in (_ax_attr(el, "AXChildren") or []):
                if _find_and_press(ch, depth + 1):
                    return True
            return False

        return _find_and_press(win)

    def _focus_orca_via_cli_computer(self, session: SessionRecord, cli: str) -> tuple[bool, str]:
        """当常驻 Python 进程尚未授予系统辅助功能权限时，自动借道 Orca 官方 computer 子命令点击目标标签。"""
        candidates = [session.orca_tab_title, session.title]
        for query in ("关闭选项卡", "Close tab"):
            try:
                proc = subprocess.run(
                    [cli, "computer", "get-app-state", "--app", "Orca", "--no-screenshot", "--query", query, "--json"],
                    capture_output=True,
                    text=True,
                    timeout=5.0,
                    check=False,
                )
                if proc.returncode != 0 or not proc.stdout:
                    continue
                data = json.loads(proc.stdout)
                tree_text = str(((data.get("result") or {}).get("snapshot") or {}).get("treeText") or "")
            except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
                continue

            best_idx: int | None = None
            best_score = 0
            for line in tree_text.splitlines():
                m = re.match(r"^\s*(\d+)\s+sortable\s+(.*)$", line)
                if not m:
                    continue
                idx = int(m.group(1))
                raw_txt = m.group(2)
                # 去掉尾部的「关闭选项卡 ...」和头部状态前缀，避免干扰匹配
                cleaned = re.split(r"\s*(?:关闭选项卡|Close tab)\b", raw_txt, maxsplit=1)[0]
                cleaned = re.sub(r"^(?:工作中|未读的代理完成|未读|Working|Unread)\s+", "", cleaned).strip()
                sc = _label_match_score(cleaned, candidates)
                if sc > best_score:
                    best_score = sc
                    best_idx = idx

            if best_idx is not None and best_score >= 60:
                try:
                    click_proc = subprocess.run(
                        [cli, "computer", "click", "--app", "Orca", "--element-index", str(best_idx), "--no-screenshot", "--json"],
                        capture_output=True,
                        text=True,
                        timeout=4.0,
                        check=False,
                    )
                    if click_proc.returncode == 0:
                        return True, "已直达 Orca 对话"
                except (OSError, subprocess.SubprocessError):
                    pass
        return False, "未匹配到 Orca 标签"

    def _focus_orca(self, session: SessionRecord) -> tuple[bool, str]:
        pid = _orca_pid()
        if not pid:
            return False, "Orca 未运行"

        cli = find_orca_cli()

        # 1) Orca 内置终端：直接走官方 `orca terminal switch` + 激活窗口
        if session.orca_kind == "terminal" and session.terminal_id and cli:
            try:
                proc = subprocess.run(
                    [cli, "terminal", "switch", "--terminal", session.terminal_id, "--json"],
                    capture_output=True,
                    text=True,
                    timeout=3.0,
                    check=False,
                )
                self._activate_orca_app()
                if proc.returncode == 0:
                    return True, "已直达 Orca 终端"
            except (OSError, subprocess.SubprocessError):
                pass

        # 2) Orca 对话页：先唤起窗口，按需切工作区，再精准点击标签并聚焦该分屏输入框
        was_front = (self.frontmost_app() == "orca")
        self._activate_orca_app()
        if not was_front:
            time.sleep(0.06)

        # 若目标在非当前 Git worktree，先走官方 CLI 切工作区
        if (
            cli
            and session.orca_workspace_kind == "git"
            and session.orca_worktree_selector
            and not session.orca_is_active_ws
        ):
            try:
                subprocess.run(
                    [cli, "worktree", "activate", "--worktree", session.orca_worktree_selector, "--json"],
                    capture_output=True,
                    text=True,
                    timeout=3.0,
                    check=False,
                )
                time.sleep(0.22)
            except (OSError, subprocess.SubprocessError):
                pass

        candidates = [session.orca_tab_title, session.title]

        # 路径 A：高速原生 AXUIElement（~150ms，自带 autorelease_pool + 分屏输入框聚焦）
        if _ax_trusted():
            with _autorelease_pool():
                app = AS.AXUIElementCreateApplication(pid)
                wins = _ax_attr(app, "AXWindows") or []
                if wins:
                    win = wins[0]
                    tabs, composers = self._scan_orca_ax_tabs_and_composers(win)
                    best_tab = max(
                        tabs,
                        key=lambda t: _label_match_score(t["label"], candidates),
                        default=None,
                    )
                    best_score = _label_match_score(best_tab["label"], candidates) if best_tab else 0

                    # 当前工作区未找到标签时，尝试在侧边栏切换 Bot / 文件夹工作区后再扫一次
                    if best_score < 60 and (session.orca_bot_name or session.orca_workspace_name):
                        if self._switch_orca_sidebar_ax(win, session):
                            time.sleep(0.25)
                            tabs, composers = self._scan_orca_ax_tabs_and_composers(win)
                            best_tab = max(
                                tabs,
                                key=lambda t: _label_match_score(t["label"], candidates),
                                default=None,
                            )
                            best_score = _label_match_score(best_tab["label"], candidates) if best_tab else 0

                    if best_tab is not None and best_score >= 60:
                        AS.AXUIElementPerformAction(best_tab["el"], "AXPress")
                        # 若当前为多栏分屏，顺手把输入光标落进该分屏的输入框，切过去立刻能打字
                        grect = best_tab.get("group_rect")
                        if grect:
                            gx, gy, gw, gh = grect
                            for ta in composers:
                                tr = ta.get("rect")
                                if not tr:
                                    continue
                                tx, ty, tw, th = tr
                                cx, cy = tx + tw * 0.5, ty + th * 0.5
                                if gx - 8 <= cx <= gx + gw + 8 and gy - 8 <= cy <= gy + gh + 8:
                                    try:
                                        AS.AXUIElementSetAttributeValue(ta["el"], "AXFocused", True)
                                    except Exception:
                                        pass
                                    break
                        return True, "已直达 Orca 对话"

        # 路径 B：免配置兜底（当 launchd 托管 Python 未授系统 AX 权限时借道 Orca 自带权限）
        elif cli:
            ok, msg = self._focus_orca_via_cli_computer(session, cli)
            if ok:
                return ok, msg

        return True, "已切到 Orca 窗口"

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
