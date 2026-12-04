#!/bin/bash
# 一键启动 Oscar Orbit（守护进程 + 466×466 本地模拟器 + Mac 菜单栏与小浮窗）
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
STATE_DIR="${HOME}/.local/state/oscar-orbit"
PID_FILE="${STATE_DIR}/daemon.pid"
LOG_FILE="${STATE_DIR}/daemon.log"
APP_PATH="${ROOT}/menubar/dist/OscarOrbitBar.app"
DAEMON_PLIST="${HOME}/Library/LaunchAgents/local.oscar.orbit-daemon.plist"
MENUBAR_PLIST="${HOME}/Library/LaunchAgents/local.oscar.orbit-menubar.plist"
PYTHON_BIN="$(command -v python3 || echo /opt/homebrew/bin/python3)"
UID_NUM="$(id -u)"

mkdir -p "${STATE_DIR}"

# 1. 确保守护进程运行（若已装 LaunchAgent 则交由 launchd 托管）
if curl -fsS --max-time 1 http://127.0.0.1:4660/api/health >/dev/null 2>&1; then
  echo "Orbit 守护进程已在运行 (http://127.0.0.1:4660)"
elif [ -f "${DAEMON_PLIST}" ]; then
  if ! launchctl bootstrap "gui/${UID_NUM}" "${DAEMON_PLIST}" 2>/dev/null; then
    sleep 0.4
    launchctl bootstrap "gui/${UID_NUM}" "${DAEMON_PLIST}" 2>/dev/null || launchctl kickstart -k "gui/${UID_NUM}/local.oscar.orbit-daemon" 2>/dev/null || true
  fi
  for _ in $(seq 1 25); do
    if curl -fsS --max-time 1 http://127.0.0.1:4660/api/health >/dev/null 2>&1; then
      break
    fi
    sleep 0.2
  done
  echo "Orbit 守护进程已由 LaunchAgent 启动 (http://127.0.0.1:4660)"
else
  nohup env PYTHONPATH="${ROOT}" "${PYTHON_BIN}" -m daemon.server >>"${LOG_FILE}" 2>&1 &
  echo $! > "${PID_FILE}"
  for _ in $(seq 1 20); do
    if curl -fsS --max-time 1 http://127.0.0.1:4660/api/health >/dev/null 2>&1; then
      break
    fi
    sleep 0.2
  done
  echo "Orbit 守护进程已启动 (PID $(cat "${PID_FILE}") · http://127.0.0.1:4660)"
fi

# 2. 启动 Mac 原生菜单栏应用（如尚未运行）
if pgrep -x "OscarOrbitBar" >/dev/null 2>&1; then
  echo "OscarOrbitBar 菜单栏已在运行"
elif [ -f "${MENUBAR_PLIST}" ]; then
  launchctl bootstrap "gui/${UID_NUM}" "${MENUBAR_PLIST}" 2>/dev/null || launchctl kickstart -k "gui/${UID_NUM}/local.oscar.orbit-menubar" 2>/dev/null || open "${APP_PATH}"
  echo "OscarOrbitBar 菜单栏已由 LaunchAgent 启动"
elif [ -d "${APP_PATH}" ]; then
  open "${APP_PATH}"
  echo "OscarOrbitBar 菜单栏已启动"
fi
