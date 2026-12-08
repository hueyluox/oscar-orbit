"""纯本地 Orca 会话发现模块（通过官方 orca CLI + 只读本地 SQLite 映射，零外网、零抢焦）。"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import time
from typing import Any

from .agy_discovery import read_annotation_title
from .config import (
    ORCA_ACTIVE_HEARTBEAT_SECONDS,
    ORCA_APP_SUPPORT_DIR,
    ORCA_BOT_DORMANT_SECONDS,
    ORCA_DISCOVERY_INTERVAL_SECONDS,
    ORCA_IDLE_HEARTBEAT_SECONDS,
    ORCA_LAST_STATUS_DB,
    ORCA_ORCHESTRATION_DB,
    ORCA_SESSION_DB,
    ORCA_SESSIONS_DIR,
)

ORCA_CLI_CANDIDATES = (
    "/Applications/Orca.app/Contents/Resources/bin/orca",
    "/usr/local/bin/orca",
    "/opt/homebrew/bin/orca",
)


def find_orca_cli() -> str | None:
    """定位本机官方 orca CLI 可执行文件（兼容 LaunchAgent 精简 PATH）。"""
    env_cmd = (os.environ.get("ORCA_CLI_COMMAND") or "").strip()
    if env_cmd and os.path.isfile(env_cmd) and os.access(env_cmd, os.X_OK):
        return env_cmd
    found = shutil.which("orca")
    if found:
        return found
    for path in ORCA_CLI_CANDIDATES:
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    return None


def is_orca_running(proc_table: dict[int, tuple[int, str, str]] | None = None) -> bool:
    """轻量检测 Orca 桌面应用是否正在运行（不启动、不抢焦）。"""
    if proc_table is not None:
        for _pid, (_ppid, _tty, comm) in proc_table.items():
            if os.path.basename(comm) == "Orca" or "/Orca.app/Contents/MacOS/Orca" in comm:
                return True
        return False
    try:
        proc = subprocess.run(
            ["pgrep", "-x", "Orca"],
            capture_output=True,
            text=True,
            timeout=1.0,
            check=False,
        )
        return proc.returncode == 0 and bool((proc.stdout or "").strip())
    except (OSError, subprocess.SubprocessError):
        return False


def _db_signature(db_path: Path) -> tuple[float, int, float, int]:
    """用主库与 WAL 文件的 mtime/size 构造轻量签名，无变化时零 SQL 开销。"""
    def _stat(p: Path) -> tuple[float, int]:
        try:
            st = p.stat()
            return st.st_mtime, st.st_size
        except OSError:
            return 0.0, 0

    m1, s1 = _stat(db_path)
    m2, s2 = _stat(Path(str(db_path) + "-wal"))
    return (m1, s1, m2, s2)


class OrcaSessionDbCache:
    """只读缓存 Orca agent-session-domain.db 中的 nativeId 映射与标签槽位序号。"""

    def __init__(self, db_path: Path = ORCA_SESSION_DB) -> None:
        self.db_path = db_path
        self._sig: tuple[float, int, float, int] = (0.0, 0, 0.0, 0)
        self.sid_to_native: dict[str, str] = {}
        self.native_to_sid: dict[str, str] = {}
        self.sid_to_pos: dict[str, int] = {}
        self.sid_to_provider: dict[str, str] = {}

    def refresh(self, force: bool = False) -> None:
        if not self.db_path.is_file():
            self.sid_to_native.clear()
            self.native_to_sid.clear()
            self.sid_to_pos.clear()
            self.sid_to_provider.clear()
            return
        sig = _db_signature(self.db_path)
        if not force and sig == self._sig and self.sid_to_native:
            return
        con = None
        try:
            con = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True, timeout=0.4)
            sid_to_native: dict[str, str] = {}
            native_to_sid: dict[str, str] = {}
            sid_to_provider: dict[str, str] = {}
            for sid, nid, prov in con.execute(
                "SELECT session_id, adopted_native_id, json_extract(record_json, '$.provider') "
                "FROM agent_session_records"
            ):
                sid_s = str(sid or "").strip()
                nid_s = str(nid or "").strip()
                prov_s = str(prov or "").strip()
                if not sid_s:
                    continue
                if prov_s:
                    sid_to_provider[sid_s] = prov_s
                if nid_s:
                    sid_to_native[sid_s] = nid_s
                    native_to_sid[nid_s] = sid_s

            sid_to_pos: dict[str, int] = {}
            for sid, pos in con.execute("SELECT session_id, position FROM agent_session_tabs"):
                sid_s = str(sid or "").strip()
                if sid_s and pos is not None:
                    sid_to_pos[sid_s] = int(pos)

            self.sid_to_native = sid_to_native
            self.native_to_sid = native_to_sid
            self.sid_to_pos = sid_to_pos
            self.sid_to_provider = sid_to_provider
            self._sig = sig
        except (sqlite3.Error, OSError):
            pass
        finally:
            if con is not None:
                try:
                    con.close()
                except Exception:
                    pass

    def lookup_sid_by_native_id(self, native_id: str) -> str:
        if not native_id:
            return ""
        if native_id in self.native_to_sid:
            return self.native_to_sid[native_id]
        self.refresh()
        return self.native_to_sid.get(native_id, "")


def _is_generic_bot_annotation(title: str) -> bool:
    low = (title or "").strip().lower()
    return low.startswith("first-run bot setup") or low == "getting set up"


def _pick_display_title(
    agent: dict[str, Any],
    worktree: dict[str, Any],
    ann_title: str,
    is_bot_home: bool,
    bot_name: str,
) -> str:
    """为 M5 圆屏挑选最清晰、简短的会话标题（保留原始标签名用于精确切窗）。"""
    task_title = str(agent.get("taskTitle") or "").strip()
    display_name = str(agent.get("displayName") or "").strip()
    conv_name = str(agent.get("conversationName") or "").strip()
    prompt = str(agent.get("prompt") or "").strip()
    ws_name = str(worktree.get("displayName") or worktree.get("repo") or "").strip()
    sid = str(agent.get("orcaSessionId") or "")

    if task_title:
        return task_title
    if display_name:
        return display_name

    if is_bot_home and bot_name:
        if sid.startswith("bot-group-member-"):
            return f"{bot_name} · 群协作"
        if ann_title and not _is_generic_bot_annotation(ann_title):
            return f"{bot_name} · {ann_title}"
        if conv_name and conv_name not in ("Home", bot_name):
            return f"{bot_name} · {conv_name}"
        return bot_name

    # Antigravity 在本地 annotations/*.pbtxt 中有高质量短标题，优先采用（与 iTerm2 口径一致）
    if ann_title and not _is_generic_bot_annotation(ann_title):
        return ann_title

    if conv_name and conv_name != "Home":
        return conv_name
    if prompt:
        return prompt
    if ws_name and ws_name != "~":
        return ws_name
    return "Orca 会话"


def _pick_tab_title(agent: dict[str, Any], worktree: dict[str, Any]) -> str:
    """提取 Orca 界面标签栏上实际显示的文字，用于 AXUIElement 精确点击切窗。"""
    for field in ("displayName", "conversationName", "taskTitle"):
        val = str(agent.get(field) or "").strip()
        if val:
            return val
    act = agent.get("activity") if isinstance(agent.get("activity"), dict) else {}
    act_title = str(act.get("title") or "").strip()
    if act_title:
        return act_title
    return str(worktree.get("displayName") or "").strip()


def _normalize_orca_state(agent: dict[str, Any], active_subagents: int) -> str:
    """将 Orca worktree ps 的多维状态折叠为统一状态名。"""
    raw_state = str(agent.get("state") or "").strip().lower()
    ma = agent.get("mainAgent") if isinstance(agent.get("mainAgent"), dict) else {}
    ma_state = str(ma.get("state") or "").strip().lower()
    ma_outcome = str(ma.get("outcome") or "").strip().lower()
    act = agent.get("activity") if isinstance(agent.get("activity"), dict) else {}
    act_state = str(act.get("status") or "").strip().lower()
    interrupted = bool(agent.get("interrupted"))

    if raw_state in ("waiting", "blocked") or ma_state in ("waiting", "blocked") or act_state in ("waiting", "blocked"):
        return "waiting"
    if raw_state == "error" or ma_state == "error" or ma_outcome in ("error", "failed"):
        return "error"
    if raw_state == "working" or ma_state == "working":
        return "swarm" if active_subagents > 0 else "working"
    if interrupted or ma_outcome in ("interrupted", "canceled", "cancelled"):
        return "interrupted"
    if raw_state == "done" or ma_state == "done":
        return "done"
    return "idle"


def parse_orca_worktree_ps(
    payload: dict[str, Any],
    terminal_by_pane: dict[str, str],
    db_cache: OrcaSessionDbCache,
    now: float | None = None,
    bot_dormant_seconds: float = ORCA_BOT_DORMANT_SECONDS,
) -> dict[str, Any]:
    """解析 `orca worktree ps --json` 输出，返回规范化会话、nativeId 别名表和子代理归属表。"""
    ts = now if now is not None else time.time()
    result = payload.get("result") if isinstance(payload.get("result"), dict) else {}
    worktrees = result.get("worktrees") if isinstance(result.get("worktrees"), list) else []

    sessions: list[dict[str, Any]] = []
    native_to_orca: dict[str, str] = {}
    child_to_parent: dict[str, str] = {}
    pane_to_orca: dict[str, str] = {}

    for wt in worktrees:
        if not isinstance(wt, dict) or wt.get("isArchived"):
            continue
        agents = wt.get("agents")
        if not isinstance(agents, list) or not agents:
            continue

        wt_id = str(wt.get("worktreeId") or "").strip()
        ws_kind = str(wt.get("workspaceKind") or "").strip()
        ws_name = str(wt.get("displayName") or wt.get("repo") or "").strip()
        ws_path = str(wt.get("path") or "").strip()
        is_active_ws = bool(wt.get("isActive"))
        is_bot_home = bool(wt.get("botHome"))
        bot_name = str(wt.get("bot") or "").strip()
        addr = wt.get("address") if isinstance(wt.get("address"), dict) else {}
        wt_selector = str(addr.get("worktree") or wt_id).strip()

        for ag in agents:
            if not isinstance(ag, dict):
                continue
            sid = str(ag.get("orcaSessionId") or "").strip()
            if not sid:
                continue
            orca_key = f"orca:{sid}"

            # 先登记所有子代理 providerId，即使父会话被过滤也不让子代理冒出成孤儿卡片
            children = ag.get("children") if isinstance(ag.get("children"), list) else []
            active_subagents = 0
            for ch in children:
                if not isinstance(ch, dict):
                    continue
                ch_pid = str(ch.get("providerId") or "").strip()
                if ch_pid:
                    child_to_parent[ch_pid] = orca_key
                if str(ch.get("kind") or "") == "agent" and str(ch.get("state") or "").lower() in (
                    "working",
                    "waiting",
                    "blocked",
                ):
                    active_subagents += 1

            act = ag.get("activity") if isinstance(ag.get("activity"), dict) else {}
            if act.get("listed") is False:
                continue

            orca_state = _normalize_orca_state(ag, active_subagents)
            unread = bool(act.get("unread"))
            updated_ms = ag.get("updatedAt") or ag.get("stateStartedAt") or 0
            updated_at = float(updated_ms) / 1000.0 if updated_ms else ts
            started_ms = ag.get("stateStartedAt") or updated_ms or 0
            state_started_at = float(started_ms) / 1000.0 if started_ms else ts

            # Bot 常驻主聊天长期处于 done 且无未读时跳过，避免占满 C152 12 槽外圈；
            # 一旦 Bot 开工、等待、出错、未读或在 15 分钟内刚活跃则立刻上屏。
            if is_bot_home:
                is_hot = orca_state in ("working", "swarm", "waiting", "error") or unread
                recently_active = (ts - updated_at) <= bot_dormant_seconds
                if not is_hot and not recently_active:
                    continue

            pane_key = str(ag.get("paneKey") or "").strip()
            is_chat = pane_key.startswith("structured-agent-session-")
            orca_kind = "chat" if is_chat else "terminal"
            terminal_handle = "" if is_chat else terminal_by_pane.get(pane_key, "")
            agent_type = str(ag.get("agentType") or db_cache.sid_to_provider.get(sid) or "").strip()
            native_id = db_cache.sid_to_native.get(sid, "")
            slot_order = db_cache.sid_to_pos.get(sid, 0)

            if native_id:
                native_to_orca[native_id] = orca_key
            if pane_key:
                pane_to_orca[pane_key] = orca_key

            ann_title = read_annotation_title(native_id) if (native_id and agent_type == "antigravity") else ""
            title = _pick_display_title(ag, wt, ann_title, is_bot_home, bot_name)
            tab_title = _pick_tab_title(ag, wt)

            sessions.append(
                {
                    "key": orca_key,
                    "orca_session_id": sid,
                    "conversation_id": native_id,
                    "orca_kind": orca_kind,
                    "orca_agent_type": agent_type,
                    "terminal_id": terminal_handle,
                    "orca_pane_key": pane_key,
                    "orca_worktree_id": wt_id,
                    "orca_worktree_selector": wt_selector,
                    "orca_workspace_kind": ws_kind,
                    "orca_workspace_name": ws_name,
                    "orca_bot_name": bot_name if is_bot_home else "",
                    "orca_tab_title": tab_title,
                    "orca_is_active_ws": is_active_ws,
                    "cwd": ws_path,
                    "title": title,
                    "orca_state": orca_state,
                    "unread": unread,
                    "active_subagents": active_subagents,
                    "tool_name": str(ag.get("toolName") or "").strip(),
                    "slot_order": slot_order,
                    "updated_at": updated_at,
                    "state_started_at": state_started_at,
                }
            )

    return {
        "sessions": sessions,
        "native_to_orca": native_to_orca,
        "child_to_parent": child_to_parent,
        "pane_to_orca": pane_to_orca,
    }


class OrcaLocalDiscovery:
    """按需发现本机 Orca 活跃会话（Chat + 内置终端），以 DB/WAL 文件变更触发节流，避免高频冷启动 114 MB CLI。"""

    def __init__(
        self,
        db_path: Path = ORCA_SESSION_DB,
        sessions_dir: Path = ORCA_SESSIONS_DIR,
        watch_dbs: tuple[Path, ...] | None = None,
    ) -> None:
        self.db_cache = OrcaSessionDbCache(db_path=db_path)
        self.sessions_dir = sessions_dir
        self._watch_dbs: tuple[Path, ...] = (
            watch_dbs
            if watch_dbs is not None
            else (db_path, ORCA_LAST_STATUS_DB)
        )
        self._last_cli_state_sig: tuple[Any, ...] = ()
        self._last_wal_stat_sig: tuple[tuple[float, int, float, int], ...] = ()
        self._cached_semantic_sig: tuple[Any, ...] = ()
        self._cli_path: str | None = None

    def _read_semantic_signature(self) -> tuple[Any, ...]:
        """0.5ms 只读 SQLite 提取真正需要同步的结构化变化（标签增删 + 回合启停状态），忽略流式吐字 WAL 噪音。"""
        db_path = self.db_cache.db_path
        tabs_sig: tuple[tuple[str, int], ...] = ()
        turns_sig: tuple[tuple[str, int], ...] = ()
        if db_path.is_file():
            con = None
            try:
                con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=0.3)
                tabs_sig = tuple(
                    (str(sid or ""), int(pos or 0))
                    for sid, pos in con.execute("SELECT session_id, position FROM agent_session_tabs ORDER BY position, session_id")
                )
                turns_sig = tuple(
                    (str(sid or ""), 1 if tid else 0)
                    for sid, tid in con.execute("SELECT session_id, derived_turn_item_id FROM journal_chat_state ORDER BY session_id")
                )
            except (sqlite3.Error, OSError):
                # 测试用临时文件或无标准表结构时退回文件 stat 签名
                return tuple(_db_signature(p) for p in self._watch_dbs)
            finally:
                if con is not None:
                    try:
                        con.close()
                    except Exception:
                        pass
        # last-status.db 仅在终端型 agent（Claude/Codex）状态变化时更新，纳入签名
        extra_sigs = tuple(_db_signature(p) for p in self._watch_dbs if p != db_path)
        return (tabs_sig, turns_sig, extra_sigs)

    def state_files_signature(self) -> tuple[Any, ...]:
        """先 0.1ms 纯 stat() 拦截无变化周期；WAL 有变动时再用 0.5ms 只读 SQLite 过滤掉流式吐字噪音。"""
        wal_sig = tuple(_db_signature(p) for p in self._watch_dbs)
        if wal_sig == self._last_wal_stat_sig and self._cached_semantic_sig:
            return self._cached_semantic_sig
        self._last_wal_stat_sig = wal_sig
        self._cached_semantic_sig = self._read_semantic_signature()
        return self._cached_semantic_sig

    def should_poll_cli(
        self,
        now: float,
        last_poll_ts: float,
        has_active_orca: bool = False,
        force_hint: bool = False,
    ) -> bool:
        """只有首次、DB/WAL 真变化（带防抖）或超长兜底心跳到期时，才允许拉起 `orca` CLI。"""
        if last_poll_ts <= 0.0:
            return True
        elapsed = now - last_poll_ts
        if elapsed < ORCA_DISCOVERY_INTERVAL_SECONDS:
            return False
        if force_hint:
            return True
        sig = self.state_files_signature()
        if sig != self._last_cli_state_sig:
            return True
        heartbeat = ORCA_ACTIVE_HEARTBEAT_SECONDS if has_active_orca else ORCA_IDLE_HEARTBEAT_SECONDS
        return elapsed >= heartbeat

    def cli_path(self) -> str | None:
        if self._cli_path and os.path.isfile(self._cli_path):
            return self._cli_path
        self._cli_path = find_orca_cli()
        return self._cli_path

    def lookup_orca_key_by_native_id(self, native_id: str) -> str:
        sid = self.db_cache.lookup_sid_by_native_id(native_id)
        return f"orca:{sid}" if sid else ""

    def has_orca_session_marker(self, native_id: str) -> bool:
        """判断给定 Antigravity conversationId 是否为主对话（非子代理）。"""
        if not native_id:
            return False
        if self.db_cache.lookup_sid_by_native_id(native_id):
            return True
        return (self.sessions_dir / f"{native_id}.json").is_file()

    def _fetch_terminal_handles(self, cli: str) -> dict[str, str]:
        """仅当工作区存在 liveTerminalCount > 0 时查询一次 terminal list，建立 paneKey -> handle。"""
        try:
            proc = subprocess.run(
                [cli, "terminal", "list", "--json"],
                capture_output=True,
                text=True,
                timeout=2.5,
                check=False,
            )
            if proc.returncode != 0 or not proc.stdout:
                return {}
            data = json.loads(proc.stdout)
        except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
            return {}

        mapping: dict[str, str] = {}
        terms = ((data.get("result") or {}).get("terminals") or []) if isinstance(data, dict) else []
        for item in terms:
            if not isinstance(item, dict):
                continue
            handle = str(item.get("handle") or item.get("terminal") or "").strip()
            tab_id = str(item.get("tabId") or "").strip()
            leaf_id = str(item.get("leafId") or "").strip()
            if handle and tab_id and leaf_id:
                mapping[f"{tab_id}:{leaf_id}"] = handle
        return mapping

    def scan(self, proc_table: dict[int, tuple[int, str, str]] | None = None) -> dict[str, Any] | None:
        """扫描 Orca 实时会话；若 Orca 未运行返回空结果，若本次 CLI 瞬时超时返回 None 以保留上一帧。"""
        if not is_orca_running(proc_table):
            self._last_cli_state_sig = ()
            return {
                "running": False,
                "sessions": [],
                "native_to_orca": {},
                "child_to_parent": {},
                "pane_to_orca": {},
            }
        cli = self.cli_path()
        if not cli:
            return None

        sig_before = self.state_files_signature()
        try:
            proc = subprocess.run(
                [cli, "worktree", "ps", "--json"],
                capture_output=True,
                text=True,
                timeout=3.0,
                check=False,
            )
            if proc.returncode != 0 or not proc.stdout:
                return None
            payload = json.loads(proc.stdout)
        except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
            return None

        if not isinstance(payload, dict) or not payload.get("ok"):
            return None

        self.db_cache.refresh()
        self._last_cli_state_sig = sig_before

        worktrees = ((payload.get("result") or {}).get("worktrees") or [])
        has_live_terminals = any(
            isinstance(wt, dict) and int(wt.get("liveTerminalCount") or 0) > 0
            for wt in worktrees
        )
        terminal_by_pane = self._fetch_terminal_handles(cli) if has_live_terminals else {}
        parsed = parse_orca_worktree_ps(payload, terminal_by_pane, self.db_cache)
        parsed["running"] = True
        return parsed
