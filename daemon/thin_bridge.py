"""M5Stack StopWatch C152 双模高清推帧桥（局域网 Wi-Fi TCP 无线主通道 + USB CDC 自动兜底）。

- Wi-Fi TCP 监听 0.0.0.0:4662，使用本机 ~/.local/state/oscar-orbit/device_token 随机令牌鉴权；
- USB-CDC 串口仍保持自动发现（VID 0x303A，拦截 Anker Billboard）；
- Wi-Fi 在线时优先走无线，插拔线无缝切换；同一套 CRC32 高清 JPEG 帧与 K/T 输入协议双通道 100% 通用。
"""

from __future__ import annotations

import glob
import json
import os
import re
import secrets
import select
import socket
import subprocess
import termios
import threading
import time
import zlib
from typing import Any, Callable

from .config import BLOCKED_SERIAL_SUBSTRINGS, C152_ALLOWED_VIDS, STATE_DIR

WIFI_TCP_PORT = 4662
TOKEN_FILE = STATE_DIR / "device_token"


def get_or_create_device_token() -> str:
    """获取或生成本机专属 32 位十六进制无线配对令牌（不进 Git，0600 权限）。"""
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    if TOKEN_FILE.is_file():
        tok = TOKEN_FILE.read_text(encoding="utf-8").strip()
        if len(tok) >= 16:
            return tok
    tok = secrets.token_hex(16)
    TOKEN_FILE.write_text(tok + "\n", encoding="utf-8")
    try:
        os.chmod(TOKEN_FILE, 0o600)
    except OSError:
        pass
    return tok


def discover_c152_ports() -> list[str]:
    candidates = [
        p for p in sorted(glob.glob("/dev/cu.usbmodem*"))
        if not any(bad in p for bad in BLOCKED_SERIAL_SUBSTRINGS)
    ]
    if not candidates:
        return []
    try:
        out = subprocess.check_output(["ioreg", "-p", "IOUSB", "-l", "-w", "0"], text=True, timeout=2.0)
    except (OSError, subprocess.SubprocessError):
        return []
    vids = {int(m) for m in re.findall(r'"idVendor"\s*=\s*(\d+)', out)}
    if not (vids & C152_ALLOWED_VIDS):
        return []
    return candidates


def _configure_fd(fd: int) -> None:
    attrs = termios.tcgetattr(fd)
    attrs[0] = 0
    attrs[1] = 0
    attrs[2] = termios.CS8 | termios.CREAD | termios.CLOCAL
    attrs[3] = 0
    attrs[4] = termios.B115200
    attrs[5] = termios.B115200
    attrs[6][termios.VMIN] = 0
    attrs[6][termios.VTIME] = 0
    termios.tcsetattr(fd, termios.TCSANOW, attrs)


class ThinDisplayBridge:
    """管理 C152 的 Wi-Fi TCP（主）与 USB CDC（备）双向高清推帧和原始按键/触摸回传。"""

    def __init__(
        self,
        on_input: Callable[[dict[str, Any]], None],
        on_device_state: Callable[[dict[str, Any]], None],
        tcp_port: int = WIFI_TCP_PORT,
    ) -> None:
        self._on_input = on_input
        self._on_device_state = on_device_state
        self.tcp_port = tcp_port
        self.token = get_or_create_device_token()

        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._latest_jpg: bytes | None = None
        self._latest_crc: int = 0
        # 方案 A：12 槽 PSRAM 预缓存牌组状态（仅对支持 psram 的 v2.3+ 固件启用，老固件自动退回整帧推）
        self._deck_active: int = 0
        self._deck_slots: list[tuple[bytes, int]] = []  # [(jpg, crc), ...]
        self._deck_statuses: str = ""  # 每个槽的状态码数字串，例如 "544666"，供 v2.5 本地外圈微动效使用
        self._deck_override: tuple[bytes, int, bool] | None = None  # (jpg, crc, is_clock)
        self._pending_haptic: tuple[int, int, int, int] | None = None  # (intensity, ms, count, gap_ms)
        self._input_settle_until: float = 0.0

        # Wi-Fi TCP 客户端状态
        self._tcp_sock: socket.socket | None = None
        self._tcp_addr: str = ""
        self._tcp_sent_crc: int = 0
        self._tcp_slot_crcs: dict[int, int] = {}
        self._tcp_sent_statuses: str = ""
        self._tcp_shown_slot: int = -1
        self._tcp_in_clock: bool = False
        self._tcp_override_crc: int = 0
        self._tcp_rx = bytearray()

        # USB CDC 串口状态
        self._usb_fd: int | None = None
        self._usb_port: str = ""
        self._usb_sent_crc: int = 0
        self._usb_rx = bytearray()

        self._dev_state: dict[str, Any] = {
            "connected": False,
            "link": "",
            "port": "",
            "ip": "",
            "rssi": None,
            "build": "",
            "batt": None,
            "chg": False,
            "ext": False,
            "actChg": False,
            "chgGuard": False,
            "vbat": None,
            "vbus": None,
            "decodeMs": None,
            "pushMs": None,
            "jpgBytes": None,
            "psramSlots": 0,
            "cachedSlots": 0,
        }
        self._threads: list[threading.Thread] = []

    def start(self) -> None:
        if any(t.is_alive() for t in self._threads):
            return
        t_wifi = threading.Thread(target=self._run_wifi_server, name="orbit-wifi-tcp", daemon=True)
        t_usb = threading.Thread(target=self._run_usb_loop, name="orbit-usb-cdc", daemon=True)
        t_wifi.start()
        t_usb.start()
        self._threads = [t_wifi, t_usb]

    def stop(self) -> None:
        self._stop.set()
        self._close_tcp()
        self._close_usb()

    def submit_frame(self, jpg_bytes: bytes, force: bool = False) -> None:
        crc = zlib.crc32(jpg_bytes) & 0xFFFFFFFF
        with self._lock:
            self._latest_jpg = jpg_bytes
            self._latest_crc = crc
            if force:
                self._tcp_sent_crc = 0
                self._usb_sent_crc = 0

    def submit_psram_deck(
        self,
        active_slot: int,
        slot_jpgs: list[bytes],
        override_jpg: bytes | None = None,
        is_clock: bool = False,
        force: bool = False,
        statuses: str = "",
    ) -> None:
        """提交当前活跃槽 + 最多 12 张会话卡到 PSRAM 后台缓存（自动按 CRC 去重，只推变化槽）。"""
        pairs = [(b, zlib.crc32(b) & 0xFFFFFFFF) for b in slot_jpgs[:12]]
        ov = (override_jpg, zlib.crc32(override_jpg) & 0xFFFFFFFF, bool(is_clock)) if override_jpg else None
        primary = override_jpg if override_jpg else (slot_jpgs[active_slot] if 0 <= active_slot < len(slot_jpgs) else b"")
        with self._lock:
            self._deck_active = max(0, min(active_slot, max(0, len(pairs) - 1)))
            self._deck_slots = pairs
            self._deck_statuses = statuses[:12]
            self._deck_override = ov
            if primary:
                self._latest_jpg = primary
                self._latest_crc = zlib.crc32(primary) & 0xFFFFFFFF
            if force:
                self._tcp_sent_crc = 0
                self._usb_sent_crc = 0
                self._tcp_override_crc = 0

    def request_haptic(self, intensity: int = 90, duration_ms: int = 35, count: int = 1, gap_ms: int = 85) -> None:
        """排入震动指令（支持多拍节律），并确保推帧前等马达停稳，绝不卡震。"""
        with self._lock:
            self._pending_haptic = (
                max(0, min(255, int(intensity))),
                max(10, min(200, int(duration_ms))),
                max(1, min(3, int(count))),
                max(40, min(250, int(gap_ms))),
            )

    def _emit_state(self) -> None:
        with self._lock:
            snap = dict(self._dev_state)
        self._on_device_state(snap)

    def _refresh_connection_flags(self) -> None:
        with self._lock:
            has_wifi = self._tcp_sock is not None
            has_usb = self._usb_fd is not None
            if has_wifi:
                self._dev_state["connected"] = True
                self._dev_state["link"] = "wifi"
                self._dev_state["port"] = self._tcp_addr
            elif has_usb:
                self._dev_state["connected"] = True
                self._dev_state["link"] = "usb"
                self._dev_state["port"] = self._usb_port
            else:
                self._dev_state = {
                    "connected": False,
                    "link": "",
                    "port": "",
                    "ip": "",
                    "rssi": None,
                    "build": "",
                    "batt": None,
                    "chg": False,
                    "ext": False,
                    "actChg": False,
                    "chgGuard": False,
                    "vbat": None,
                    "vbus": None,
                    "decodeMs": None,
                    "pushMs": None,
                    "jpgBytes": None,
                    "psramSlots": 0,
                    "cachedSlots": 0,
                }
        self._emit_state()

    def _handle_rx_line(self, line: str, link: str) -> None:
        # 仅对老固件 v2.1 留 45ms 等马达停稳；v2.2/v2.3 固件已在解码前硬件精准停振，零延迟直推
        is_legacy_v21 = str(self._dev_state.get("build") or "").startswith("orbit-thin-v2.1")
        if line == "K L" or line.startswith("K L "):
            parts = line.split()
            local_slot = int(parts[2]) if len(parts) >= 3 and parts[2].isdigit() else None
            with self._lock:
                if is_legacy_v21:
                    self._input_settle_until = max(self._input_settle_until, time.time() + 0.045)
                if local_slot is not None:
                    self._tcp_shown_slot = local_slot
                    self._tcp_in_clock = False
                    self._tcp_override_crc = 0
            evt: dict[str, Any] = {"kind": "key", "key": "L"}
            if local_slot is not None:
                evt["local_slot"] = local_slot
            self._on_input(evt)
            return
        if line == "K R" or line.startswith("K R "):
            parts = line.split()
            local_slot = int(parts[2]) if len(parts) >= 3 and parts[2].isdigit() else None
            with self._lock:
                if is_legacy_v21:
                    self._input_settle_until = max(self._input_settle_until, time.time() + 0.045)
                if local_slot is not None:
                    self._tcp_shown_slot = local_slot
                    self._tcp_in_clock = False
                    self._tcp_override_crc = 0
            evt = {"kind": "key", "key": "R"}
            if local_slot is not None:
                evt["local_slot"] = local_slot
            self._on_input(evt)
            return
        if line.startswith("T "):
            parts = line.split()
            if len(parts) >= 6:
                try:
                    local_slot = int(parts[6]) if len(parts) >= 7 and parts[6].isdigit() else None
                    with self._lock:
                        if is_legacy_v21:
                            self._input_settle_until = max(self._input_settle_until, time.time() + 0.035)
                        if local_slot is not None:
                            self._tcp_shown_slot = local_slot
                            self._tcp_in_clock = False
                            self._tcp_override_crc = 0
                    evt = {
                        "kind": "touch",
                        "ex": int(parts[1]),
                        "ey": int(parts[2]),
                        "sx": int(parts[3]),
                        "sy": int(parts[4]),
                        "ms": int(parts[5]),
                    }
                    if local_slot is not None:
                        evt["local_slot"] = local_slot
                    self._on_input(evt)
                except ValueError:
                    pass
            return
        if line.startswith("I "):
            try:
                info = json.loads(line[2:])
                if isinstance(info, dict):
                    with self._lock:
                        self._dev_state["connected"] = True
                        self._dev_state["link"] = str(info.get("link") or link)
                        self._dev_state["build"] = str(info.get("fw") or "")
                        self._dev_state["batt"] = info.get("batt")
                        self._dev_state["chg"] = bool(info.get("chg"))
                        if "ext" in info:
                            self._dev_state["ext"] = bool(info.get("ext"))
                        if "actChg" in info:
                            self._dev_state["actChg"] = bool(info.get("actChg"))
                        if "chgGuard" in info:
                            self._dev_state["chgGuard"] = bool(info.get("chgGuard"))
                        if "vbat" in info:
                            self._dev_state["vbat"] = int(info.get("vbat") or 0)
                        if "vbus" in info:
                            self._dev_state["vbus"] = int(info.get("vbus") or 0)
                        if "slots" in info:
                            self._dev_state["psramSlots"] = int(info.get("slots") or 0)
                        if info.get("ip"):
                            self._dev_state["ip"] = str(info["ip"])
                        if info.get("rssi"):
                            self._dev_state["rssi"] = int(info["rssi"])
                    self._emit_state()
            except json.JSONDecodeError:
                pass

    # ---------------- Wi-Fi TCP 通道 ----------------

    def _close_tcp(self) -> None:
        with self._lock:
            sock = self._tcp_sock
            self._tcp_sock = None
            self._tcp_addr = ""
            self._tcp_sent_crc = 0
            self._tcp_slot_crcs.clear()
            self._tcp_sent_statuses = ""
            self._tcp_shown_slot = -1
            self._tcp_in_clock = False
            self._tcp_override_crc = 0
            self._tcp_rx.clear()
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        self._refresh_connection_flags()

    def _tcp_drain(self, sock: socket.socket, wait_prefix: str = "", timeout: float = 0.05) -> str:
        end = time.time() + timeout
        ack = ""
        while True:
            rem = max(0.0, end - time.time())
            try:
                r, _, _ = select.select([sock], [], [], min(rem, 0.05))
            except OSError:
                self._close_tcp()
                return ""
            if r:
                try:
                    chunk = sock.recv(4096)
                except OSError:
                    self._close_tcp()
                    return ""
                if not chunk:
                    self._close_tcp()
                    return ""
                self._tcp_rx.extend(chunk)
                while b"\n" in self._tcp_rx:
                    idx = self._tcp_rx.index(b"\n")
                    line = bytes(self._tcp_rx[:idx]).decode("utf-8", errors="ignore").strip()
                    del self._tcp_rx[: idx + 1]
                    if not line:
                        continue
                    if wait_prefix and line.startswith(wait_prefix):
                        ack = line
                    else:
                        self._handle_rx_line(line, "wifi")
                if ack:
                    return ack
            if time.time() >= end:
                return ack

    def _run_wifi_server(self) -> None:
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            srv.bind(("0.0.0.0", self.tcp_port))
            srv.listen(2)
            srv.settimeout(0.4)
        except OSError:
            return

        try:
            while not self._stop.is_set():
                # 接受新连接（并校验首行 AUTH <token>）
                try:
                    conn, addr = srv.accept()
                except socket.timeout:
                    conn = None
                except OSError:
                    break

                if conn is not None:
                    conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                    conn.settimeout(2.0)
                    authed = False
                    buf = bytearray()
                    try:
                        deadline = time.time() + 2.0
                        while time.time() < deadline and b"\n" not in buf:
                            ch = conn.recv(256)
                            if not ch:
                                break
                            buf.extend(ch)
                        if b"\n" in buf:
                            idx = buf.index(b"\n")
                            first = bytes(buf[:idx]).decode("utf-8", errors="ignore").strip()
                            rest = bytes(buf[idx + 1 :])
                            if first == f"AUTH {self.token}":
                                authed = True
                                self._close_tcp()
                                conn.setblocking(False)
                                with self._lock:
                                    self._tcp_sock = conn
                                    self._tcp_addr = f"{addr[0]}:{addr[1]}"
                                    self._tcp_sent_crc = 0
                                    self._tcp_slot_crcs.clear()
                                    self._tcp_sent_statuses = ""
                                    self._tcp_shown_slot = -1
                                    self._tcp_in_clock = False
                                    self._tcp_override_crc = 0
                                    self._tcp_rx = bytearray(rest)
                                    self._dev_state["ip"] = addr[0]
                                self._refresh_connection_flags()
                                # 立刻读完握手首包里的 I {...} 以便识别 v2.3 PSRAM 能力
                                self._tcp_drain(conn, timeout=0.06)
                    except OSError:
                        authed = False
                    if not authed:
                        try:
                            conn.close()
                        except OSError:
                            pass

                # 服务当前活跃 Wi-Fi 套接字
                while not self._stop.is_set():
                    with self._lock:
                        sock = self._tcp_sock
                    if sock is None:
                        break

                    # 检查是否有新连接取代旧连接
                    try:
                        r_srv, _, _ = select.select([srv], [], [], 0.0)
                        if r_srv:
                            break
                    except (OSError, termios.error):
                        pass

                    haptic = None
                    with self._lock:
                        if self._pending_haptic:
                            haptic = self._pending_haptic
                            self._pending_haptic = None
                    if haptic:
                        intensity, dur_ms, count, gap_ms = haptic
                        try:
                            for idx in range(count):
                                sock.sendall(f"H {intensity} {dur_ms}\n".encode("ascii"))
                                self._tcp_drain(sock, wait_prefix="HOK", timeout=0.3)
                                # 必须等本次震动完全停止后再发下一拍或下一帧，杜绝推帧拖长震动
                                wait_s = (dur_ms + (gap_ms if idx + 1 < count else 30)) / 1000.0
                                time.sleep(wait_s)
                        except OSError:
                            self._close_tcp()
                            break

                    with self._lock:
                        psram_cap = int(self._dev_state.get("psramSlots") or 0)
                        fw_build = str(self._dev_state.get("build") or "")
                        deck_slots = list(self._deck_slots)
                        deck_statuses = self._deck_statuses
                        sent_statuses = self._tcp_sent_statuses
                        deck_active = self._deck_active
                        deck_override = self._deck_override
                        shown_slot = self._tcp_shown_slot
                        in_clock = self._tcp_in_clock
                        override_crc = self._tcp_override_crc
                        slot_crcs = dict(self._tcp_slot_crcs)

                    # ---- 方案 A：v2.3+ PSRAM 12 槽预缓存快速引擎 ----
                    if psram_cap > 0 and (deck_slots or deck_override is not None):
                        # 0) v2.5+ 外圈微动效状态串同步（仅 10 字节，只在状态变化时发）
                        supports_anim = bool(fw_build) and fw_build not in ("orbit-thin-v2.3-psram", "orbit-thin-v2.4-psram")
                        if supports_anim and deck_statuses != sent_statuses:
                            try:
                                sock.sendall(f"A {deck_statuses or '6'}\n".encode("ascii"))
                                ack = self._tcp_drain(sock, wait_prefix="A", timeout=0.5)
                                if ack.startswith("AOK"):
                                    with self._lock:
                                        self._tcp_sent_statuses = deck_statuses
                                elif not ack:
                                    self._close_tcp()
                                    break
                            except OSError:
                                self._close_tcp()
                                break
                            continue

                        # 1) 优先处理表盘 / 绿色确认闪屏覆盖帧
                        if deck_override is not None:
                            ov_jpg, ov_crc, ov_clock = deck_override
                            if override_crc != ov_crc:
                                try:
                                    sock.setblocking(True)
                                    sock.settimeout(2.5)
                                    sock.sendall(f"F {len(ov_jpg)} {ov_crc:08x} {1 if ov_clock else 0}\n".encode("ascii"))
                                    sock.sendall(ov_jpg)
                                    sock.setblocking(False)
                                    ack = self._tcp_drain(sock, wait_prefix="F", timeout=2.0)
                                    if ack.startswith("FOK "):
                                        parts = ack.split()
                                        with self._lock:
                                            self._tcp_override_crc = ov_crc
                                            self._tcp_in_clock = ov_clock
                                            if len(parts) >= 3:
                                                self._dev_state["decodeMs"] = int(parts[1])
                                                self._dev_state["pushMs"] = int(parts[2])
                                            self._dev_state["jpgBytes"] = len(ov_jpg)
                                        self._emit_state()
                                    elif not ack:
                                        self._close_tcp()
                                        break
                                except OSError:
                                    self._close_tcp()
                                    break
                                continue
                            # 覆盖态下安静等待输入，不在表盘态后台刷槽省电
                            self._tcp_drain(sock, timeout=0.012)
                            continue

                        total = min(len(deck_slots), psram_cap)
                        active = max(0, min(deck_active, total - 1))

                        # 2) 先保证当前活跃槽已缓存并上屏
                        a_jpg, a_crc = deck_slots[active]
                        if slot_crcs.get(active) != a_crc:
                            try:
                                sock.setblocking(True)
                                sock.settimeout(2.5)
                                sock.sendall(f"C {active} {total} {len(a_jpg)} {a_crc:08x}\n".encode("ascii"))
                                sock.sendall(a_jpg)
                                sock.setblocking(False)
                                ack = self._tcp_drain(sock, wait_prefix="C", timeout=2.0)
                                if ack.startswith("COK "):
                                    parts = ack.split()
                                    with self._lock:
                                        self._tcp_slot_crcs[active] = a_crc
                                        self._tcp_override_crc = 0
                                        self._dev_state["cachedSlots"] = sum(
                                            1 for i in range(total) if self._tcp_slot_crcs.get(i) == deck_slots[i][1]
                                        )
                                        if len(parts) >= 4:
                                            self._dev_state["decodeMs"] = int(parts[2])
                                            self._dev_state["pushMs"] = int(parts[3])
                                        self._dev_state["jpgBytes"] = len(a_jpg)
                                    already_pushed = len(parts) >= 4 and int(parts[3]) > 0
                                    if already_pushed:
                                        with self._lock:
                                            self._tcp_shown_slot = active
                                            self._tcp_in_clock = False
                                    elif shown_slot != active or in_clock:
                                        sock.sendall(f"S {active} {total}\n".encode("ascii"))
                                        sack = self._tcp_drain(sock, wait_prefix="S", timeout=0.6)
                                        if sack.startswith("SOK "):
                                            sp = sack.split()
                                            with self._lock:
                                                self._tcp_shown_slot = active
                                                self._tcp_in_clock = False
                                                if len(sp) >= 3:
                                                    self._dev_state["pushMs"] = int(sp[2])
                                    self._emit_state()
                                elif not ack:
                                    self._close_tcp()
                                    break
                            except OSError:
                                self._close_tcp()
                                break
                            continue

                        if shown_slot != active or in_clock or override_crc != 0:
                            try:
                                sock.sendall(f"S {active} {total}\n".encode("ascii"))
                                sack = self._tcp_drain(sock, wait_prefix="S", timeout=0.6)
                                if sack.startswith("SOK "):
                                    sp = sack.split()
                                    with self._lock:
                                        self._tcp_shown_slot = active
                                        self._tcp_in_clock = False
                                        self._tcp_override_crc = 0
                                        self._dev_state["decodeMs"] = 0
                                        if len(sp) >= 3:
                                            self._dev_state["pushMs"] = int(sp[2])
                                    self._emit_state()
                                elif sack.startswith("SMISS "):
                                    with self._lock:
                                        self._tcp_slot_crcs.pop(active, None)
                                elif not sack:
                                    self._close_tcp()
                                    break
                            except OSError:
                                self._close_tcp()
                                break
                            continue

                        # 3) 后台按「先左右邻槽、再全环」静默预缓存其余卡片，每次只传 1 槽绝不阻塞按键
                        next_slot = None
                        for offset in range(1, total):
                            for cand in ((active + offset) % total, (active - offset) % total):
                                if slot_crcs.get(cand) != deck_slots[cand][1]:
                                    next_slot = cand
                                    break
                            if next_slot is not None:
                                break

                        if next_slot is not None:
                            s_jpg, s_crc = deck_slots[next_slot]
                            try:
                                sock.setblocking(True)
                                sock.settimeout(2.5)
                                sock.sendall(f"C {next_slot} {total} {len(s_jpg)} {s_crc:08x}\n".encode("ascii"))
                                sock.sendall(s_jpg)
                                sock.setblocking(False)
                                ack = self._tcp_drain(sock, wait_prefix="C", timeout=2.0)
                                if ack.startswith("COK "):
                                    with self._lock:
                                        self._tcp_slot_crcs[next_slot] = s_crc
                                        self._dev_state["cachedSlots"] = sum(
                                            1 for i in range(total) if self._tcp_slot_crcs.get(i) == deck_slots[i][1]
                                        )
                                    self._emit_state()
                                elif not ack:
                                    self._close_tcp()
                                    break
                            except OSError:
                                self._close_tcp()
                                break
                            continue

                        self._tcp_drain(sock, timeout=0.012)
                        continue

                    # ---- 老固件 v2.1 / v2.2 整帧兼容路径 ----
                    jpg = None
                    crc = 0
                    settle_wait = 0.0
                    with self._lock:
                        if self._latest_jpg is not None and self._latest_crc != self._tcp_sent_crc:
                            jpg = self._latest_jpg
                            crc = self._latest_crc
                            settle_wait = self._input_settle_until - time.time()
                    if jpg is not None:
                        if settle_wait > 0:
                            time.sleep(min(settle_wait, 0.06))
                        try:
                            sock.setblocking(True)
                            sock.settimeout(2.5)
                            sock.sendall(f"F {len(jpg)} {crc:08x}\n".encode("ascii"))
                            sock.sendall(jpg)
                            sock.setblocking(False)
                            ack = self._tcp_drain(sock, wait_prefix="F", timeout=2.0)
                            if ack.startswith("FOK "):
                                parts = ack.split()
                                with self._lock:
                                    self._tcp_sent_crc = crc
                                    if len(parts) >= 3:
                                        self._dev_state["decodeMs"] = int(parts[1])
                                        self._dev_state["pushMs"] = int(parts[2])
                                    self._dev_state["jpgBytes"] = len(jpg)
                                self._emit_state()
                            elif not ack:
                                self._close_tcp()
                                break
                        except OSError:
                            self._close_tcp()
                            break
                        continue

                    self._tcp_drain(sock, timeout=0.012)
        finally:
            try:
                srv.close()
            except OSError:
                pass

    # ---------------- USB CDC 备用通道 ----------------

    def _close_usb(self) -> None:
        with self._lock:
            fd = self._usb_fd
            self._usb_fd = None
            self._usb_port = ""
            self._usb_sent_crc = 0
            self._usb_rx.clear()
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        self._refresh_connection_flags()

    def _usb_write_all(self, fd: int, data: bytes) -> bool:
        mv = memoryview(data)
        sent = 0
        deadline = time.time() + 2.5
        while sent < len(data):
            if time.time() > deadline:
                return False
            try:
                n = os.write(fd, mv[sent : sent + 2048])
                if n <= 0:
                    return False
                sent += n
            except BlockingIOError:
                select.select([], [fd], [], 0.1)
            except OSError:
                return False
        return True

    def _usb_drain(self, fd: int, wait_prefix: str = "", timeout: float = 0.05) -> str:
        end = time.time() + timeout
        ack = ""
        while True:
            rem = max(0.0, end - time.time())
            try:
                r, _, _ = select.select([fd], [], [], min(rem, 0.05))
            except OSError:
                self._close_usb()
                return ""
            if r:
                try:
                    chunk = os.read(fd, 4096)
                except OSError:
                    self._close_usb()
                    return ""
                if not chunk:
                    self._close_usb()
                    return ""
                self._usb_rx.extend(chunk)
                while b"\n" in self._usb_rx:
                    idx = self._usb_rx.index(b"\n")
                    line = bytes(self._usb_rx[:idx]).decode("utf-8", errors="ignore").strip()
                    del self._usb_rx[: idx + 1]
                    if not line:
                        continue
                    if wait_prefix and line.startswith(wait_prefix):
                        ack = line
                    else:
                        self._handle_rx_line(line, "usb")
                if ack:
                    return ack
            if time.time() >= end:
                return ack

    def _run_usb_loop(self) -> None:
        last_info = 0.0
        while not self._stop.is_set():
            with self._lock:
                fd = self._usb_fd
                wifi_live = self._tcp_sock is not None

            if fd is None:
                # 无线已稳连时降低串口扫描频率；若未连无线则每 2 秒自动探测 USB
                ports = discover_c152_ports()
                if ports:
                    try:
                        new_fd = os.open(ports[0], os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
                        _configure_fd(new_fd)
                        with self._lock:
                            self._usb_fd = new_fd
                            self._usb_port = ports[0]
                            self._usb_sent_crc = 0
                            self._usb_rx.clear()
                        self._refresh_connection_flags()
                        time.sleep(0.15)
                        self._usb_write_all(new_fd, b"I\n")
                        last_info = time.time()
                    except (OSError, termios.error):
                        pass
                self._stop.wait(3.0 if wifi_live else 2.0)
                continue

            # 若 Wi-Fi 已经连接在线，USB 只收日志不重复推帧
            if wifi_live:
                self._usb_drain(fd, timeout=0.15)
                continue

            haptic = None
            with self._lock:
                if self._pending_haptic:
                    haptic = self._pending_haptic
                    self._pending_haptic = None
            if haptic:
                intensity, dur_ms, count, gap_ms = haptic
                ok_h = True
                for idx in range(count):
                    if self._usb_write_all(fd, f"H {intensity} {dur_ms}\n".encode("ascii")):
                        self._usb_drain(fd, wait_prefix="HOK", timeout=0.2)
                        time.sleep((dur_ms + (gap_ms if idx + 1 < count else 30)) / 1000.0)
                    else:
                        ok_h = False
                        break
                if not ok_h:
                    self._close_usb()
                    continue

            jpg = None
            crc = 0
            settle_wait = 0.0
            with self._lock:
                if self._latest_jpg is not None and self._latest_crc != self._usb_sent_crc:
                    jpg = self._latest_jpg
                    crc = self._latest_crc
                    settle_wait = self._input_settle_until - time.time()
            if jpg is not None:
                if settle_wait > 0:
                    time.sleep(min(settle_wait, 0.06))
                ok = self._usb_write_all(fd, f"F {len(jpg)} {crc:08x}\n".encode("ascii")) and self._usb_write_all(fd, jpg)
                if not ok:
                    self._close_usb()
                    continue
                ack = self._usb_drain(fd, wait_prefix="F", timeout=1.8)
                if ack.startswith("FOK "):
                    parts = ack.split()
                    with self._lock:
                        self._usb_sent_crc = crc
                        if len(parts) >= 3:
                            self._dev_state["decodeMs"] = int(parts[1])
                            self._dev_state["pushMs"] = int(parts[2])
                        self._dev_state["jpgBytes"] = len(jpg)
                    self._emit_state()
                continue

            now = time.time()
            if now - last_info >= 25.0:
                last_info = now
                if not self._usb_write_all(fd, b"I\n"):
                    self._close_usb()
                    continue

            self._usb_drain(fd, timeout=0.015)
