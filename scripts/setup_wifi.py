#!/usr/bin/env python3
"""一次性通过 USB 给 C152 写入 Wi-Fi 凭据与 Mac 局域网配对令牌（仅写入手表本地 NVS，绝不存进代码或 Git）。"""

from __future__ import annotations

import os
from pathlib import Path
import select
import socket
import subprocess
import sys
import termios
import time

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from daemon.thin_bridge import WIFI_TCP_PORT, discover_c152_ports, get_or_create_device_token  # noqa: E402


def detect_lan_ip() -> str:
    for iface in ("en0", "en1"):
        try:
            out = subprocess.check_output(["ipconfig", "getifaddr", iface], text=True, timeout=2.0).strip()
            if out:
                return out
        except Exception:
            pass
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            ip = s.getsockname()[0]
            if ip and not ip.startswith("127."):
                return ip
    except Exception:
        pass
    raise RuntimeError("未能自动获取本机局域网 IP，请检查 Wi-Fi/以太网连接")


def detect_mdns_name() -> str:
    try:
        name = subprocess.check_output(["scutil", "--get", "LocalHostName"], text=True, timeout=2.0).strip()
        if name:
            return name
    except Exception:
        pass
    return socket.gethostname().split(".")[0] or "localhost"


def main() -> int:
    if len(sys.argv) < 3:
        print("用法: python3 setup_wifi.py <2.4G_WiFi名称> <WiFi密码> [串口路径]")
        return 1

    ssid = sys.argv[1]
    password = sys.argv[2]
    if len(sys.argv) >= 4:
        port = sys.argv[3]
    else:
        ports = discover_c152_ports()
        if not ports:
            print("未检测到 C152 串口，请先用数据线把表连到 Mac。", file=sys.stderr)
            return 1
        port = ports[0]

    host_ip = detect_lan_ip()
    mdns = detect_mdns_name()
    token = get_or_create_device_token()

    fd = os.open(port, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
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
    time.sleep(0.2)
    while select.select([fd], [], [], 0.05)[0]:
        os.read(fd, 4096)

    cmd = f"NET {ssid}\t{password}\t{host_ip}\t{mdns}\t{WIFI_TCP_PORT}\t{token}\n"
    os.write(fd, cmd.encode("utf-8"))

    def read_lines(sec: float) -> str:
        buf = bytearray()
        end = time.time() + sec
        while time.time() < end:
            if select.select([fd], [], [], 0.15)[0]:
                ch = os.read(fd, 4096)
                if ch:
                    buf.extend(ch)
        return buf.decode("utf-8", errors="replace").strip()

    resp = read_lines(0.8)
    print("配网写入回执:", resp)

    # 轮询最多 12 秒验证 Wi-Fi 真实连上路由器 + 拿到 IP
    for _ in range(8):
        time.sleep(1.5)
        os.write(fd, b"WIFI?\n")
        st = read_lines(0.4)
        print("无线状态:", st)
        if '"ok":1' in st:
            os.close(fd)
            print(f"Wi-Fi 已连上！目标 Mac: {host_ip} ({mdns}.local:{WIFI_TCP_PORT})，现在可以直接拔掉数据线无线用了。")
            return 0

    os.close(fd)
    print("12 秒内暂未连上 Wi-Fi，请确认该热点支持 2.4GHz 且密码无误。", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
