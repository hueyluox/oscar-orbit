#!/usr/bin/env python3
"""Oscar Orbit 局域网 Wi-Fi 无线 OTA 刷机工具（走本机 device_token 鉴权，免插 USB 线）。

用法：
  python3 scripts/ota_flash.py [firmware.bin 路径]

流程：
  1. 暂停本地 Orbit 守护进程（释放 4662 端口）；
  2. 在 0.0.0.0:4662 等待手表自动重连并完成 AUTH <device_token> 鉴权；
  3. 发送 `OTA <size> <crc32>\\n` + 流式固件二进制，校验并等待手表返回 `OTAOK` 重启；
  4. 自动重新拉起 Orbit 守护进程并等待手表带新固件无线连回。
"""

from __future__ import annotations

from pathlib import Path
import socket
import subprocess
import sys
import time
import zlib

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_BIN = ROOT / "firmware-thin" / ".pio" / "build" / "orbit-thin-c152" / "firmware.bin"
TOKEN_FILE = Path.home() / ".local" / "state" / "oscar-orbit" / "device_token"
TCP_PORT = 4662


def main() -> int:
    fw_path = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else DEFAULT_BIN
    if not fw_path.is_file():
        print(f"找不到固件文件：{fw_path}")
        return 1
    if not TOKEN_FILE.is_file():
        print(f"找不到本机配对令牌：{TOKEN_FILE}")
        return 1

    token = TOKEN_FILE.read_text(encoding="utf-8").strip()
    data = fw_path.read_bytes()
    crc = zlib.crc32(data) & 0xFFFFFFFF
    print(f"[OTA] 目标固件：{fw_path.name} ({len(data)} bytes, crc32={crc:08x})")

    subprocess.run(["bash", str(ROOT / "scripts" / "stop_orbit.sh")], check=False)
    time.sleep(0.5)

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("0.0.0.0", TCP_PORT))
    srv.listen(1)
    srv.settimeout(30.0)
    print(f"[OTA] 等待 C152 在局域网自动重连 :{TCP_PORT}（最多 30 秒）...")

    ok = False
    try:
        conn, addr = srv.accept()
        with conn:
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            conn.settimeout(5.0)
            buf = bytearray()
            while b"\n" not in buf:
                ch = conn.recv(512)
                if not ch:
                    raise RuntimeError("连接提前关闭")
                buf.extend(ch)
            idx = buf.index(b"\n")
            first = bytes(buf[:idx]).decode("utf-8", errors="ignore").strip()
            if first != f"AUTH {token}":
                raise RuntimeError(f"鉴权失败：{first!r}")
            print(f"[OTA] 手表 {addr[0]}:{addr[1]} 已鉴权连入，开始无线推固件...")

            conn.settimeout(20.0)
            conn.sendall(f"OTA {len(data)} {crc:08x}\n".encode("ascii"))
            sent = 0
            chunk_sz = 4096
            t0 = time.time()
            while sent < len(data):
                part = data[sent : sent + chunk_sz]
                conn.sendall(part)
                sent += len(part)
                if sent % (128 * 1024) == 0 or sent == len(data):
                    pct = int(sent * 100 / len(data))
                    print(f"[OTA] 进度 {pct}% ({sent}/{len(data)} bytes)", flush=True)

            resp = bytearray()
            deadline = time.time() + 25.0
            while time.time() < deadline:
                try:
                    ch = conn.recv(512)
                    if not ch:
                        break
                    resp.extend(ch)
                    text = resp.decode("utf-8", errors="ignore")
                    if "OTAOK" in text:
                        print(f"[OTA] 无线升级成功！耗时 {time.time() - t0:.1f}s，手表正在重启...")
                        ok = True
                        break
                    if "OTAERR" in text:
                        print(f"[OTA] 手表报错：{text.strip()}")
                        break
                except socket.timeout:
                    break
    finally:
        srv.close()
        print("[OTA] 重新拉起 Orbit 守护进程...")
        subprocess.run(["bash", str(ROOT / "scripts" / "start_orbit.sh")], check=False)

    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
