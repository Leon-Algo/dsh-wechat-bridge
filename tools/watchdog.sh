#!/bin/bash
# 微信桥看门狗（macOS）：桥进程意外退出时，通过 host 的正门接口自动拉起。
#
# 设计约束：
#   - 不自己 spawn 桥进程（避免双管理器），只 POST /bridge/start（与设置页按钮同一条路）
#   - 只在配置 总开关=true 时动作：用户主动关桥后不会被强行拉起
#   - 两次拉起至少间隔 60s：桥若反复崩溃不会刷爆 host 接口
#   - 只读 ~/.dsh/wechat-bridge-config.json 与 curl，不碰微信进程
#
# 手跑：  nohup bash tools/watchdog.sh >/dev/null 2>&1 &
# 开机自启：bash tools/install_watchdog.sh（装 LaunchAgent，可用 uninstall 卸载）

CFG="$HOME/.dsh/wechat-bridge-config.json"
DSH="${DSH_ORIGIN:-http://127.0.0.1:62890}"
WLOG="$HOME/.dsh/wx-mac-bridge/watchdog.log"
LAST=0

log() { echo "[$(date '+%m-%d %H:%M:%S')] $*" >> "$WLOG"; }

log "看门狗启动（DSH=$DSH，每 20s 巡检）"
while true; do
  sleep 20
  pgrep -f "wechat_bridge.py --dsh" >/dev/null 2>&1 && continue
  NOW=$(date +%s)
  [ $((NOW - LAST)) -lt 60 ] && continue
  ON=$(/usr/bin/python3 -c "import json;print(bool(json.load(open('$CFG')).get('总开关')))" 2>/dev/null)
  [ "$ON" = "True" ] || continue
  # 桥死时其 caffeinate -d 子进程已成孤儿（kill -9 场景走不到 finally），重启前顺手清掉防堆积
  # 括号技巧防 pkill 自匹配误伤（2026-11-28 两次实锤误杀排查用进程）
  pkill -f "caffeinate[ ]-d" 2>/dev/null || true
  curl -s -m 10 -X POST "$DSH/dsh-wechat-bridge/bridge/start" -o /dev/null
  LAST=$NOW
  log "桥进程不在且总开关开 → 已触发 bridge/start"
done
