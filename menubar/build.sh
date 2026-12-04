#!/bin/bash
# 编译打包极简 Mac 菜单栏与桌面浮窗应用（零外部依赖，LSUIElement 无 Dock 图标）
set -euo pipefail

DIR="$(cd "$(dirname "$0")" && pwd)"
APP_DIR="${DIR}/dist/OscarOrbitBar.app"
BIN_PATH="${APP_DIR}/Contents/MacOS/OscarOrbitBar"

mkdir -p "${APP_DIR}/Contents/MacOS" "${APP_DIR}/Contents/Resources"

cat > "${APP_DIR}/Contents/Info.plist" <<'EOF'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleDevelopmentRegion</key>
  <string>zh_CN</string>
  <key>CFBundleExecutable</key>
  <string>OscarOrbitBar</string>
  <key>CFBundleIdentifier</key>
  <string>com.oscar.orbit.menubar</string>
  <key>CFBundleName</key>
  <string>Oscar Orbit</string>
  <key>CFBundlePackageType</key>
  <string>APPL</string>
  <key>CFBundleShortVersionString</key>
  <string>1.0</string>
  <key>CFBundleVersion</key>
  <string>1</string>
  <key>LSMinimumSystemVersion</key>
  <string>14.0</string>
  <key>LSUIElement</key>
  <true/>
  <key>NSAppTransportSecurity</key>
  <dict>
    <key>NSAllowsLocalNetworking</key>
    <true/>
  </dict>
</dict>
</plist>
EOF

echo "正在编译 OscarOrbitBar.app ..."
swiftc -O -parse-as-library \
  -framework AppKit \
  -framework SwiftUI \
  "${DIR}/OscarOrbitBar.swift" \
  -o "${BIN_PATH}"

codesign --force --deep --sign - "${APP_DIR}" >/dev/null 2>&1 || true
echo "编译完成: ${APP_DIR}"
