#!/bin/bash
# 停止 Oscar Orbit 守护进程与菜单栏应用（兼容 LaunchAgent 托管与手工进程）
set -euo pipefail

UID_NUM="$(id -u)"
for label in local.oscar.orbit-daemon local.oscar.orbit-menubar; do
  launchctl bootout "gui/${UID_NUM}/${label}" 2>/dev/null || true
done

PID_FILE="${HOME}/.local/state/oscar-orbit/daemon.pid"
if [ -f "${PID_FILE}" ]; then
  PID="$(cat "${PID_FILE}")"
  if kill -0 "${PID}" 2>/dev/null; then
    kill "${PID}" 2>/dev/null || true
    echo "已停止 Orbit 守护进程 (PID ${PID})"
  fi
  rm -f "${PID_FILE}"
fi

pkill -f "daemon\.server" 2>/dev/null || true
pkill -x "OscarOrbitBar" 2>/dev/null || true
echo "Oscar Orbit 已全部停止"
