#!/bin/bash
# Builds ~/Applications/LimitsBar.app from this folder.
set -euo pipefail
cd "$(dirname "$0")"
APP="$HOME/Applications/LimitsBar.app"
rm -rf "$APP"
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources"
swiftc -O -o "$APP/Contents/MacOS/LimitsBar" main.swift -framework AppKit
cp limits_reader.py claude_usage_agent.py codex_limits.py "$APP/Contents/Resources/"
cat > "$APP/Contents/Info.plist" <<'EOF'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>CFBundleName</key><string>LimitsBar</string>
  <key>CFBundleIdentifier</key><string>com.local.limitsbar</string>
  <key>CFBundleExecutable</key><string>LimitsBar</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleShortVersionString</key><string>1.0</string>
  <key>LSUIElement</key><true/>
  <key>NSAppleEventsUsageDescription</key><string>Opens Terminal to sign in to the Claude Code CLI.</string>
</dict></plist>
EOF
codesign --force --sign - "$APP"
echo "built $APP"
