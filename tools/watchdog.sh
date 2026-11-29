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
WLOG="$HOME/.dsh/wx-mac-bridge/watchdog.log"
ORIGIN_CACHE="$HOME/.dsh/wx-mac-bridge/dsh_origin.txt"
LAST=0

log() { echo "[$(date '+%m-%d %H:%M:%S')] $*" >> "$WLOG"; }

# DSH 端口每次启动会变（2026-11-29 实锤：DSH 重启后 62890→53034，旧版看门狗对着死端口空触发 3 轮，
# 桥死了近 20 分钟没人拉起）。解析顺序：环境变量 → 缓存文件（先验证还活着）→ 探测本机 LISTEN 端口 → 兜底。
resolve_dsh() {
  if [ -n "${DSH_ORIGIN:-}" ]; then echo "$DSH_ORIGIN"; return; fi
  if [ -s "$ORIGIN_CACHE" ]; then
    O=$(cat "$ORIGIN_CACHE" 2>/dev/null)
    curl -s -m 2 "$O/dsh-wechat-bridge/state" 2>/dev/null | grep -q '"ok":true' && { echo "$O"; return; }
  fi
  for p in $(lsof -nP -iTCP -sTCP:LISTEN 2>/dev/null | awk '{print $9}' | sed 's/.*://' | sort -u); do
    case "$p" in *[!0-9]*) continue ;; esac
    [ "$p" -lt 1024 ] && continue
    O="http://127.0.0.1:$p"
    if curl -s -m 2 "$O/dsh-wechat-bridge/state" 2>/dev/null | grep -q '"ok":true'; then
      echo "$O" > "$ORIGIN_CACHE" 2>/dev/null
      echo "$O"; return
    fi
  done
  echo "http://127.0.0.1:62890"
}

log "看门狗启动（DSH 端口动态发现，每 20s 巡检）"
i=0
while true; do
  sleep 20
  # 巡检（只读告警）每 3 轮约 60s 跑一次：无论桥死活都要扫日志，故放在进程检查之前
  i=$((i + 1))
  if [ $((i % 3)) -eq 0 ]; then
    bash "$HOME/.dsh/wx-mac-bridge/tools/patrol.sh" >/dev/null 2>&1 || true
  fi
  pgrep -f "wechat_bridge.py --dsh" >/dev/null 2>&1 && continue
  NOW=$(date +%s)
  [ $((NOW - LAST)) -lt 60 ] && continue
  ON=$(/usr/bin/python3 -c "import json;print(bool(json.load(open('$CFG')).get('总开关')))" 2>/dev/null)
  [ "$ON" = "True" ] || continue
  # 桥死时其 caffeinate -d 子进程已成孤儿（kill -9 场景走不到 finally），重启前顺手清掉防堆积
  # 括号技巧防 pkill 自匹配误伤（2026-11-28 两次实锤误杀排查用进程）
  pkill -f "caffeinate[ ]-d" 2>/dev/null || true
  DSH=$(resolve_dsh)
  RES=$(curl -s -m 10 -X POST "$DSH/dsh-wechat-bridge/bridge/start" 2>/dev/null)
  LAST=$NOW
  if echo "$RES" | grep -q '"ok":true'; then
    log "桥进程不在且总开关开 → 已触发 bridge/start（DSH=$DSH）"
  else
    log "触发 bridge/start 失败（DSH=$DSH）：${RES:-无响应}"
  fi
done
