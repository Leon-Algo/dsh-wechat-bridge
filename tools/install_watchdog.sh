#!/bin/bash
# 安装/卸载 微信桥看门狗 的 LaunchAgent（用户级，开机自启 + 崩溃自动重启看门狗本身）。
# 用法：bash tools/install_watchdog.sh install | uninstall
set -e
LABEL="com.dsh.wxbridge-watchdog"
SRC="$(cd "$(dirname "$0")" && pwd)/watchdog.sh"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"

case "$1" in
install)
  launchctl unload "$PLIST" 2>/dev/null || true
  cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key>
  <array><string>/bin/bash</string><string>$SRC</string></array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>StandardOutPath</key><string>$HOME/.dsh/wx-mac-bridge/watchdog.launchd.log</string>
  <key>StandardErrorPath</key><string>$HOME/.dsh/wx-mac-bridge/watchdog.launchd.log</string>
</dict>
</plist>
EOF
  launchctl load "$PLIST"
  echo "已安装并启动：$PLIST（日志 ~/.dsh/wx-mac-bridge/watchdog.log）"
  ;;
uninstall)
  launchctl unload "$PLIST" 2>/dev/null || true
  rm -f "$PLIST"
  echo "已卸载：$LABEL"
  ;;
*)
  echo "用法：bash $0 install | uninstall"; exit 1 ;;
esac
