#!/bin/bash
# 微信桥巡检（只读）：增量扫 bridge.log 新增行，只报两类异常——
#   1) 「✗ →」发送失败（任何一条都报）
#   2) 「⚠ 截窗失败」单轮新增 ≥3 条（连续失败才算，偶发一条是自愈范围内的正常波动）
# 发现即写 patrol.log 并发 macOS 通知。本脚本绝不自动修复——自愈归看门狗与桥内自愈。
#
# 用法：patrol.sh [日志路径] [进度文件] [输出文件]（缺省用生产路径；测试可传临时文件）
# 常驻运行由 watchdog.sh 每 3 轮（约 60s）调一次单次扫描，也可手动：nohup bash patrol.sh loop

LOG="${1:-$HOME/.dsh/wx-mac-bridge/bridge.log}"
POS="${2:-$HOME/.dsh/wx-mac-bridge/patrol.pos}"
OUT="${3:-$HOME/.dsh/wx-mac-bridge/patrol.log}"

notify() { osascript -e "display notification \"$1\" with title \"微信桥巡检\"" >/dev/null 2>&1 || true; }

# 桥进程存活告警（12-15 立：桥静默死亡两天无人发现的教训）——只在 存活→死亡 跳变时告警一次，不刷屏
bridge_alive_alarm() {
  local OUT="$1"
  local STATE="$HOME/.dsh/wx-mac-bridge/patrol_alive.state"
  local ALIVE PREV
  ALIVE=$(pgrep -f "wechat_bridge(_mac)?[.]py --dsh" >/dev/null 2>&1 && echo 1 || echo 0)
  PREV=$(cat "$HOME/.dsh/wx-mac-bridge/patrol_alive.state" 2>/dev/null || echo 1)
  echo "$ALIVE" > "$STATE"
  if [ "$ALIVE" = "0" ] && [ "$PREV" = "1" ]; then
    echo "[$(date '+%m-%d %H:%M:%S')] 桥进程不存在（看门狗拉起失败或反复崩溃），请检查" >> "$OUT"
    osascript -e 'display notification "微信桥进程不存在，请检查" with title "微信桥巡检"' >/dev/null 2>&1 || true
  fi
}

one_scan() {
  [ -f "$LOG" ] || return 0
  [ -f "$POS" ] || echo 0 > "$POS"
  bridge_alive_alarm "$OUT"
  TOTAL=$(wc -l < "$LOG" | tr -d ' ')
  LAST=$(cat "$POS" 2>/dev/null || echo 0)
  if [ "$TOTAL" -lt "$LAST" ]; then LAST=0; fi   # 日志轮转后重置
  NEW=$((TOTAL - LAST))
  echo "$TOTAL" > "$POS"
  [ "$NEW" -le 0 ] && return 0
  SEG=$(tail -n "$NEW" "$LOG" 2>/dev/null) || return 0
  SF=$(echo "$SEG" | grep '✗ →' | tail -3)
  if [ -n "$SF" ]; then
    log() { echo "[$(date '+%m-%d %H:%M:%S')] $*" >> "$OUT"; }
    log "发送失败："
    echo "$SF" | while IFS= read -r l; do log "  $l"; done
    notify "发送失败 ×$(echo "$SF" | wc -l | tr -d ' ')，详情见 patrol.log"
  fi
  CF=$(echo "$SEG" | grep -c '⚠ 截窗失败')
  if [ "$CF" -ge 3 ]; then
    echo "[$(date '+%m-%d %H:%M:%S')] 截窗失败 ×$CF（本轮新增），疑似窗口句柄过期/显示器睡眠" >> "$OUT"
    notify "截窗失败 ×$CF，详情见 patrol.log"
  fi
  return 0
}

if [ "${1:-}" = "loop" ]; then
  while true; do one_scan; sleep 60; done
else
  one_scan
fi
