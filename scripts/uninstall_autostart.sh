#!/bin/bash
# 卸载 Oscar Orbit 开机自启（保留源码与本机配置）
set -euo pipefail

AGENTS_DIR="${HOME}/Library/LaunchAgents"
UID_NUM="$(id -u)"

for label in local.oscar.orbit-daemon local.oscar.orbit-menubar; do
  launchctl bootout "gui/${UID_NUM}/${label}" 2>/dev/null || true
  rm -f "${AGENTS_DIR}/${label}.plist"
done

echo "已移除 Oscar Orbit 开机自启 LaunchAgent"
