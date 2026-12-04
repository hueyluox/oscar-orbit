#!/bin/bash
# 安装并启用 Oscar Orbit 开机自启（macOS 用户态 LaunchAgent：守护进程 + 顶部菜单栏圆点）
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
AGENTS_DIR="${HOME}/Library/LaunchAgents"
STATE_DIR="${HOME}/.local/state/oscar-orbit"
UID_NUM="$(id -u)"

DAEMON_LABEL="local.oscar.orbit-daemon"
MENUBAR_LABEL="local.oscar.orbit-menubar"
DAEMON_PLIST="${AGENTS_DIR}/${DAEMON_LABEL}.plist"
MENUBAR_PLIST="${AGENTS_DIR}/${MENUBAR_LABEL}.plist"
APP_BIN="${ROOT}/menubar/dist/OscarOrbitBar.app/Contents/MacOS/OscarOrbitBar"
PYTHON_BIN="$(command -v python3 || echo /opt/homebrew/bin/python3)"

mkdir -p "${AGENTS_DIR}" "${STATE_DIR}"

if [ ! -x "${APP_BIN}" ]; then
  echo "未找到 OscarOrbitBar.app，正在自动编译..."
  bash "${ROOT}/menubar/build.sh"
fi

# 先停掉手工进程，避免与 LaunchAgent 争抢 4660/4662 端口
bash "${ROOT}/scripts/stop_orbit.sh" >/dev/null 2>&1 || true
sleep 0.4

cat > "${DAEMON_PLIST}" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>${DAEMON_LABEL}</string>
  <key>ProgramArguments</key>
  <array>
    <string>${PYTHON_BIN}</string>
    <string>-m</string>
    <string>daemon.server</string>
  </array>
  <key>WorkingDirectory</key>
  <string>${ROOT}</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PYTHONPATH</key>
    <string>${ROOT}</string>
    <key>PATH</key>
    <string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
  </dict>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <dict>
    <key>SuccessfulExit</key>
    <false/>
  </dict>
  <key>ThrottleInterval</key>
  <integer>3</integer>
  <key>StandardOutPath</key>
  <string>${STATE_DIR}/daemon.log</string>
  <key>StandardErrorPath</key>
  <string>${STATE_DIR}/daemon.log</string>
</dict>
</plist>
EOF

cat > "${MENUBAR_PLIST}" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>${MENUBAR_LABEL}</string>
  <key>ProgramArguments</key>
  <array>
    <string>${APP_BIN}</string>
  </array>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <false/>
  <key>LimitLoadToSessionType</key>
  <string>Aqua</string>
  <key>StandardOutPath</key>
  <string>${STATE_DIR}/menubar.log</string>
  <key>StandardErrorPath</key>
  <string>${STATE_DIR}/menubar.log</string>
</dict>
</plist>
EOF

launchctl bootout "gui/${UID_NUM}/${DAEMON_LABEL}" 2>/dev/null || true
launchctl bootout "gui/${UID_NUM}/${MENUBAR_LABEL}" 2>/dev/null || true
sleep 0.3

launchctl bootstrap "gui/${UID_NUM}" "${DAEMON_PLIST}"
for _ in $(seq 1 25); do
  if curl -fsS --max-time 1 http://127.0.0.1:4660/api/health >/dev/null 2>&1; then
    break
  fi
  sleep 0.2
done

launchctl bootstrap "gui/${UID_NUM}" "${MENUBAR_PLIST}"

echo "开机自启已安装并拉起："
echo "  - ${DAEMON_PLIST}"
echo "  - ${MENUBAR_PLIST}"
