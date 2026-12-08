"""纯本地 Antigravity CLI (agy) 进程与真实中文标题发现模块（零外网、零 OAuth）。"""

from __future__ import annotations

import os
from pathlib import Path
import re
import subprocess
from typing import Any

from .config import AGY_ANNOTATIONS_DIR

UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
TITLE_PBTXT_RE = re.compile(r'^title:\s*"((?:[^"\\]|\\.)*)"', re.MULTILINE)


def _unescape_pbtxt(raw: str) -> str:
    """解码 protobuf text format 里的转义字符（含 UTF-8 八进制序列或常规引号）。"""
    if not raw:
        return ""
    try:
        # pbtxt 字符串可能包含 \" 或 \n，通常中文直接为 UTF-8 文本
        return bytes(raw, "utf-8").decode("unicode_escape") if "\\u" in raw else raw.replace('\\"', '"').replace("\\\\", "\\")
    except Exception:
        return raw


def read_annotation_title(conversation_id: str) -> str:
    """直接读取本地 ~/.gemini/antigravity-cli/annotations/<uuid>.pbtxt 里的真实标题。"""
    if not conversation_id:
        return ""
    path = AGY_ANNOTATIONS_DIR / f"{conversation_id}.pbtxt"
    if not path.is_file():
        return ""
    try:
        content = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    match = TITLE_PBTXT_RE.search(content)
    if not match:
        return ""
    return _unescape_pbtxt(match.group(1)).strip()


def _load_process_table() -> dict[int, tuple[int, str, str]]:
    """读取本机进程表：{pid: (ppid, tty, comm)}。"""
    try:
        out = subprocess.check_output(
            ["ps", "-axo", "pid=,ppid=,tty=,comm="],
            text=True,
            timeout=2.0,
        )
    except (OSError, subprocess.SubprocessError):
        return {}
    table: dict[int, tuple[int, str, str]] = {}
    for line in out.splitlines():
        parts = line.split(None, 3)
        if len(parts) < 4:
            continue
        try:
            pid = int(parts[0])
            ppid = int(parts[1])
        except ValueError:
            continue
        tty = parts[2].strip()
        comm = parts[3].strip()
        table[pid] = (ppid, tty, comm)
    return table


def detect_parent_terminal(pid: int, proc_table: dict[int, tuple[int, str, str]]) -> str:
    """顺着父进程链识别该 agy 运行在 iTerm2、Ghostty 还是 Orca 里。"""
    cur = pid
    for _ in range(10):
        entry = proc_table.get(cur)
        if not entry:
            break
        ppid, _tty, comm = entry
        low = comm.lower()
        if "iterm" in low:
            return "iterm"
        if "ghostty" in low:
            return "ghostty"
        if "orca" in low:
            return "orca"
        if ppid <= 1 or ppid == cur:
            break
        cur = ppid
    return "other"


def _find_open_cli_logs(pids: list[int]) -> dict[int, Path]:
    """用一次轻量 lsof -n -P 查询全部 agy 进程打开的 cli-*.log 文件。"""
    if not pids:
        return {}
    pid_arg = ",".join(str(p) for p in pids)
    try:
        out = subprocess.check_output(
            ["lsof", "-n", "-P", "-p", pid_arg, "-Fpn"],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=2.5,
        )
    except (OSError, subprocess.SubprocessError):
        return {}
    found: dict[int, Path] = {}
    cur_pid = 0
    for line in out.splitlines():
        if not line:
            continue
        tag, val = line[0], line[1:]
        if tag == "p":
            try:
                cur_pid = int(val)
            except ValueError:
                cur_pid = 0
        elif tag == "n" and cur_pid and cur_pid not in found:
            if "/antigravity-cli/log/cli-" in val and val.endswith(".log"):
                found[cur_pid] = Path(val)
    return found


def _extract_conversation_from_log(log_path: Path, annotation_ids: set[str]) -> tuple[str, float]:
    """从 agy 日志尾部快速提取最近活跃且有对应标题的 conversation_id 与文件 mtime。"""
    try:
        stat = log_path.stat()
        mtime = stat.st_mtime
        size = stat.st_size
        read_len = min(size, 262144)
        with log_path.open("rb") as fh:
            if size > read_len:
                fh.seek(size - read_len)
            tail = fh.read(read_len).decode("utf-8", errors="ignore")
    except OSError:
        return "", 0.0

    uuids = UUID_RE.findall(tail)
    # 倒序优先找在 annotations 里有标题的对话 ID
    seen: set[str] = set()
    first_any = ""
    for uid in reversed(uuids):
        if uid in seen:
            continue
        seen.add(uid)
        if not first_any:
            first_any = uid
        if uid in annotation_ids:
            return uid, mtime
    return first_any, mtime


class AgyLocalDiscovery:
    """扫描本机运行中的 agy 会话并补全真实中文标题与终端归属。"""

    def __init__(self) -> None:
        self._pid_conv_cache: dict[int, tuple[float, str]] = {}
        self.last_proc_table: dict[int, tuple[int, str, str]] = {}

    def scan(self) -> list[dict[str, Any]]:
        proc_table = _load_process_table()
        self.last_proc_table = proc_table
        agy_procs: list[tuple[int, str, str]] = []
        for pid, (ppid, tty, comm) in proc_table.items():
            base = os.path.basename(comm)
            if base != "agy":
                continue
            if not tty or tty == "??":
                continue
            # 如果父进程也是 agy（例如子进程），跳过以避免同 tty 重复计数
            parent = proc_table.get(ppid)
            if parent and os.path.basename(parent[2]) == "agy":
                continue
            term_app = detect_parent_terminal(pid, proc_table)
            agy_procs.append((pid, tty.replace("/dev/", ""), term_app))

        if not agy_procs:
            self._pid_conv_cache.clear()
            return []

        pids = [p[0] for p in agy_procs]
        logs_by_pid = _find_open_cli_logs(pids)

        annotation_ids: set[str] = set()
        if AGY_ANNOTATIONS_DIR.is_dir():
            try:
                annotation_ids = {
                    p.stem for p in AGY_ANNOTATIONS_DIR.iterdir() if p.suffix == ".pbtxt"
                }
            except OSError:
                annotation_ids = set()

        results: list[dict[str, Any]] = []
        alive_pids = set(pids)
        for dead in list(self._pid_conv_cache.keys()):
            if dead not in alive_pids:
                del self._pid_conv_cache[dead]

        for pid, tty, term_app in sorted(agy_procs, key=lambda x: (x[1], x[0])):
            log_path = logs_by_pid.get(pid)
            conv_id = ""
            log_mtime = 0.0
            if log_path:
                try:
                    log_mtime = log_path.stat().st_mtime
                except OSError:
                    log_mtime = 0.0
                cached = self._pid_conv_cache.get(pid)
                if cached and cached[0] == log_mtime and cached[1]:
                    conv_id = cached[1]
                else:
                    conv_id, log_mtime = _extract_conversation_from_log(log_path, annotation_ids)
                    self._pid_conv_cache[pid] = (log_mtime, conv_id)

            title = read_annotation_title(conv_id) if conv_id else ""
            results.append(
                {
                    "pid": pid,
                    "tty": tty,
                    "terminal_app": term_app,
                    "conversation_id": conv_id,
                    "title": title,
                    "log_mtime": log_mtime,
                }
            )
        return results
