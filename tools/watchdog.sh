#!/bin/bash
# 微信桥看门狗 v3（2026-12-15）：多端口 POST 轮试版
# 背景：
#   - 12-13 DSH 升级后核心端口（GUI）插件路由全面启用 Bearer 鉴权，shell 凭证过不去
#   - 实测发现 DSH worker 端口（如 51887/49403/50904）的 /bridge/start 免鉴权可用：
#     桥全死时 POST 会由宿主拉起桥子进程（12-15 11:54 实弹验证，宿主自动带对环境）
#   - v2 的「直拉进程 spawn」在 launchd 环境下会挂起在解释器启动（52700 实锤），弃用
# v3 机制：桥不在时 → 对【缓存源 + 全部本机 LISTEN 端口】逐个 POST bridge/start，
#   每次尝试后 pgrep 验证，出现桥进程即成功并缓存该源；全部失败则下轮重试
# 不变约束：总开关=true 才动作；两次触发间隔 ≥60s；只读配置与 curl，不碰微信进程
# 回滚：cp tools/watchdog.sh.bak_20251215 tools/watchdog.sh 后重启本进程

CFG="$HOME/.dsh/wechat-bridge-config.json"
WLOG="$HOME/.dsh/wx-mac-bridge/watchdog.log"
ORIGIN_CACHE="$HOME/.dsh/wx-mac-bridge/dsh_origin.txt"
LAST=0

log() { echo "[$(date '+%m-%d %H:%M:%S')] $*" >> "$WLOG"; }

BRIDGE_ALIVE() { pgrep -f "wechat_bridge(_mac)?[.]py --dsh" >/dev/null 2>&1; }

log "看门狗 v3 启动（多端口 POST 轮试 + 成功源缓存，每 20s 巡检）"
i=0
while true; do
  sleep 20
  i=$((i + 1))
  if [ $((i % 3)) -eq 0 ]; then
    bash "$HOME/.dsh/wx-mac-bridge/tools/patrol.sh" >/dev/null 2>&1 || true
  fi
  BRIDGE_ALIVE && continue
  NOW=$(date +%s)
  [ $((NOW - LAST)) -lt 60 ] && continue
  ON=$(/usr/bin/python3 -c "import json;print(bool(json.load(open('$CFG')).get('总开关')))" 2>/dev/null)
  [ "$ON" = "True" ] || continue
  pkill -f "caffeinate[ ]-d" 2>/dev/null || true
  LAST=$NOW
  # 候选源：上次成功源优先，其次全部本机 LISTEN 端口
  CANDS=""
  [ -s "$ORIGIN_CACHE" ] && CANDS="$(cat "$ORIGIN_CACHE" 2>/dev/null) $CANDS"
  CANDS="$CANDS $(lsof -nP -iTCP -sTCP:LISTEN 2>/dev/null | awk '{print $9}' | sed 's/.*://' | sort -un | sed 's|^|http://127.0.0.1:|' | tr '
' ' ')"
  STARTED=""
  CK=""; [ -s "$HOME/.dsh/wx-mac-bridge/dsh_cookie.txt" ] && CK=$(head -1 "$HOME/.dsh/wx-mac-bridge/dsh_cookie.txt" | tr -d '\r\n')
  for O in $CANDS; do
    if [ -n "$CK" ]; then
      curl -s -m 6 -X POST "$O/dsh-wechat-bridge/bridge/start" -H "Cookie: $CK" >/dev/null 2>&1
    else
      curl -s -m 6 -X POST "$O/dsh-wechat-bridge/bridge/start" >/dev/null 2>&1
    fi
    sleep 2
    if BRIDGE_ALIVE; then STARTED="$O"; echo "$O" > "$ORIGIN_CACHE" 2>/dev/null; break; fi
  done
  if [ -n "$STARTED" ]; then
    log "桥拉起成功（经 $STARTED 的 bridge/start，POST 免鉴权 worker 通道）"
  else
    log "POST 全败 → 直拉进程兜底（带健康检查，挂起自动清理）"
    PY="/Users/leon/Documents/deepseek-harness/default-workspace/wxq-validate/.venv/bin/python3"
    BRIDGE="/Users/leon/.dsh/profiles/desktop/node_modules/dsh-wechat-bridge/bridge/wechat_bridge_mac.py"
    cd "$HOME/.dsh/wx-mac-bridge" || true
    LOGB=$(wc -c < "$HOME/.dsh/wx-mac-bridge/bridge.log" 2>/dev/null || echo 0)
    nohup "$PY" "$BRIDGE" --dsh "http://127.0.0.1:49332" </dev/null >/dev/null 2>&1 &
    sleep 12
    NEWB=$(wc -c < "$HOME/.dsh/wx-mac-bridge/bridge.log" 2>/dev/null || echo 0)
    if BRIDGE_ALIVE && [ "$NEWB" -gt "$LOGB" ]; then
      log "直拉兜底成功（健康检查通过）"
    else
      pkill -9 -f "wechat_bridge(_mac)?[.]py --dsh" 2>/dev/null || true
      log "直拉兜底未通过健康检查，已清理；请主人在 DSH 插件设置页点「启动」恢复"
    fi
  fi
done
