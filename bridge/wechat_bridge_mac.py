#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
DSH · 微信桥接 Mac 版 v2（OCR 采集 + AppleScript 发送；不注入、不修改微信、不碰数据库）

与 Windows 版同一 HTTP 契约，桥脚本可互换：
  - 收：每轮截窗 → accurate OCR 读取「当前已打开会话」的气泡 → 新消息 POST /dsh-wechat-bridge/receive；
        侧栏快照差分只用于提示「其他会话有新消息」（不推送）
  - 发：GET /outbox → 校验目标会话已打开 → 剪贴板粘贴 → OCR 验证落进输入框 → 回车 →
        OCR 复核气泡 → POST /outbox/ack
  - 中间：桥作为 HTTP 客户端与 DSH 通信；host.js 只负责用「解释器」拉起本脚本

⚠ 架构决策（2026-11-27 22:44 干净登录态第 12 次实测）：
  微信 4.2 的 Cmd+F 搜索→回车开会话链路**不可用且有剧毒**——回车必然落进搜一搜网页，
  且搜索面板一旦打开就无法用 Esc/Cmd+W 关闭（合成鼠标被自绘 UI 全链路过滤），只能重启微信，
  而重启即登出。因此：**桥永不调用搜索**。使用前提 = 用户在微信里手动打开目标会话并保持打开。

防回环（三层）：
  1. 气泡方向：自己发的消息靠右（x_end 大），永不回推
  2. 文本回显：自己刚发出去的文本 180 秒内不再当作新消息
  3. 发送静默：发完往某会话后 15 秒内，该会话的新气泡不再推送

已验证的性能假设（2026-11-27 实测）：
  - accurate + 裁剪侧栏(310pt) ≈ 0.6s；accurate + 裁剪消息区 ≈ 1-2s；全窗 accurate ≈ 16s（禁止使用）
  - fast 模式中文输出为乱码（禁用）
  - 显示器睡眠期间截图返回黑图/失败、一切点击空操作 → 常驻 caffeinate -d + 截图体积合理性检查（capture_window）
  - 搜索面板卡在打开态（窗口宽 1174pt，Esc/Cmd+W 均无效）→ receive_once 拒绝解析并提示人工关闭
  - 发送后 osascript rc=0 不代表发出（焦点可能被搜索框劫持）→ send_via_ui OCR 复核气泡/输入框

手跑：
  python3 wechat_bridge.py --dsh http://127.0.0.1:62890 [--token xxx]
  python3 wechat_bridge.py --scan-debug        # 扫一次：侧栏快照 + 打开会话气泡解析
"""

import argparse
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
import urllib.request
from collections import deque

try:  # 合成点击（多会话切换原语）：需辅助功能权限；缺库时调度器自动降级关闭
    from ApplicationServices import (CGEventCreateMouseEvent, CGEventPost, CGPoint,
                                     kCGEventMouseMoved, kCGEventLeftMouseDown,
                                     kCGEventLeftMouseUp, kCGHIDEventTap)
    _HAVE_CG = True
except Exception:
    _HAVE_CG = False

STATE_DIR = os.path.expanduser("~/.dsh/wx-mac-bridge")
STATE_FILE = os.path.join(STATE_DIR, "ocr_state.json")
CONFIG_FILE = os.path.expanduser("~/.dsh/wechat-bridge-config.json")

DSH = ""
TOKEN = ""
POLL_SEC = 3.0
OUTBOX_POLL_SEC = 1.0   # 出站轮询：纯 HTTP GET，压到 1s 让回复早 1-2s 出门（延迟审计建议）
CFG = {"主人": [], "屏蔽": [], "活跃群": [], "群上下文条数": 6, "日记": True,
       "日记目录": "", "群回复间隔秒": 30.0, "群每小时上限": 6.0}
MY_NICK = ""
ALIASES = []        # 群里 @ 这些名字才算「点名」（--aliases + 设置页「主人」）

TOOL_DIR = ""       # bin 目录（wx_winid / wx_ocr）

# ---- 运行时状态 ----
sidebar_snap = {}    # 会话名 -> 预览文本（上次扫描）
seen_bubbles = {}    # 会话名 -> deque([...]) 最近消息文本（防重复推送）
sent_echo = {}       # (会话名, 规整文本) -> 发送时刻
sent_texts = {}      # 规整文本 -> 发送时刻（全局回显键，免疫标题 OCR 变体）
muted_until = {}     # 会话名 -> 时刻（发送后静默窗口）
last_push = {}       # 会话名 -> 上次推送时刻（每会话限频）
chat_hits = {}       # 群名 -> [回复时刻]（群频率闸：回复间隔 + 每小时上限）
recent_texts = {}    # 归一键 -> deque([...]) 最近读到的消息原文（群上下文拼给模型看）
_miss_streak = 0     # 窗口连续缺失轮数（自愈计数）
_last_reopen = 0.0   # 上次 reopen 尝试时刻
last_open_title = "" # 当前读取的已打开会话标题（切换会话时重置指纹，不推历史）
log_fd = None
_SAVE_LOCK = threading.Lock()   # 状态写盘锁：采集循环与出站线程都写 ocr_state.json
# UI 串行锁：点击/粘贴/回车/复核整个序列同一时刻只允许一个线程做。
# 采集调度（visit_cycle）和出站（outbox_loop）并发操作 UI 会互相打断——
# 轻则发送复核假阴，重则剪贴板贴进错误会话（2026-12-01 15:05 实测并发窗口）。
# RLock：send 路径持锁时调 open_chat_by_click，同线程重入不死锁。
_UI_LOCK = threading.RLock()
PUSH_OFF = False     # rotate-test 自测模式：只点开采集、不推送
last_sidebar = {}    # 最近一轮侧栏快照（多会话调度器读）
img_sigs = {}        # 会话 -> 图片气泡签名 deque（入站图片去重）
img_last_push = {}   # 会话 -> 上次入站图片推送时刻 ms（45 秒冷却，防 AI 回复引起 bbox 变化连环触发）
_green_veto_log = {} # 会话 -> 上次「自家泡否决」日志时刻 ms（60s 限频，防每轮轮询刷屏）
last_pasted = {}     # 会话 -> 上次尝试粘贴进输入框的文本（规整）。残文识别：
                     # 发送前输入框内容与它相符=自己上次的残文，可安全清场；
                     # 对不上可能是用户草稿，拒发且绝不清场（防误删）
visit_snap = {}      # 上次访问周期后的侧栏快照（归一键 -> 预览），差分用
VISIT_MIN_GAP = 10.0 # 两次多会话访问周期的最小间隔（秒）。15→10：入站延迟对齐期 0-15s→0-10s（延迟审计：多会话入站 26s 里槽位对齐占 12s）

TIME_RE = re.compile(r"^(?:(?:[01]?\d|2[0-3]):[0-5]\d|星期[一二三四五六日天]|昨天|前天|\d{1,2}/\d{1,2})(?:\s*(?:[01]?\d|2[0-3]):[0-5]\d)?$")  # 也拦「昨天17:44」这类日期+时间连写的时间分隔行
NEWMSG_RE = re.compile(r"新消息$")


def log(*a):
    line = "[%s] %s" % (time.strftime("%m-%d %H:%M:%S"), " ".join(str(x) for x in a))
    print(line, flush=True)
    if log_fd:
        log_fd.write(line + "\n")
        log_fd.flush()


def norm(t):
    return re.sub(r"\s+", "", str(t or ""))


def run(cmd, timeout=60):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return r.returncode, r.stdout, r.stderr
    except Exception as e:
        return -1, "", repr(e)


def click_at(x_pt, y_pt):
    """屏幕点坐标合成左键点击（move→down→up）。优先 pyobjc CGEvent；缺库退回自带
    wx_click 二进制（Swift+CoreGraphics）——裸 python3 也能驱动多会话调度。
    坑（2026-12-01 实测）：osascript「System Events click at」在微信上必报 -25208，
    这条路是死的，别再试。"""
    if _HAVE_CG:
        for ev in (kCGEventMouseMoved, kCGEventLeftMouseDown, kCGEventLeftMouseUp):
            CGEventPost(kCGHIDEventTap, CGEventCreateMouseEvent(None, ev, CGPoint(x_pt, y_pt), 0))
            time.sleep(0.05)
        return True
    tool = os.path.join(TOOL_DIR, "wx_click")
    if os.path.isfile(tool) and os.access(tool, os.X_OK):
        rc, _o, _e = run([tool, "%.1f" % x_pt, "%.1f" % y_pt], timeout=15)
        return rc == 0
    return False


# ---------------- HTTP ----------------

TOKEN_FILE = "/Users/leon/.dsh/wx-mac-bridge/dsh_token"


def _dsh_credential():
    """DSH API 凭证（主人从已登录浏览器复制的 Cookie 串，600 文件存放）；缺失返回空。"""
    try:
        with open(TOKEN_FILE, encoding="utf-8") as f:
            v = f.read().strip()
        return v.splitlines()[0].strip() if v else ""
    except Exception:
        return ""


def _dsh_authority():
    """Cookie 的签发 authority（dsh_token 第 2 行，形如 127.0.0.1:62825）；缺失返回空。
    鉴权插件按「请求头 Host」校验 authority（2026-12-15 16:41 实测），与实际连接端口无关——
    带 Host 覆盖打任何存活端口都能过墙，桥从此对 DSH 端口轮换免疫。"""
    try:
        with open(TOKEN_FILE, encoding="utf-8") as f:
            lines = f.read().strip().splitlines()
        return lines[1].strip() if len(lines) > 1 else ""
    except Exception:
        return ""


def http_json(path, payload=None, method=None, extra_headers=None):
    url = DSH + path
    data = None
    headers = {"content-type": "application/json"}
    if extra_headers:
        headers.update(extra_headers)
    if TOKEN:
        headers["x-bridge-token"] = TOKEN
    ck = _dsh_credential()
    if ck:
        # 双头保险：Cookie 头（新鉴权插件的签发 Cookie）+ Bearer（若未来支持）
        headers["Cookie"] = ck
        headers["Authorization"] = "Bearer " + ck
        au = _dsh_authority()
        if au:
            headers["Host"] = au
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        method = method or "POST"
    req = urllib.request.Request(url, data=data, headers=headers, method=method or "GET")
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.loads(r.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as e:
        return {"ok": False, "说": "HTTP %s" % e.code}
    except Exception as e:
        return {"ok": False, "说": str(e)}


# P3a 影子检测层：只读解密库感知（模块缺失/异常时自动静默，不影响 OCR 主路）
try:
    import wechat_bridge_dbdetect as _dbd
except Exception as _e:
    _dbd = None
    print("[桥] dbdetect 导入失败，读库检测不可用：", repr(_e), flush=True)


def refresh_config():
    global CFG
    r = http_json("/dsh-wechat-bridge/state")
    c = (r or {}).get("配置") if isinstance(r, dict) else None
    if not isinstance(c, dict):
        return False
    CFG = {
        "主人": [str(x).strip() for x in (c.get("主人") or []) if str(x).strip()],
        "屏蔽": [str(x).strip() for x in (c.get("屏蔽") or []) if str(x).strip()],
        "活跃群": [str(x).strip() for x in (c.get("活跃群") or []) if str(x).strip()],
        "群上下文条数": max(0, min(50, int(c.get("群上下文条数") or 0))),
        "日记": c.get("日记") is not False,
        "日记目录": str(c.get("日记目录") or "").strip(),
        "群回复间隔秒": max(0.0, float(c.get("群回复间隔秒") or 0)),
        "群每小时上限": max(0.0, float(c.get("群每小时上限") or 0)),
    }
    # 主人别名热并：点名判定靠 ALIASES（启动时并入「主人」），配置改动后不重启也要生效
    for _m in CFG["主人"]:
        _nk = norm(_m)
        if _nk and _nk not in {norm(a) for a in ALIASES}:
            ALIASES.append(_m)
    return True


# ---------------- 状态持久化 ----------------

def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_state():
    global sidebar_snap, seen_bubbles
    # 加锁防半截写：采集循环与出站线程并发写，torn write 会丢回显键 → 重启窗口内回声重推
    with _SAVE_LOCK:
        os.makedirs(STATE_DIR, exist_ok=True)
        now = time.time()
        try:
            with open(STATE_FILE, "w", encoding="utf-8") as f:
                json.dump({
                    "sidebar": sidebar_snap,
                    "seen": {k: list(v) for k, v in seen_bubbles.items()},
                    "sent_texts": {k: v for k, v in sent_texts.items()
                                   if now - v < 180},
                    "last_pasted": last_pasted,   # 残文识别跨重启：不然重启后输入框残文
                }, f, ensure_ascii=False)         # 会被当用户草稿，所有发送被拒（R8 实锤）
        except Exception as e:
            log("⚠ 状态保存失败：", repr(e))


# ---------------- 采集三件套 ----------------

def window_info():
    rc, out, err = run([os.path.join(TOOL_DIR, "wx_winid")], timeout=15)
    if rc != 0:
        return None
    try:
        info = json.loads(out.strip().splitlines()[-1])
        return info if info.get("found") else None
    except Exception:
        return None


def reopen_wechat():
    """微信主窗口被关掉时（进程在、窗口无），把主窗口拉回来。
    坑（2026-11-28 实测）：`open -a WeChat` 对已运行但无窗的微信只激活、**不重建窗口**
    （桥连试 3 次 rc=0 但窗口始终没回来）；重建窗口必须走 osascript 的 reopen Apple Event。
    坑（2026-12-01 23:10-23:24 实锤）：reopen 连续 14 分钟 rc=0 但窗口始终没回来且日志
    看不出成败——升级链：reopen → 验证 → open -a → 验证 → 还不行就明说「请人工打开
    微信（可能停在扫码登录）」，别再让日志干转。"""
    def _window_back():
        info = window_info()
        return info.get("windowid") if info else None

    rc, _, err = run(["osascript", "-e", 'tell application "WeChat" to reopen',
                      "-e", 'tell application "WeChat" to activate'], timeout=15)
    if rc != 0:
        log("⚠ osascript reopen/activate 失败 rc=%s %s" % (rc, (err or "").strip()[:120]))
    time.sleep(3)
    wid = _window_back()
    if wid:
        log("reopen 成功：窗口回来了（windowid=%s）" % wid)
        return
    rc2, _, err2 = run(["open", "-a", "WeChat"], timeout=15)
    if rc2 != 0:
        log("⚠ open -a WeChat 兜底也失败 rc=%s %s" % (rc2, (err2 or "").strip()[:120]))
    time.sleep(6)
    wid = _window_back()
    if wid:
        log("open -a 兜底成功：窗口回来了（windowid=%s）" % wid)
    else:
        log("⚠ 窗口仍不在（reopen+open -a 都试过）——可能停在扫码登录或微信未登录，请人工打开微信；桥会继续每轮重试")


def capture_window(winid, out_png):
    """截窗。坑（2026-11-27 实测）：显示器睡眠期间 screencapture 返回黑图/失败，
    且黑图 os.path.exists 也能过 —— 必须按体积做合理性检查，小图先唤醒再重试。"""
    def _shot():
        rc, _, err = run(["/usr/sbin/screencapture", "-x", "-o",
                          "-l%d" % winid, out_png], timeout=20)
        ok = rc == 0 and os.path.exists(out_png)
        size = os.path.getsize(out_png) if ok else 0
        # 阈值 60KB：聊天窗口内容稀疏时（纯深色背景+几行字）PNG 仅 ~150KB，
        # 而睡眠黑图（同尺寸纯黑）压缩后 ~20-30KB —— 60KB 能干净区分两者。
        # （2026-11-30 实测：150KB 阈值会把 148KB 的正常稀疏画面判成失败 → 桥空转）
        return ok and size > 60 * 1024, size
    ok, size = _shot()
    if ok:
        return True
    # 2026-11-28 实测：显示器睡着时 screencapture 也可能直接报错（rc!=0、无文件）
    # —— 与「截到了但体积可疑地小」一并走唤醒重试，不区分失败形态
    run(["caffeinate", "-u", "-t", "2"], timeout=10)
    time.sleep(1.0)
    ok, _ = _shot()
    return ok


def ocr_png(png, crop=None):
    """裁剪 accurate OCR。crop=(x,y,w,h) 像素。返回 [{text,x,y,w,h}]。"""
    cmd = [os.path.join(TOOL_DIR, "wx_ocr"), png]
    if crop:
        cmd += [str(int(v)) for v in crop]
    rc, out, err = run(cmd, timeout=60)
    if rc != 0:
        log("⚠ OCR 失败 rc=%s %s" % (rc, (err or "").strip()[:120]))
        return []
    rows = []
    for line in out.splitlines():
        try:
            rows.append(json.loads(line))
        except Exception:
            continue
    return rows


def crop_from(info, x_pt, y_pt, w_pt, h_pt):
    """点坐标 -> 像素裁剪框（随窗口实际位置/缩放换算）。"""
    s = float(info.get("scale") or 2.0)
    x0 = max(0, int(x_pt * s))
    y0 = max(0, int(y_pt * s))
    w = max(1, int(w_pt * s))
    h = max(1, int(h_pt * s))
    return (x0, y0, w, min(h, int(info["h"] * s) - y0))


# ---------------- 颜色探针（确定性信号，不靠 OCR 猜字） ----------------
# 标定（2026-11-27 深色模式实测，bin/wx_pixel）：
#   侧栏选中行绿底 76,165,111（x=130..590 四点一致）／未选中行 47-68 灰
#   发出气泡绿 106,206,146 ／ 消息区空白 30,30,31
#   判据：绿通道显著高于红蓝 → 选中行 / 发出气泡

def probe_color(png, x, y, w=6, h=6):
    """区域平均色 (r,g,b)，失败返回 None。"""
    cmd = [os.path.join(TOOL_DIR, "wx_pixel"), png,
           str(int(x)), str(int(y)), str(int(w)), str(int(h))]
    rc, out, err = run(cmd, timeout=15)
    if rc != 0:
        return None
    try:
        r, g, b = (int(v) for v in out.strip().split(","))
        return (r, g, b)
    except Exception:
        return None


def is_wechat_green(rgb):
    return bool(rgb) and rgb[1] >= rgb[0] + 40 and rgb[1] >= rgb[2] + 30 and rgb[1] >= 120


def selected_chat(png, sidebar_y):
    """侧栏选中行 = 绿底。y 为全窗 OCR 行的名称行顶（px），探针取名称行中部（+30px）。
    坑：曾带旧裁剪偏移 +56px 探到行底边缘外，绿底漏判导致会话名回退成噪音标题
    （「李健主号く」），又误判为换会话重新铺底、漏推消息 —— 偏移必须与切片坐标系一致。"""
    for name, y in (sidebar_y or {}).items():
        if is_wechat_green(probe_color(png, 300, y + 30)):
            return name
    return None


_sidebar_y = {}      # parse_sidebar 顺带记录：会话名 -> 侧栏裁剪内 y（选中行颜色探针用）


# ---------------- 侧栏解析 ----------------

def is_noise_row(r, sidebar_right_px):
    t = (r.get("text") or "").strip()
    if not t:
        return True
    if TIME_RE.match(t):
        return True
    if re.fullmatch(r"[\dA-Za-z]{1,3}", t):   # 未读红点数字 / 静音图标误读
        return True
    if r.get("x", 0) >= sidebar_right_px:      # 时间/图标列
        return True
    return False


def parse_sidebar(rows, img_w):
    """侧栏 OCR 行 -> {会话名: 预览}。
    聚类规则（实测：同一会话行内 y 间隔约 39px，会话行间 ≥ 88px）：y 间隔 > 60px 切新会话；
    每簇最上面一行是会话名，其余行按 y 拼成预览。"""
    right_px = int(img_w * 0.79)   # 裁剪宽 310pt 内，时间列大约在 0.79 之后
    rows = [r for r in rows if r.get("y", 0) > 55]           # 滤掉顶部搜索框
    rows = [r for r in rows if not is_noise_row(r, right_px)]
    rows.sort(key=lambda r: (r["y"], r["x"]))
    clusters = []
    for r in rows:
        if clusters and r["y"] - clusters[-1][-1]["y"] < 60:
            clusters[-1].append(r)
        else:
            clusters.append([r])
    out = {}
    _sidebar_y.clear()
    for cl in clusters:
        name = (cl[0].get("text") or "").strip()
        if not name or name in ("搜索",):
            continue
        preview = "".join((c.get("text") or "").strip() for c in cl[1:])
        out[name] = preview
        _sidebar_y[name] = cl[0]["y"]
    return out


# ---------------- 消息区解析 ----------------

def classify_bg(rgb):
    """背景分类：green=out气泡, gray=in气泡, dark=聊天背景(无气泡=昵称行), None=不可判定。
    标定（2026-11-29 深色模式实测）：暗底 30,30,31 / in灰底 47,47,48 / out绿底 106,206,146。"""
    if rgb is None:
        return None
    r, g, b = rgb
    if is_wechat_green(rgb):
        return "green"
    mx = max(r, g, b)
    if 35 <= mx <= 100 and abs(r - g) < 25 and abs(g - b) < 30:
        return "gray"
    if mx <= 40:
        return "dark"
    return None


def parse_bubbles(rows, img_w, png=None, ox=0, oy=0):
    """消息区 OCR 行 -> [(方向, 文本, sender)]。方向 'in'=别人，'out'=自己。
    群聊：sender=昵称行（暗底漂浮文字，通过像素背景分类识别）；单聊：sender=空。
    分组规则（实测：同一气泡内 y 间隔 < 55px，气泡间 ≥ 55px）；
    方向规则：颜色探针正向证据（绿=out）+ 几何兜底。
    坑（2026-11-29 像素标定）：昵称行左缘 = 暗底 30,30,31；in 气泡左缘 = 灰 47,47,48；
    out 气泡左缘 = 绿 106,206,146。三种信号完全可分（classify_bg）。"""
    if not rows:
        return []
    rows = sorted(rows, key=lambda r: (r["y"], r["x"]))

    # 逐行背景分类：探针在文字左缘外 12px（气泡底内/聊天底）
    nick_rows = []       # 暗底漂浮文字 = 昵称候选
    bubble_rows = []     # 有气泡底的行
    for r in rows:
        t = (r.get("text") or "").strip()
        if not t or TIME_RE.match(t) or NEWMSG_RE.search(t):
            continue
        if png:
            px = ox + r["x"] - 12
            py = oy + r["y"] + r.get("h", 30) // 2
            bg = classify_bg(probe_color(png, px, py, 3, 3))
        else:
            bg = None
        if bg == "dark":
            nick_rows.append(r)
        else:
            bubble_rows.append(r)

    # 聚类（只用 bubble 行）
    bubble_rows = sorted(bubble_rows, key=lambda r: (r["y"], r["x"]))
    bubbles = []
    for r in bubble_rows:
        x_end = r["x"] + r["w"]
        if bubbles and r["y"] - bubbles[-1]["rows"][-1]["y"] < 55:
            bubbles[-1]["rows"].append(r)
            bubbles[-1]["x_start"] = min(bubbles[-1]["x_start"], r["x"])
            bubbles[-1]["x_end"] = max(bubbles[-1]["x_end"], x_end)
        else:
            bubbles.append({"rows": [r], "x_start": r["x"], "x_end": x_end})

    # 群聊昵称配对：每个昵称行找其下方最近的气泡（y 差 ≤ 80px），设为 sender
    for n in nick_rows:
        n_bottom = n["y"] + n.get("h", 30)
        best = None
        for b in bubbles:
            b_top = b["rows"][0]["y"]
            if b_top > n["y"] and 0 < b_top - n_bottom <= 80:
                if best is None or b["rows"][0]["y"] < best["rows"][0]["y"]:
                    best = b
        if best is not None:
            best.setdefault("sender", n["text"].strip())

    out = []
    for b in bubbles:
        text = "\n".join((r.get("text") or "").strip() for r in sorted(b["rows"], key=lambda r: r["y"]))
        if not text:
            continue
        side = None
        sender = b.get("sender", "")
        if png:
            mid_y = (b["rows"][0]["y"] + b["rows"][-1]["y"]) // 2
            # 探「气泡内边距条」（文字行两侧的纯底色带），不探文字行内：
            # 旧探点 (x_start+4, 行中+12) 在单行短气泡上会砸进字 → 非绿 → 短回复被几何
            # 兜底误判成 in（2026-12-01「终验OK」实锤）。左/右条任一绿 = out（正证据优先，
            # 非绿才交几何兜底，最终还有 sent_texts 180s 回显闸兜底）。
            for strip_x in (b["x_start"] - 8, b["x_end"] + 8):
                rgb = probe_color(png, ox + strip_x, oy + mid_y, 4, 4)
                if rgb and is_wechat_green(rgb):
                    side = "out"
                    break
        if side is None:
            if b["x_end"] > img_w * 0.935:
                side = "out"
            elif b["x_start"] < img_w * 0.45:
                side = "in"
            else:
                side = "in"
        out.append((side, text, sender))
    return out


# ---------------- 发送 ----------------

def frontmost_app():
    """当前前台应用名；查询失败返回 None。"""
    rc, out, err = run(["osascript", "-e",
                        'tell application "System Events" to get name of first process whose frontmost is true'],
                       timeout=15)
    return out.strip() if rc == 0 and out.strip() else None


def _归还焦点(prev_app):
    """发送结束（成功/失败/拒发）把前台还给用户。只在「当前前台还是微信」时动作——
    用户自己切走了就不抢。12-19 实弹：拒发路径此前不归还，微信一直占着用户前台。"""
    try:
        if not prev_app or "微信" in prev_app or "WeChat" in prev_app:
            return
        now = frontmost_app()
        if now and ("微信" in now or "WeChat" in now):
            run(["open", "-a", prev_app], timeout=15)
            log("前台已归还：" + prev_app)
    except Exception:
        pass


# 官方占位引导词白名单（12-19 W40「幻影草稿」：空框+占位词被 OCR 读成 4-5 字当草稿）。
# 主判据不依赖白名单——见 _草稿判定；白名单只辅助清理碎片。
_占位词 = ("长按鼠标", "语音输入", "按住说话", "点击说话", "长按说话",
           "输入消息", "说点什么", "说两句", "发言")


def _草稿判定(raw, 残文):
    """发送前草稿判定（12-20 W40 重构，根治「幻影草稿」）。返回 ('空'|'残文'|'草稿', 原始读数)。
    硬判据：微信输入框**有真实内容时必然出现「发送」按钮**；空框+占位引导词只有虚化
    占位词、没有按钮。OCR 读到「发送」二字 = 按钮在 = 有实体内容；读不到则框内无实体文本。
    - 无「发送」：去占位词后剩 ≤3 字碎片 → 占位态判空（碎片=OCR 噪声）；剩余更长则
      保守按草稿拒发（OCR 漏读按钮时仍保护真草稿，绝不动用户内容）；
    - 有「发送」：与上次残文精确/模糊匹配 → 自己残文可清场；否则真草稿拒发。
    注：读库管「收消息」，发送必须操作微信界面——发送前草稿检查只能看界面（OCR），
    与读库链路无关（李健问过：读库早上了为什么还会被引导词误导）。"""
    有按钮 = "发送" in raw
    余 = raw
    for ph in _占位词:
        余 = 余.replace(ph, "")
    余 = 余.replace("发送", "").strip()
    if not 有按钮:
        if len(余) <= 3:
            return "空", raw
        return "草稿", raw
    if 残文 and (残文 in raw or raw in 残文):
        return "残文", raw
    if len(raw) >= 8 and len(残文) >= 8:
        hits = windows = 0
        n = len(raw)
        step = max(1, (n - 8) // 8)
        for i in range(0, n - 8, step):
            windows += 1
            if raw[i:i + 8] in 残文:
                hits += 1
        if windows > 0 and hits >= max(2, windows // 2):
            return "残文", raw
    return "草稿", raw


# —— 发送重试队列（12-19 W36）：✗ 不再等于丢弃。5 分钟一档、连首败共 5 次，
#    队列落盘随桥重启续命；发送走同一条 send_via_ui 链（草稿保护/焦点归还天然生效）。
RETRY_INTERVAL_SEC = 60    # 12-20 W41：门闸前置后重试只是「查空闲」零打扰，可 60s 一档
RETRY_MAX = 60             # 60 次 × 60s = 1 小时覆盖
PENDING_FILE = os.path.join(STATE_DIR, "pending_send.json")


def _load_pending():
    try:
        with open(PENDING_FILE, encoding="utf-8") as f:
            v = json.load(f)
        return v if isinstance(v, list) else []
    except Exception:
        return []


def _save_pending(items):
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        with open(PENDING_FILE, "w", encoding="utf-8") as f:
            json.dump(items, f, ensure_ascii=False)
    except Exception as e:
        log("重试队列落盘失败:", repr(e))


def send_via_ui(chat, text):
    with _UI_LOCK:   # 从读标题到回车复核整段独占：贴错会话比发不出严重得多
        prev_app = frontmost_app()   # 激活微信前记住用户前台：任何出口都归还
        try:
            return _send_via_ui(chat, text)
        finally:
            _归还焦点(prev_app)


def _send_via_ui(chat, text):
    """发送到「当前已打开的会话」（禁用搜索链路）+ OCR 双重验证。
    坑（2026-11-27 第 12 次实测）：4.2.0 的 Cmd+F 搜索→回车必然落进搜一搜网页且面板关不掉
    （只能重启=登出），所以发送绝不碰搜索；目标会话没打开就直接失败。
    安全红线：按键前必须确认前台是微信——activate 若静默失败，Cmd+V 会落进用户正在用的
    应用（浏览器输入框等），AI 回复内容就发到别处了。
    流程：验标题 → activate+验前台 → 粘贴 → OCR 验输入框 → 回车 → OCR 复核气泡。"""
    # 12-15 16:18 实锤：窗口最小化/在其他空间时点侧栏必落空（连败 2 次丢回复）。
    # 发送第一步先把微信带到前台再定位窗口——activate 失败不阻断，下方前台验证闸兜底。
    run(["open", "-a", "WeChat"], timeout=15)
    time.sleep(0.8)
    info = window_info()
    if not info:
        return False, "微信主窗口不存在"
    png = os.path.join(STATE_DIR, "wx_send0.png")
    title, _ = read_open_chat(info, png)
    if not title:
        # db 模式不再自动巡访会话，微信常处于「无打开会话」态（2026-12-11 实锤：3 连败丢回复）。
        # 点侧栏打开目标会话再发（窗口不可见时仍失败，如实上报）。
        info0 = window_info() or info
        if not (info0 and open_chat_by_click(chat, info0)):
            return False, "没有已打开的会话，且点侧栏未命中「%s」（请把微信窗口带到可见桌面）" % chat
        time.sleep(0.3)
        title, _ = read_open_chat(window_info() or info, os.path.join(STATE_DIR, "wx_send0.png"))
        if not title:
            return False, "点侧栏后仍读不到会话标题（目标：%s），拒绝盲发" % chat
    nc, nt = norm(chat), norm(title)
    if nc not in nt and nt not in nc:
        # 目标会话没开着：先点侧栏打开再发。调度器刚把窗口切去别的会话时回复不再失败；
        # 「主动搭话」发到主人私聊、设置页 test-send 也走这条。
        # 坑（2026-12-01 生产实锤 14:13:59）：AI 回复到达时窗口停在「AI学习」→ ✗ 未打开，回复丢失。
        info0 = window_info()
        if not (info0 and open_chat_by_click(chat, info0)):
            return False, "目标会话「%s」未打开且点侧栏未命中（当前打开：「%s」）" % (chat, title)
        time.sleep(0.3)
        title2, _ = read_open_chat(window_info() or info, os.path.join(STATE_DIR, "wx_send0.png"))
        if not title2 or (nc not in norm(title2) and norm(title2) not in nc):
            return False, "点击打开「%s」后标题未确认（读到「%s」），拒绝盲发" % (chat, title2)

    prev_app = frontmost_app()
    run(["open", "-a", "WeChat"], timeout=15)
    time.sleep(0.8)
    front = frontmost_app()
    if not front or ("微信" not in front and "WeChat" not in front):
        return False, "无法把微信带到前台（当前前台：%s），拒绝盲发" % (front or "未知")

    def _click_input():
        """点击输入框中心钉住键盘焦点。坑（2026-12-01 23:30 实锤）：激活≠输入焦点——
        用户正在用机时焦点随时被抢，Cmd+V 落点随机（可能进搜索框/根本不落）。
        先点输入框（几何固定：消息区下方 h-145..h）让粘贴有确定落点。"""
        info_c = window_info() or info
        s_c = float(info_c.get("scale") or 2.0)
        cx = float(info_c["x"]) + (312 + int(info_c["w"])) / 2.0
        cy = float(info_c["y"]) + int(info_c["h"]) - 90
        click_at(cx, cy)
        time.sleep(0.35)

    def _paste_clip():
        try:
            subprocess.run(["pbcopy"], input=text.encode("utf-8"), check=True, timeout=10)
        except Exception as e:
            return False, "剪贴板写入失败：" + repr(e)
        # 按键前最后一瞬再验前台+再点输入框：预检查 OCR 那几秒焦点可能已被用户抢走
        # （2026-12-02 00:47 R5 实锤：贴完输入框还是空占位符=Cmd+V 落空）。宁慢不误贴。
        front = frontmost_app()
        if not front or ("微信" not in front and "WeChat" not in front):
            return False, "按键前前台已不是微信（%s），放弃粘贴" % (front or "未知")
        _click_input()
        run(["osascript", "-e",
             'tell application "System Events" to keystroke "v" using command down'],
            timeout=15)
        time.sleep(1.0)
        return True, ""

    def _clear_input():
        """清空输入框。只允许在「焦点已钉在输入框」的路径上调用：
        刚点过输入框，或输入框内容确认是我们自己上次的残文。"""
        run(["osascript", "-e",
             'tell application "System Events"\n'
             'keystroke "a" using command down\n'
             'delay 0.2\n'
             'key code 51\n'
             'end tell'], timeout=15)
        time.sleep(0.3)

    def _inp_text():
        """OCR 输入框切片文本（滤掉「发送」按钮字样）。None=截窗失败。"""
        info2 = window_info() or info
        png2 = os.path.join(STATE_DIR, "wx_send1.png")
        if not capture_window(info2.get("windowid", 0), png2):
            return None
        s2 = float(info2.get("scale") or 2.0)
        rows2 = ocr_png(png2)
        txt = norm("".join((r.get("text") or "") for r in slice_rows(
            rows2, int(312 * s2), int((int(info2["h"]) - 145) * s2),
            int(info2["w"] * s2), int((int(info2["h"]) - 45) * s2))
            if (r.get("text") or "").strip() != "发送"))
        # 空框占位提示也是文字，会被当成草稿/拖长长度判定（2026-12-02 00:40 R4 实锤）：
        for ph in ("长按鼠标", "语音输入", "按住说话"):
            txt = txt.replace(ph, "")
        return txt

    # ① 粘贴前先看输入框：上次自己的残文 → 安全清场；未知内容（可能是用户草稿）→ 拒发
    #    坑（2026-12-01 23:48 R3 实锤）：失败残留不清场会堵死后续所有发送
    _click_input()
    cur = _inp_text()
    if cur is None:
        return False, "发送前截窗失败，无法确认输入框状态，拒绝盲发"
    判定, 原读 = _草稿判定(cur, last_pasted.get(nc, ""))
    if 判定 == "空":
        log("输入框判空（原始读数 %d 字：%s——占位引导词/噪声，无「发送」按钮），直接发送"
            % (len(cur), 原读[:24]))
    elif 判定 == "残文":
        _clear_input()   # 自己上次的残文，清场安全
        log("清掉上次发送残留的输入框残文（%d 字）" % len(cur))
    else:
        return False, "输入框有未发送内容（%d 字，可能是你的草稿），已拒发且未动它；清空后我再发" % len(cur)

    # ② 粘贴 + 分级验证：先复查（渲染慢一拍很常见，2026-12-01 23:43 实锤 0.8s 就误判），
    #    确实没贴上才清场重贴一次
    ok_paste, err = _paste_clip()
    if not ok_paste:
        return False, err
    want = norm(text)[:10]

    def _verify_paste():
        """验证粘贴落进输入框且没裹挟别的内容。True / False / None(截窗失败)。
        三层锚点：①开头 10 字 ②结尾 12 字（长文本滚出视野只显尾行，01:37 实锤）
        ③模糊锚点：OCR 会把 URL/括号/符号读错（2026-12-02 14:16 生产实锤：带链接的
        天气回复首尾锚点全失灵），采样输入框的 8 字窗口去全文里找，命中 ≥2 处即认。
        模糊命中后做裹挟检查：输入框长度不得超全文 1.35 倍+12（真草稿几乎不含
        我们文本的连续片段，模糊命中数≈0，照旧拒发）。"""
        cur2 = _inp_text()
        if cur2 is None:
            return None
        if not cur2:
            return False
        full = norm(text)
        want = norm(text)[:10]
        tail = full[-12:]
        if (want and want in cur2) or (len(tail) >= 6 and tail in cur2):
            clean = True
        else:
            hits = 0
            n = len(cur2)
            if n >= 8:
                step = max(1, (n - 8) // 8)
                for i in range(0, n - 8, step):
                    if cur2[i:i + 8] in full:
                        hits += 1
            clean = hits >= 2
        if clean:
            return len(cur2) <= max(int(len(full) * 1.35) + 12, 30)
        return False

    v = _verify_paste()
    if v is False:
        time.sleep(0.9)
        v = _verify_paste()
    if v is False:
        _clear_input()   # 焦点在输入框（刚点过），清场安全
        ok_paste, err = _paste_clip()
        if not ok_paste:
            return False, err
        v = _verify_paste()
        if v is False:
            time.sleep(0.9)
            v = _verify_paste()
    last_pasted[nc] = norm(text)   # 记录本次粘贴内容：失败残留下次可识别、可安全清场
    if v is None:
        return False, "粘贴后截窗失败，无法复核，拒绝盲发"
    if v is False:
        # 放弃。残文已记入 last_pasted，下次发送会自动识别并清场；绝不在未知焦点下乱删。
        return False, "粘贴未落入输入框（重试后仍未确认，已放弃发送）"

    # 发送前先武装防回环（发送静默 20s + 文本回显 180s）——防接收循环竞态：
    # 接收循环可能在回车后的下一拍就把新气泡读到，若先读后武装就会自己推自己
    sent_echo[(chat, norm(text))] = time.time()
    muted_until[norm(chat)] = time.time() + 20
    sent_texts[norm(text)] = time.time()   # 全局回显键也预武装：标题变体互换也拦得住
    run(["osascript", "-e", 'tell application "System Events" to key code 36'],
        timeout=15)
    time.sleep(1.0)
    #  politely 把前台还给用户之前的应用（截窗 -l 对隐藏窗口照样可用，不影响复核）
    if prev_app and "微信" not in prev_app and "WeChat" not in prev_app:
        run(["open", "-a", prev_app], timeout=15)

    # 发送复核：文本出现在右侧气泡 或 输入框已清空。
    # 坑（2026-11-28 实测）：消息其实已落屏，但 +1s 首查赶在渲染/OCR 稳定前没读到，
    # 会留下「发送未确认」假失败账（不会重发，但审计失信）。给一次 +1.5s 二查——宁慢不误报。
    def _verify():
        info = window_info() or info2
        png = os.path.join(STATE_DIR, "wx_send2.png")
        if not capture_window(info.get("windowid", 0), png):
            return None, ""   # 截窗失败：不当失败，按「无法复核」放行
        s = float(info.get("scale") or 2.0)
        w_px = int(info["w"] * s)
        side_px = int(312 * s)
        top = int(88 * s)
        bot = int((int(info["h"]) - 140) * s)
        rows = ocr_png(png)
        bubbles = parse_bubbles(slice_rows(rows, side_px, top, w_px, bot),
                                w_px - side_px, png, side_px, top)
        outs = norm("".join(t for side, t, _s in bubbles if side == "out"))
        if want and want in outs:
            return True, "已发送（气泡复核命中）"
        inp = norm("".join((r.get("text") or "") for r in slice_rows(
            rows, side_px, bot, w_px, int(info["h"] * s))))
        if not inp.replace("发送", ""):   # 输入区只剩「发送」按钮标签 = 已清空
            return True, "已发送（输入框已清空）"
        return False, "发送未确认：气泡/输入框均未检测到"

    ok, 说 = _verify()
    if ok is False:
        time.sleep(1.5)   # 二次机会：等渲染/OCR 稳定再核一轮
        ok, 说 = _verify()
    if ok is not False:
        _arm_screen_seen(chat)   # 回声武装：自家气泡（含图片内嵌文字）直接标已读
    if ok is None:
        return True, "已发送（无法截窗复核）"
    return ok, 说


# ---------------- 出站图片（2026-12-01 实测通：剪贴板 PNGf → Cmd+V → 回车 → 气泡复核） ----------------

def _region_probe(info, png, x0_pt, y0_pt, x1_pt, y1_pt, step_pt=30):
    """消息区/输入区网格取色指纹（图片气泡无 OCR 文本，只能靠像素差分验证）。"""
    s = float(info.get("scale") or 2.0)
    sig = []
    x = x0_pt
    while x <= x1_pt:
        y = y0_pt
        while y <= y1_pt:
            sig.append(probe_color(png, int(x * s), int(y * s), int(6 * s), int(6 * s)))
            y += step_pt
        x += step_pt
    return sig


def _probe_diff(a, b):
    if not a or len(a) != len(b):
        return 0.0
    return sum(1 for x, y in zip(a, b) if x != y) / len(a)


def _fetch_image(src):
    """出站图片源归一：本机路径直接用；http(s) 先落盘（host 的 markdown 图是本机 HTTP 地址，
    Windows 版同语义）；file:// 去头。返回 (本地路径, 错误)。"""
    src = str(src or "").strip()
    if src.startswith("file://"):
        src = urllib.request.url2pathname(src[7:])
    if src.startswith(("http://", "https://")):
        try:
            local = os.path.join(STATE_DIR, "wx_out_img_%d.png" % int(time.time() * 1000))
            with urllib.request.urlopen(src, timeout=20) as r, open(local, "wb") as f:
                f.write(r.read())
            return local, ""
        except Exception as e:
            return "", repr(e)
    return src, ""


def send_image_via_ui(chat, src):
    with _UI_LOCK:
        prev_app = frontmost_app()   # 激活微信前记住用户前台：任何出口都归还
        try:
            return _send_image_via_ui(chat, src)
        finally:
            _归还焦点(prev_app)


def _arm_new_rows(chat, before_texts):
    """图片发送后的全量回声武装：把「发送后新出现的文本」标为已读（发送前基线差分）。
    图片气泡内嵌文字 OCR 不可预知且不在绿泡行带（图片像素不是绿色），绿带武装
    （_arm_screen_seen）罩不住——按基线差分补齐。基线前的旧文本不武装（不会误杀
    旧消息），代价是发送那几秒里同时进来的真人消息会被延迟到下轮（仍在屏上，不丢）。"""
    try:
        info = window_info()
        if not info:
            return
        png = os.path.join(STATE_DIR, "wx_arm2.png")
        if not capture_window(info.get("windowid", 0), png):
            return
        s = float(info.get("scale") or 2.0)
        top_px, bot_px = int(88 * s), int((int(info["h"]) - 140) * s)
        ckey = norm(chat)
        dq = seen_bubbles.setdefault(ckey, deque(maxlen=40))
        n = 0
        for r in ocr_png(png):
            y, x = int(r.get("y") or 0), int(r.get("x") or 0)
            t = norm(r.get("text"))
            if not t or not (top_px <= y < bot_px) or x < 624:
                continue
            if t in before_texts or t in dq:
                continue
            dq.append(t)
            n += 1
        if n:
            save_state()
            log("回声闸(基线差分)：已把 %d 条图片后新出现文本标为已读" % n)
    except Exception as e:
        log("⚠ 回声武装失败（不影响发送）：", repr(e))


def _send_image_via_ui(chat, src):
    """发一张本地/本机 HTTP 图片到目标会话。安全闸与 send_via_ui 同源：
    目标必须开着（不在就点侧栏打开）、前台必须是微信、粘贴必须落进输入框。"""
    path, err = _fetch_image(src)
    if err:
        return False, "图片下载失败：" + err
    if not os.path.isfile(path):
        return False, "图片不存在：%s" % path
    info = window_info()
    if not info:
        return False, "微信主窗口不存在"
    png = os.path.join(STATE_DIR, "wx_send0.png")
    title, _ = read_open_chat(info, png)
    if not title:
        # db 模式不再自动巡访会话，微信常处于「无打开会话」态（2026-12-11 实锤：3 连败丢回复）。
        # 点侧栏打开目标会话再发（窗口不可见时仍失败，如实上报）。
        info0 = window_info() or info
        if not (info0 and open_chat_by_click(chat, info0)):
            return False, "没有已打开的会话，且点侧栏未命中「%s」（请把微信窗口带到可见桌面）" % chat
        time.sleep(0.3)
        title, _ = read_open_chat(window_info() or info, os.path.join(STATE_DIR, "wx_send0.png"))
        if not title:
            return False, "点侧栏后仍读不到会话标题（目标：%s），拒绝盲发" % chat
    nc, nt = norm(chat), norm(title)
    if nc not in nt and nt not in nc:
        info0 = window_info()
        if not (info0 and open_chat_by_click(chat, info0)):
            return False, "目标会话「%s」未打开且点侧栏未命中（当前打开：「%s」）" % (chat, title)
        time.sleep(0.3)
        title2, _ = read_open_chat(window_info() or info, png)
        if not title2 or (nc not in norm(title2) and norm(title2) not in nc):
            return False, "点击打开「%s」后标题未确认（读到「%s」），拒绝盲发" % (chat, title2)

    prev_app = frontmost_app()
    run(["open", "-a", "WeChat"], timeout=15)
    time.sleep(0.8)
    front = frontmost_app()
    if not front or ("微信" not in front and "WeChat" not in front):
        return False, "无法把微信带到前台（当前前台：%s），拒绝盲发" % (front or "未知")

    info2 = window_info() or info
    s = float(info2.get("scale") or 2.0)
    w_pt, h_pt = int(info2["w"]), int(info2["h"])
    side = 312
    png0 = os.path.join(STATE_DIR, "wx_img0.png")
    if not capture_window(info2.get("windowid", 0), png0):
        return False, "发送前截窗失败"
    inp_grid = _region_probe(info2, png0, side + 30, h_pt - 130, w_pt - 40, h_pt - 40, 25)
    msg_grid = _region_probe(info2, png0, side + 30, 100, w_pt - 30, h_pt - 160, 30)
    # 发送前基线：消息区现有文本集合（发送后新出现的都按「自家图片内容」武装）
    s0 = float(info2.get("scale") or 2.0)
    before_texts = {norm(r.get("text")) for r in ocr_png(png0)
                    if norm(r.get("text")) and int(88 * s0) <= int(r.get("y") or 0) < int((h_pt - 140) * s0)
                    and int(r.get("x") or 0) >= 624}

    rc, _o, oerr = run(["osascript", "-e",
                        'set the clipboard to (read (POSIX file "%s") as «class PNGf»)' % path],
                       timeout=15)
    if rc != 0:
        return False, "图片写剪贴板失败：" + oerr.strip()[:80]
    muted_until[norm(chat)] = time.time() + 30   # 先武装防回环再回车；图片比文本多给 10s：
    sent_texts["[图片:%s]" % norm(path)] = time.time()   # 图片气泡内的文字没法预知（OCR 读的是图里内容），只能靠静默窗挡回声
    # 点击输入框中心钉住键盘焦点（激活≠输入焦点，2026-12-01 23:30 文本路径实锤）
    cx = float(info2["x"]) + (side + w_pt) / 2.0
    cy = float(info2["y"]) + h_pt - 90
    click_at(cx, cy)
    time.sleep(0.35)
    run(["osascript", "-e", 'tell application "System Events" to keystroke "v" using command down'],
        timeout=15)
    time.sleep(1.0)
    png1 = os.path.join(STATE_DIR, "wx_img1.png")
    if not capture_window(info2.get("windowid", 0), png1):
        return False, "粘贴后截窗失败"
    if _probe_diff(inp_grid, _region_probe(info2, png1, side + 30, h_pt - 130, w_pt - 40, h_pt - 40, 25)) < 0.05:
        # 重试一次：重新点输入框再贴（第一次焦点可能没稳住）
        time.sleep(0.5)
        click_at(cx, cy)
        time.sleep(0.35)
        run(["osascript", "-e", 'tell application "System Events" to keystroke "v" using command down'],
            timeout=15)
        time.sleep(1.0)
        if not capture_window(info2.get("windowid", 0), png1):
            return False, "粘贴后截窗失败"
        if _probe_diff(inp_grid, _region_probe(info2, png1, side + 30, h_pt - 130, w_pt - 40, h_pt - 40, 25)) < 0.05:
            # 放弃。不盲清场（错误焦点下 Cmd+A+Delete 可能删用户草稿），不发送。
            return False, "粘贴未落入输入框（重试一次仍失败，已放弃发送且未清场）"
    run(["osascript", "-e", 'tell application "System Events" to key code 36'], timeout=15)
    time.sleep(1.3)
    if prev_app and "微信" not in prev_app and "WeChat" not in prev_app:
        run(["open", "-a", prev_app], timeout=15)
    png2 = os.path.join(STATE_DIR, "wx_img2.png")
    if not capture_window(info2.get("windowid", 0), png2):
        _arm_new_rows(chat, before_texts)
        return True, "已发送（无法截窗复核）"
    d_msg = _probe_diff(msg_grid, _region_probe(info2, png2, side + 30, 100, w_pt - 30, h_pt - 160, 30))
    d_inp = _probe_diff(inp_grid, _region_probe(info2, png2, side + 30, h_pt - 130, w_pt - 40, h_pt - 40, 25))
    if d_msg >= 0.03 or d_inp >= 0.03:
        _arm_new_rows(chat, before_texts)
        return True, "已发送（像素复核：消息区变化 %.2f）" % d_msg
    time.sleep(1.5)   # 二次机会：等渲染稳定再核一轮
    png3 = os.path.join(STATE_DIR, "wx_img3.png")
    if capture_window(info2.get("windowid", 0), png3) and \
            _probe_diff(msg_grid, _region_probe(info2, png3, side + 30, 100, w_pt - 30, h_pt - 160, 30)) >= 0.03:
        _arm_new_rows(chat, before_texts)
        return True, "已发送（像素复核二查命中）"
    _arm_new_rows(chat, before_texts)   # 未确认也武装：图内容大概率已在屏上，宁可多挡
    return False, "发送未确认：消息区/输入区像素均未变化"


_HARNESS_PREFIX_TAGS = ("[ACP]", "[PUA", "[bili]", "[system]", "[SYSTEM]",
                        "[harness]", "[proxy]", "[mem")
_HARNESS_PREFIX_SYMBOLS = "❌📦✅🔍📌🛡💡⚠\ufe0f•>#*-"


def _is_harness_marker(line):
    """harness/代理注入的系统标记行（ACP 压缩提醒、PUA 面板、mem 提示等）
    不当中继到微信。2026-12-02 实锤：❌ [ACP] Compression FAILED…、
    📦 [ACP] Compressed m…→… 被当回复原文整段发进聊天窗。"""
    t = str(line or "").strip()
    if not t:
        return False
    while t and t[0] in _HARNESS_PREFIX_SYMBOLS:
        t = t[1:].lstrip()
    return t.startswith(_HARNESS_PREFIX_TAGS) or \
        t.startswith(("Compression FAILED", "Compressed m"))


_RECEIPT_TEXTS = {"收到，正在处理，稍等～"}


def _receipt_off():
    """预回复关闭判定：配置「收到回执」=false 即拦截（30s 缓存，host 缓存配置时桥侧兜底）。"""
    v = getattr(_receipt_off, "_cache", None)
    now = time.time()
    if v is None or now - v[1] >= 30:
        try:
            with open("/Users/leon/.dsh/wechat-bridge-detect.json", encoding="utf-8") as f:
                off = json.load(f).get("收到回执") is False
        except Exception:
            off = False
        _receipt_off._cache = (off, now)
        return off
    return v[0]


def _系统输入空闲秒():
    """系统级键鼠空闲秒数（合并会话态）。查询零打扰；Quartz 不可用返回 None（门闸放行）。"""
    try:
        import Quartz
        return Quartz.CGEventSourceSecondsSinceLastEventType(
            Quartz.kCGEventSourceStateCombinedSessionState, Quartz.kCGAnyInputEventType)
    except Exception:
        return None


def _门闸阈值秒():
    """空闲门闸阈值（秒）：读检测配置「空闲门闸秒」，默认 300（5 分钟）。
    12-20 W41 的 5 秒阈值被实弹否决——阅读/思考时零输入事件但人在，5 秒空闲照样抢窗。"""
    try:
        with open("/Users/leon/.dsh/wechat-bridge-detect.json", encoding="utf-8") as f:
            return float(json.load(f).get("空闲门闸秒") or 300)
    except Exception:
        return 300.0


def _队列最老等待秒():
    """重试队列中最老条目的已等待秒数；空队列返回 0。文件读失败返回 0（不打扰优先）。"""
    try:
        队列 = _load_pending()
        if not 队列:
            return 0
        now = time.time()
        return max(now - float(x.get("加入") or now) for x in 队列)
    except Exception:
        return 0


_放行一次 = False


def _门闸放行():
    """发送前门闸（12-20 W44 策略重构）。返回 (放行, 原因)。只允许两种自动发送：
    ①系统键鼠空闲 ≥ 阈值（配置「空闲门闸秒」，默认 5 分钟=用户真离开）；
    ②微信本来就在前台（发送零打扰）。
    其余一律延迟排队，侧边栏「立即发送」按钮=用户手点同意（host 下发放行位，用后即清）。"""
    global _放行一次
    if _放行一次:
        _放行一次 = False
        return True, "用户点了「立即发送」"
    front = frontmost_app()
    if front and ("微信" in front or "WeChat" in front):
        return True, "微信本来就在前台"
    空闲 = _系统输入空闲秒()
    if 空闲 is None:
        return True, "空闲不可知（Quartz 不可用），放行"
    阈值 = _门闸阈值秒()
    # 12-23 W68 梯度紧迫：300s 阈值在「白天持续使用电脑」场景永远等不到空闲，
    # 掌柜回复无限积压（12-23 15:02-15:09 三条全卡队列实锤）。底线保留：
    # 连续打字（空闲 <30s）绝不抢；积压老化后梯度放宽，确保最迟 1 小时内送达。
    最老等待 = _队列最老等待秒()
    if 最老等待 >= 3600:
        阈值 = min(阈值, 10)
    elif 最老等待 >= 1800:
        阈值 = min(阈值, 30)
    elif 最老等待 >= 600:
        阈值 = min(阈值, 90)
    if 空闲 >= 阈值:
        return True, "键鼠空闲 %.0f 秒 ≥ 阈值 %.0f 秒%s" % (
            空闲, 阈值, ("（积压 %.0f 分钟梯度放宽）" % (最老等待 / 60)) if 最老等待 else "（用户已离开）")
    return False, "键鼠空闲仅 %.0f 秒（阈值 %.0f%s），排队等" % (
        空闲, 阈值, "；积压 %.0f 分钟" % (最老等待 / 60) if 最老等待 else "")


def _send_attempt(chat, text, images):
    """单次发送尝试（文本→图片→DB 确认兜底），返回 (ok, 说)。
    重试队列与常规发送共用：草稿保护、焦点归还、DB 误判兜底全部同源。"""
    # 空闲门闸（12-20 W44 策略重构）：5 秒空闲挡不住「阅读/思考」态（零输入但人在）——
    # 现在只允许「用户真离开 ≥5 分钟」或「微信本来在前台」或「用户点立即发送」。
    # 查询零打扰；AX 免激活路线已实验排除（微信 4.2 AX 树只有菜单栏）。
    放行, 原因 = _门闸放行()
    if not 放行:
        return False, "空闲门闸延迟本轮（%s）" % 原因
    send_ts = time.time()
    ok, 说 = send_via_ui(chat, text) if text else (True, "")
    for p in images:
        if not ok:
            break
        ok_i, 说_i = send_image_via_ui(chat, p)
        ok, 说 = ok_i, ((说 + "｜" if 说 else "") + 说_i)
    if ok and images:
        说 = (说 + "｜" if 说 else "") + "+%d图" % len(images)
    if not ok and text and _dbd is not None and _detect_mode() == "db":
        time.sleep(4)   # 等自发消息落库
        try:
            if _dbd.confirm_self_text(text, send_ts):
                return True, ((说 + "｜DB确认送达") if 说 else "DB确认送达")
        except Exception:
            pass
    return ok, 说


def _drain_retry_queue(dry_send):
    """重试队列到点即试（5 分钟一档、连首败共 5 次），与常规发送同一条链。
    成败都 ack 给 host 记账；放弃或成功即出队。"""
    队列 = _load_pending()
    if not 队列:
        return
    now = time.time()
    剩, 变 = [], False
    for it in 队列:
        try:
            if now < float(it.get("next_ts") or 0):
                剩.append(it)
                continue
            chat = str(it.get("chat") or "").strip()
            text = str(it.get("text") or "")
            images = [str(p) for p in (it.get("images") or [])]
            tries = int(it.get("tries") or 0) + 1
            上限 = int(it.get("max_tries") or RETRY_MAX)   # 条目可自带放宽上限（如深夜待清草稿的补发给 12）
            # W70 库对账实锤（12-23）：「未确认」类重试每次都先执行了发送（OCR 验证误判），
            # 15:21-18:04 同一消息库内落 9 次（lid219-224/226/228/230）——放弃判断必须在
            # 发送之前：≥3 次直接出队，不再碰微信 UI。
            _已试 = int(it.get("tries") or 0)
            _上错 = str(it.get("末错") or it.get("首错") or "")
            if _已试 >= 3 and ("未确认" in _上错 or "未检测到" in _上错):
                log("✗(重试放弃·发送前拦截) → %s：%s —— 未确认类已试 %d 次（每次实际执行发送，OCR 误判），不再重发"
                    % (chat, text[:30], _已试))
                http_json("/dsh-wechat-bridge/outbox/ack",
                          {"ok": True, "chat": chat, "说": "未确认类 %d 次后发送前拦截（防重复轰炸）" % _已试})
                变 = True
                continue
            if dry_send:
                log("[dry-send] 重试队列(第 %d 次) → %s：%s" % (tries, chat, text[:30]))
                变 = True   # dry 只演练：出队不入回
                continue
            ok, 说 = _send_attempt(chat, text, images)
            if ok:
                log("✓(重试第 %d 次) → %s：%s" % (tries, chat, text[:30]))
                sent_echo[(chat, norm(text))] = time.time()
                sent_texts[norm(text)] = time.time()
                muted_until[norm(chat)] = time.time() + 15
                save_state()
                http_json("/dsh-wechat-bridge/outbox/ack",
                          {"ok": True, "chat": chat, "说": "重试队列第 %d 次补投成功" % tries})
                变 = True   # 成功出队
            elif tries >= 上限:
                log("✗(重试放弃) → %s：%s —— 已试 %d 次，末错：%s" % (chat, text[:30], tries, str(说)[:60]))
                http_json("/dsh-wechat-bridge/outbox/ack",
                          {"ok": False, "chat": chat, "说": "重试队列 %d 次均失败：%s" % (tries, str(说)[:60])})
                变 = True   # 放弃出队
            else:
                it["tries"], it["末错"] = tries, str(说)[:80]
                # 12-23 W69：OCR 验证失败 ≠ 发送失败——消息很可能已实际发出（梯度模式频繁
                # 重试放大了误判，主人实锤重复收到）。「未确认」类失败最多重试 3 次（而非 60），
                # 3 次后出队不再重试，防重复轰炸；其他失败（门闸延迟等）维持原节奏。
                if "未确认" in str(说) or "未检测到" in str(说):
                    if tries >= 3:
                        log("✗(重试放弃) → %s：%s —— OCR 验证失败已试 %d 次，极大概率已送达不再重试防重复"
                            % (chat, text[:30], tries))
                        http_json("/dsh-wechat-bridge/outbox/ack",
                                  {"ok": True, "chat": chat, "说": "OCR 验证失败 %d 次后放弃重试（极大概率已送达）" % tries})
                        变 = True
                        continue
                    it["next_ts"] = now + RETRY_INTERVAL_SEC
                    log("↻(重试第 %d/3 次未确认) → %s：%s → %d 秒后再试（可能已发出不再重发）"
                        % (tries, chat, text[:30], RETRY_INTERVAL_SEC))
                    变 = True
                # 草稿保护拒发 = 用户输入框有自己的内容：自动拉长到 30 分钟档（深夜循环激活打扰大）；
                # 其余失败维持 60s 快档（网络/窗口类瞬时故障尽快补投）
                else:
                    间隔 = 1800 if "草稿" in str(说) else RETRY_INTERVAL_SEC
                    it["next_ts"] = now + 间隔
                    log("↻(重试第 %d/%d 次失败) → %s：%s → %d 分钟后再试"
                        % (tries, 上限, chat, str(说)[:36], 间隔 // 60))
                剩.append(it)
                变 = True
        except Exception as _e:
            # 12-23 W70：单条毒丸不卡队列不杀线程——15:37 那次「未确认≥3 次」分支的 log
            # 参数 TypeError（%d 收到中文 text）在 drain 裸奔下把出站线程打死且零日志，
            # 主人 6.5 小时收不到任何回复。兜底：保底 60 秒后再试，条目留在队列。
            log("重试队列单条处理出错（保底 60 秒后再试）：", repr(_e))
            it["next_ts"] = now + RETRY_INTERVAL_SEC
            剩.append(it)
            变 = True
    if 变:
        _save_pending(剩)


def outbox_loop(dry_send):
    log("出站轮询已启动（每 %.0f 秒）" % OUTBOX_POLL_SEC)
    while True:
        time.sleep(OUTBOX_POLL_SEC)
        try:
            _drain_retry_queue(dry_send)
        except Exception as _e:
            # 12-23 W70：drain 此前裸奔在 try 外——任何一次尝试抛异常即整条出站
            # 线程无声死亡（15:37 实锤 6.5 小时零发送）。兜底：记录并继续。
            log("出站队列清理出错（线程存活继续）：", repr(_e))
        try:
            r = http_json("/dsh-wechat-bridge/outbox",
                          extra_headers={"x-pending": str(len(_load_pending()))})
            if isinstance(r, dict) and r.get("放行"):
                globals()["_放行一次"] = True   # host 下发「立即发送」：下一轮跳过门闸
                队列 = _load_pending()
                for it in 队列:
                    it["next_ts"] = 0   # 放行即到点：按钮承诺 1-2 秒内尝试，不再等 60s
                _save_pending(队列)
            if not r.get("ok"):
                continue
            for item in r.get("消息") or []:
                chat = str(item.get("chat") or "").strip()
                text = str(item.get("text") or "").strip()
                images = [str(p).strip() for p in (item.get("images") or []) if str(p).strip()]
                # 2026-12-02 实锤：harness 标记行被 host 当回复排进队列。桥侧最后一道闸：
                # 整行剔除；剔完为空且无图则照常 ack 不发送（防 host 重试轰炸）
                if text:
                    _raw = text.split("\n")
                    _kept = [ln for ln in _raw if not _is_harness_marker(ln)]
                    if len(_kept) != len(_raw):
                        log("🛡 拦截 %d/%d 行系统标记文本（不当回复发进微信）"
                            % (len(_raw) - len(_kept), len(_raw)))
                    text = "\n".join(_kept).strip()
                    if not text and not images:
                        http_json("/dsh-wechat-bridge/outbox/ack",
                                  {"ok": True, "chat": chat, "说": "已拦截系统标记行，未发送"})
                        continue
                    # 预回复闸（12-09 用户裁决关闭）：host「即时回执」有配置缓存延迟时桥侧兜底丢弃
                    if text in _RECEIPT_TEXTS and not images and _receipt_off():
                        http_json("/dsh-wechat-bridge/outbox/ack",
                                  {"ok": True, "chat": chat, "说": "预回复已按配置关闭，桥侧拦截"})
                        log("🛡 拦截预回复固定话术（收到回执=false）")
                        continue
                # 外网 markdown 图兜底摘取（对齐 win:1329-1338）：host 只摘本机图，
                # 外网图留在正文会以整串链接文字发出（复用终审遗漏清单 #6）
                if text:
                    extra = []
                    def _grab(mo):
                        extra.append(mo.group(2) if mo.group(2) else mo.group(1))
                        return " "
                    text = re.sub(r'!\[[^\]]*\]\((https?://[^)\s]+)\)|(https?://[^\s\)]+\.(?:png|jpe?g|gif|webp)(?:\?[^\s\)]*)?)',
                                  _grab, text, flags=re.I)
                    for u in extra:
                        lp, _e = _fetch_image(u)
                        if lp:
                            images.append(lp)
                    text = text.strip()
                if not chat or (not text and not images):
                    continue
                if dry_send:
                    res = {"ok": True, "说": "[dry] " + (text[:40] or "+%d图" % len(images))}
                    log("[dry-send] → %s：%s" % (chat, res["说"]))
                else:
                    ok, 说 = _send_attempt(chat, text, images)
                    if ok:
                        res = {"ok": True, "说": 说}
                        log("✓ → %s：%s%s" % (chat, text[:40],
                                              (" +%d图" % len(images)) if images else ""))
                    else:
                        # ✗ 不再等于丢弃：进重试队列（5 分钟一档、连首败共 5 次），
                        # 队列发送走同一条 send_via_ui 链，草稿保护/焦点归还天然生效。
                        队列 = _load_pending()
                        队列.append({"chat": chat, "text": text, "images": images,
                                     "tries": 1, "next_ts": time.time() + RETRY_INTERVAL_SEC,
                                     "加入": time.time(), "首错": str(说)[:80]})
                        _save_pending(队列)
                        res = {"ok": False, "说": 说}
                        log("✗ → %s：%s —— 进重试队列（%d 分钟后第 2 次尝试，共 %d 次上限，队列 %d 条）"
                            % (chat, str(说)[:40], RETRY_INTERVAL_SEC // 60, RETRY_MAX, len(队列)))
                if res["ok"]:
                    if text:
                        sent_echo[(chat, norm(text))] = time.time()
                        sent_texts[norm(text)] = time.time()
                    muted_until[norm(chat)] = time.time() + 15
                    # 全局回显键：标题 OCR 变体（「李健主号」/「李健 主号」）互换也能拦住
                    save_state()   # 立刻持久化回显键：重启窗口内也不丢（防重启后回声重推）
                http_json("/dsh-wechat-bridge/outbox/ack", {
                    "ok": bool(res["ok"]),
                    "chat": chat,
                    "说": res.get("说", ""),
                })
        except Exception as e:
            log("出站轮询出错：", repr(e))


# ---------------- 采集主循环 ----------------
# （scan_sidebar 已并入 receive_once 的全窗 OCR 单次切片，避免二次识别）

def _arm_screen_seen(chat):
    """发送成功后的回声武装：按颜色找出「绿色气泡」的行带，把这些行带里的 OCR 文本标为已读。
    图片气泡内嵌文字 OCR 不可预知，sent_texts 拦不住（2026-12-01 实锤：图里数字串被当来报）。
    几何区分 in/out 在微信 4.2 浅色模式下不可靠（满宽绿泡文本起点与来报同为 ~765px，
    2026-12-01 截图实锤），但绿色分得死：探针列 900-1290px 任一命中绿 = 自家气泡行带；
    来报灰白泡永远探不到绿，不会错杀静默窗内进来的真消息。"""
    try:
        info = window_info()
        if not info:
            return
        png = os.path.join(STATE_DIR, "wx_arm.png")
        if not capture_window(info.get("windowid", 0), png):
            return
        s = float(info.get("scale") or 2.0)
        h_pt = int(info["h"])
        top_px, bot_px = int(88 * s), int((h_pt - 140) * s)
        rows = [r for r in ocr_png(png)
                if top_px <= int(r.get("y") or 0) < bot_px and int(r.get("x") or 0) >= 624]
        if not rows:
            return
        green_band = {}
        for r in rows:   # 每条 OCR 行的行带在 5 个探针列上取色，任一列绿 = 自家泡
            y, h = int(r.get("y") or 0), int(r.get("h") or 0)
            key = y // 20
            green = False
            for gx in (900, 1000, 1100, 1200, 1290):
                rgb = probe_color(png, gx, max(0, y + h // 2 - 6), 12, 12)
                if rgb and is_wechat_green(rgb):
                    green = True
                    break
            green_band[key] = green_band.get(key, False) or green
        ckey = norm(chat)
        dq = seen_bubbles.setdefault(ckey, deque(maxlen=40))
        n = 0
        for r in rows:
            t = norm(r.get("text"))
            if t and green_band.get(int(r.get("y") or 0) // 20) and t not in dq:
                dq.append(t)
                n += 1
        if n:
            save_state()
            log("回声闸：已把 %d 条绿泡行带文本标为已读" % n)
    except Exception as e:
        log("⚠ 回声武装失败（不影响发送）：", repr(e))


def slice_rows(rows, x0, y0, x1, y1):
    """全窗 OCR 行按 px 区域切片（左闭右开），坐标平移为区域相对。"""
    out = []
    for r in rows:
        x, y = r.get("x", 0), r.get("y", 0)
        if x0 <= x < x1 and y0 <= y < y1:
            out.append({**r, "x": x - x0, "y": y - y0})
    return out


def read_open_chat(info, png, rows=None, sidebar_y=None):
    """读取「当前已打开会话」——单次全窗 OCR + 坐标切片。
    坑（2026-11-27 实测）：wx_ocr 内部紧裁剪会显著降精度（标题错字「李健主号→子健エ子」、
    单字气泡丢失），全窗 OCR 全部读对且仅 ~0.25s —— 禁用一切内部裁剪。
    会话名优先用侧栏绿底颜色探针（确定性），OCR 标题兜底（滤时间戳行）。
    返回 (会话名或 None, [(方向, 文本)])。"""
    s = float(info.get("scale") or 2.0)
    w_px, h_px = int(info["w"] * s), int(info["h"] * s)
    side_px = int(312 * s)
    if rows is None:
        if not capture_window(info.get("windowid", 0), png):
            return None, []
        rows = ocr_png(png)
    if sidebar_y is None:
        parse_sidebar(slice_rows(rows, 0, 0, side_px, h_px), side_px)  # 填充 _sidebar_y
        sidebar_y = dict(_sidebar_y)
    name = selected_chat(png, sidebar_y)
    # 标题兜底：标题带 y < 50pt，滤掉时间戳行
    parts = [(r.get("text") or "").strip()
             for r in slice_rows(rows, side_px, 0, w_px, int(50 * s))]
    parts = [t for t in parts if t and not TIME_RE.match(t)]
    title = "".join(parts).strip()
    # 消息区：88pt ~ (h-140)pt；方向用颜色探针。
    # 坑（2026-11-28 实测）：输入框是固定高约 130pt 的部件，粘贴文字顶在 ~h-131pt——
    # 旧边界 h-95 会把输入框首行漏进消息区（自己刚贴的文字被当成别人消息推走），
    # 又把输入校验的切片起点压到文字下方（校验恒失败、误清场）。
    top_px = int(88 * s)
    bot_px = max(top_px + 1, int((int(info["h"]) - 140) * s))
    msg = slice_rows(rows, side_px, top_px, w_px, bot_px)
    bubbles = parse_bubbles(msg, w_px - side_px, png, side_px, top_px)
    return (name or title or None), bubbles


# ---------------- 群聊语义：类型 / 点名 / 频率 / 日记 / 上下文 ----------------

def is_group_chat(chat, bubbles=None):
    """群聊判据（Mac 版，纯屏幕证据，零配置）：
    ①标题带成员数（群里标题是「群名（N）」，私聊没有）；
    ②消息区出现了漂浮昵称行（parse_bubbles 的 sender）——群聊才有人名标签。
    另兼容设置页「活跃群」名单（老宿主有此键时也算群）。
    OCR 拿不到 @chatroom 底层 id，这两条是可靠的替代信号。"""
    if re.search(r"[（(]\d+[)）]\s*$", str(chat or "")):
        return True
    # 文件传输助手是自己的记事本聊天，永远是私聊——昵称行启发式会被残影/界面文字骗到
    # （2026-12-02 实锤：图片残影行被当昵称行 → 误判群 → 回复被套「未点名」提示+吃频率闸）
    if norm(chat) == norm("文件传输助手"):
        return False
    if bubbles and any(s for _sd, _t, s in bubbles if s):
        return True
    nk = norm(chat)
    return any(norm(g) == nk for g in CFG.get("活跃群") or [])


def group_rate_ok(chat):
    """群频率闸（对齐 Windows 版）：回复间隔秒 + 每小时上限。只拦普通群友的闲聊，
    点名 / 主人说话不走这里（调用方保证）。"""
    gap = CFG.get("群回复间隔秒") or 0
    per_hour = CFG.get("群每小时上限") or 0
    if not gap and not per_hour:
        return True
    now = time.time()
    hits = [t for t in chat_hits.get(chat, []) if now - t < 3600]
    if gap and hits and now - hits[-1] < gap:
        log("群频率：%s 刚回过，%.0f 秒内不再接" % (chat, gap))
        return False
    if per_hour and len(hits) >= per_hour:
        log("群频率：%s 这一小时已经接了 %d 次，够了" % (chat, len(hits)))
        return False
    hits.append(now)
    chat_hits[chat] = hits
    return True


def diary_path(chat):
    base = CFG.get("日记目录") or os.path.join(os.path.expanduser("~"), ".dsh", "wechat-diary")
    day = time.strftime("%Y-%m-%d")
    safe = re.sub(r'[\\/:*?"<>|\s]+', "_", chat).strip("_")[:60] or "群"
    return os.path.join(base, day, safe + ".md")


def diary_append(chat, ts, who, content):
    """群聊记忆：不管点没点名都记（对齐 Windows 版），按天一个文件。"""
    p = diary_path(chat)
    try:
        os.makedirs(os.path.dirname(p), exist_ok=True)
        new = not os.path.exists(p)
        with open(p, "a", encoding="utf-8") as f:
            if new:
                f.write("# %s · %s\n\n" % (chat, time.strftime("%Y-%m-%d")))
            t = time.strftime("%H:%M", time.localtime(ts or time.time()))
            f.write("- %s %s：%s\n" % (t, who or "某人", content))
    except Exception as e:
        log("写日记失败：", repr(e))


def group_context(ckey, limit):
    """那群最近在聊什么：取最近读到的消息原文拼成一段给模型看（对齐 Windows 版语义）。"""
    if limit <= 0:
        return ""
    items = list(recent_texts.get(ckey) or [])[:-1][-limit:]   # 最后一条就是当前这句
    if not items:
        return ""
    lines = ["（群上下文，最近 %d 条）" % len(items)]
    lines += ["- " + str(t).replace("\n", " ")[:120] for t in items]
    return "\n".join(lines) + "\n"


def at_me_in(text):
    """点名判据：@别名 / ＠别名 / @所有人。别名 = --aliases + 设置页「主人」。"""
    names = [a for a in ALIASES if a] + ["所有人", "全体成员"]
    return any(("@" + a) in text or ("＠" + a) in text for a in names)


def deliver(title, text, sender, gate=True, is_group=None, image_path=None):
    """按会话类型补齐群语义后推送（chatType / atMe / 群上下文 / 群频率 / 主人 / 屏蔽）。
    gate=False 用于停机漏收补推：补的是已经发生的事实，不被频率闸吞掉（屏蔽仍拦）。
    对齐 Windows 版：①屏蔽名单在消息级拦（is_blocked 同语义）；②群里主人说话算点名，
    不走频率闸（windows L2135 is_master → at_me）。"""
    if str(title or "") in (CFG.get("屏蔽") or []):
        log("屏蔽名单：「%s」不推送、不进对话" % title)
        return False
    if is_group is None:
        is_group = is_group_chat(title)
    at_me = False
    if is_group:
        sender_nk = norm(sender or "")
        at_me = at_me_in(text) or bool(sender_nk) and (
            sender_nk in {norm(x) for x in (CFG.get("主人") or [])}
            or sender_nk in {norm(a) for a in ALIASES})
        if not at_me and gate and not group_rate_ok(title):
            return False
        text = group_context(norm(title), int(CFG.get("群上下文条数") or 0)) + (
            "（这条点名了你，必须回。）" if at_me else
            "（这条没点名你：想回就回；不想回就只回两个字 [不回]，别发别的。）") + text
    return push_message(title, text, sender, is_group, at_me, image_path=image_path)


def push_message(chat, text, sender="", is_group=False, at_me=False, image_path=None):
    if PUSH_OFF:
        log("（rotate-test 不推送）%s ｜ %s" % (chat, text[:30]))
        return False
    now = time.time()
    k = norm(chat)
    if now - last_push.get(k, 0) < 5:
        return False
    last_push[k] = now
    r = http_json("/dsh-wechat-bridge/receive", {
        "text": text,
        "chat": chat,
        "chatId": "",
        "chatType": "group" if is_group else "private",
        "sender": (sender or ("群里的人" if is_group else chat)),
        "senderId": "",
        "atMe": at_me if is_group else True,
        # 入站图片走 Windows 版同契约：本地路径数组 + 类型，host 端看图链路零改动接住
        "图片": [image_path] if image_path else [],
        "图片类型": "图片" if image_path else "",
    })
    log("→ DSH：%s ｜ %s ｜ from %s%s" % (
        chat, text[:40].replace("\n", " "), sender or chat,
        ("（群·%s）" % ("点名" if at_me else "未点名")) if is_group else ""))
    # 12-15 实锤：推送结果此前不校验（死端口也记「已推送」，lid124 静默丢失）。
    # /receive 契约={ok,说}（host.js 转入消息），失败如实返回 False → _db_deliver 重试接管。
    if not (isinstance(r, dict) and r.get("ok")):
        log("✗ 推送失败 %s ｜ %s" % (
            str(chat)[:12], (r.get("说") if isinstance(r, dict) else repr(r))[:80]))
        return False
    return True


# ---------------- 多会话时间切片（侧栏点击原语） ----------------

def sidebar_tops(info, png):
    """侧栏会话名行：全窗 OCR 一次 + 区域切片 + 聚类顶行。返回 (rows, tops)，失败 rows=None。"""
    if not capture_window(info.get("windowid", 0), png):
        return None, []
    s = float(info.get("scale") or 2.0)
    rows = ocr_png(png)
    side_px, h_px = int(312 * s), int(info["h"] * s)
    rs = [r for r in slice_rows(rows, 0, 0, side_px, h_px)
          if str(r.get("text") or "").strip() and int(r.get("x") or 0) < 500
          and 110 < int(r.get("y") or 0) < h_px - 200]
    rs.sort(key=lambda r: r["y"])
    tops = []
    for r in rs:  # y 间隔 >60px 视为新会话簇，簇顶行 = 会话名（与 parse_sidebar 同阈值）
        if tops and r["y"] - tops[-1]["y"] <= 60:
            continue
        tops.append(r)
    return rows, tops


def open_chat_by_click(target, info):
    with _UI_LOCK:   # 点击序列必须独占 UI：调度/发送/自动开窗共用这一把锁
        return _open_chat_by_click(target, info)


def _open_chat_by_click(target, info):
    """点侧栏行打开会话（合成点击，屏幕点坐标=窗口原点+像素/scale）。OCR 标题校验，失败重试一次。"""
    tnorm = norm(target)
    for _attempt in (1, 2):
        rows, tops = sidebar_tops(info, os.path.join(STATE_DIR, "wx_nav.png"))
        if rows is None:
            time.sleep(0.5)
            continue
        cand = [r for r in tops if len(norm(r.get("text"))) >= 2]
        # 精确匹配优先、startswith 兜底：防「李健」误中「李健主号」（搜一搜防毒教训：绝不盲点）
        row = next((r for r in cand if norm(r.get("text")) == tnorm), None) \
            or next((r for r in cand if norm(r.get("text")).startswith(tnorm)), None)
        if row is None:
            return False
        run(["osascript", "-e", 'tell application "WeChat" to activate'])
        time.sleep(0.25)
        s = float(info.get("scale") or 2.0)
        x_pt = float(info["x"]) + 150 / s
        y_pt = float(info["y"]) + (row["y"] + row["h"] / 2) / s
        if not click_at(x_pt, y_pt):
            log("↔ 无可用点击原语（缺 pyobjc 且 wx_click 不在），跳过切换")
            return False
        time.sleep(0.9)
        png2 = os.path.join(STATE_DIR, "wx_nav2.png")
        if capture_window(info.get("windowid", 0), png2):
            name2, _b = read_open_chat(info, png2, rows=ocr_png(png2), sidebar_y=dict(_sidebar_y))
            if name2 and norm(name2).startswith(tnorm):
                return True
    log("↔ 点击切换「%s」未确认（重试后放弃）" % target)
    return False


def pick_visit_candidates():
    """多会话访问候选：侧栏预览有变化 ∩ 设置页「绑定」名单 ∩ 非静默，最多 2 个。"""
    try:
        with open(CONFIG_FILE, encoding="utf-8") as f:
            cfg = json.load(f)
        bound = {norm(str(x.get("聊天") or "")) for x in (cfg.get("绑定") or []) if isinstance(x, dict)}
    except Exception:
        bound = set()
    bound.discard("")
    if not bound or not last_sidebar:
        return []
    now = time.time()
    out = []
    for name, preview in last_sidebar.items():
        nk = norm(name)
        if not nk or nk not in bound or name in CFG["屏蔽"]:
            continue
        if now < muted_until.get(nk, 0) or visit_snap.get(nk) == preview:
            continue
        out.append(name)
    return out[:2]


def visit_cycle(cands):
    """时间切片：逐个点开候选 → 立即采集（走既有切换铺底/推送闸门）→ 切回原会话。"""
    origin = last_open_title
    done = 0
    log("↔ 多会话轮询：访问 %s" % "、".join(cands))
    for name in cands:
        info = window_info()
        if not info:
            break
        with _UI_LOCK:   # 点开→采集必须原子：出站线程中途插进来会把屏幕切走，消息张冠李戴
            if open_chat_by_click(name, info):
                time.sleep(0.5)
                try:
                    receive_once()
                except Exception as e:
                    log("访问「%s」采集出错：", name, repr(e))
                done += 1
                time.sleep(0.8)
        visit_snap[norm(name)] = last_sidebar.get(name, "")
    if origin and last_open_title != origin:
        info = window_info()
        with _UI_LOCK:
            if info and open_chat_by_click(origin, info):
                time.sleep(0.5)
                try:
                    receive_once()
                except Exception:
                    pass
    for name, preview in last_sidebar.items():
        visit_snap[norm(name)] = preview
    return done


def _maybe_inbound_image(title, info, png, is_group, rows):
    """入站图片/表情包：气泡没有 OCR 文字（OCR 只认文字），但像素上是一大块非背景内容。
    在「全部文字行以下」的区域跑一次网格取色（wx_pixel grid，单进程调用），
    命中大块内容就用 sips 裁剪落盘，按 Windows 版契约推送：图片=[本地路径]、
    正文占位「（发来一张图片）」→ host 看图链路（描述图片们）零改动接住。"""
    try:
        s = float(info.get("scale") or 2.0)
        ckey = norm(title)
        now_ms = int(time.time() * 1000)
        w_px = int(info["w"] * s)
        top_px = int(88 * s)
        bot_limit = int((int(info["h"]) - 145) * s)
        msg_rows = [r for r in rows
                    if int(r.get("x") or 0) >= 624 and top_px <= int(r.get("y") or 0) < bot_limit]
        text_bot = max([int(r["y"]) + int(r.get("h") or 0) for r in msg_rows], default=top_px)
        y0 = min(text_bot + 6, bot_limit - 120)
        if bot_limit - y0 < 120:
            return
        rc, out, _e = run([os.path.join(TOOL_DIR, "wx_pixel"), png, "grid",
                           "624", str(y0), str(w_px - 20), str(bot_limit), "32"], timeout=30)
        pts = []
        green_pts = 0
        if rc == 0:
            # 背景色取右边距实测值（浅色图里的浅灰不再是「背景」，2026-12-02 实锤修正）
            mr, mg, mb = probe_color(png, w_px - 16, y0 + 40, 10, 10) or (245, 245, 245)
            for line in (out or "").splitlines():
                try:
                    xy, rgb = line.split(":")
                    x, y = xy.split(",")
                    rr, gg, bb = (int(v) for v in rgb.split(","))
                    if abs(rr - mr) > 16 or abs(gg - mg) > 16 or abs(bb - mb) > 16:
                        pts.append((int(x), int(y)))
                        if is_wechat_green((rr, gg, bb)):
                            green_pts += 1
                except Exception:
                    continue
        # 2026-12-02 循环实锤修正：自家绿泡贴着输入框长出来，整块落进「文字行以下」
        # 扫描带被裁走当来报（浅色 176,240,167 / 深色 106,206,146 都过 is_wechat_green，
        # 色值标定没失效，是这条路径压根没查色）→ 识图把自家文本当「对方说…」→
        # AI 回自己 → 连环循环。两道模式无关的确定性否决：
        # ① 网格点过半是泡绿 = 自家气泡块（真图片不会以微信泡绿为主色）
        if pts and green_pts >= max(12, len(pts) // 2):
            if now_ms - _green_veto_log.get(ckey, 0) > 60000:
                _green_veto_log[ckey] = now_ms
                log("↷ 图片扫描带 %d 点里 %d 点是泡绿：自家气泡，不当来报" % (len(pts), green_pts))
            return
        if len(pts) < 18:
            return
        xs = [a for a, _ in pts]
        ys = [b for _, b in pts]
        bx0, bx1, by0, by1 = min(xs), max(xs), min(ys), max(ys)
        # （否决②右贴边曾试装后拆除：wx_now.png 实测侧栏内容 bx1=1392 恒过右距线，
        #   会把一切真来报图片永久拦截——2026-12-02 蓝军实测否决）
        if (bx1 - bx0) < 200 or (by1 - by0) < 90:
            return
        sig = "%d|%d|%d|%d|%d" % (bx0, by0, bx1 - bx0, by1 - by0, len(pts))
        dq = img_sigs.setdefault(ckey, deque(maxlen=8))
        if sig in dq or now_ms - img_last_push.get(ckey, 0) < 45000:
            return   # 签名去重 + 45 秒冷却：AI 回复气泡一出现 bbox 就变，不冷却会连环误触发
        dq.append(sig)
        img_last_push[ckey] = now_ms
        out_dir = os.path.expanduser("~/.dsh/wechat-inbound/images")
        os.makedirs(out_dir, exist_ok=True)
        img_out = os.path.join(out_dir, "inbound_%d.png" % int(time.time() * 1000))
        rc2, _o2, err = run(["/usr/bin/sips", "-c", str(by1 - by0 + 24), str(bx1 - bx0 + 24),
                             "--cropOffset", str(max(0, by0 - 12)), str(max(0, bx0 - 12)),
                             png, "--out", img_out], timeout=30)
        if rc2 != 0 or not os.path.isfile(img_out) or os.path.getsize(img_out) < 5000:
            log("⚠ 图片气泡裁剪失败：", (err or "").strip()[:80])
            return
        log("↙ 发现图片/表情包气泡，已裁剪待识图：%s（%dx%dpx）" % (img_out, bx1 - bx0, by1 - by0))
        deliver(title, "（发来一张图片）", "", gate=True, is_group=is_group, image_path=img_out)
    except Exception as e:
        log("⚠ 入站图片处理失败：", repr(e))


def receive_once(debug=False):
    """跑一轮采集。返回本轮处理的会话数。"""
    global _miss_streak, _last_reopen
    receive_once._panel_warned = getattr(receive_once, "_panel_warned", False)
    info = window_info()
    if not info:
        _miss_streak += 1
        # 自愈：窗口连续 15 轮不在（约 45s，多半是主窗口被关了），尝试 reopen（限频 60s）
        if _miss_streak >= 15 and time.time() - _last_reopen > 60:
            log("窗口连续 %d 轮不在，尝试 reopen 微信主窗口" % _miss_streak)
            reopen_wechat()
            _last_reopen = time.time()
            _miss_streak = 0
        return 0
    _miss_streak = 0
    # 坑（2026-11-27 实测）：搜索面板卡在打开态时窗口宽 1174pt，Esc/Cmd+W 都关不掉，
    # 此时标题/消息区裁剪会读到面板内容 —— 直接跳过本轮并提示人工关闭
    if int(info.get("w") or 0) >= 1000:
        if not receive_once._panel_warned:
            log("⚠ 微信搜索面板处于打开状态（窗口 %spt），请按 Esc 或点 ✕ 关闭后自动恢复"
                % info.get("w"))
            receive_once._panel_warned = True
        return 0
    receive_once._panel_warned = False
    png = os.path.join(STATE_DIR, "wx_now.png")
    if not capture_window(info.get("windowid", 0), png):
        # 坑（2026-11-28 实测）：windowid 会过期（窗口重建/切 Space 后句柄失效），
        # 先重查窗口拿新 id 再试一次；同 id 失败多半是瞬时抖动，下一轮自然重试
        info2 = window_info()
        if info2 and info2.get("windowid") != info.get("windowid"):
            info = info2
            if not capture_window(info.get("windowid", 0), png):
                log("⚠ 截窗失败（换新 windowid=%s 仍失败）" % info.get("windowid"))
                return 0
        else:
            log("⚠ 截窗失败（windowid=%s，下一轮自动重试）" % info.get("windowid"))
            return 0
    s = float(info.get("scale") or 2.0)
    side_px, h_px = int(312 * s), int(info["h"] * s)
    rows = ocr_png(png)
    cur = parse_sidebar(slice_rows(rows, 0, 0, side_px, h_px), side_px)
    title, bubbles = read_open_chat(info, png, rows=rows, sidebar_y=dict(_sidebar_y))
    if debug:
        print(json.dumps({"sidebar": cur, "open_chat": title, "bubbles": bubbles},
                         ensure_ascii=False, indent=2))
        return 0

    global sidebar_snap, last_open_title, last_sidebar
    last_sidebar = dict(cur)
    now = time.time()
    processed = 0

    # 核心：只采集「当前打开会话」的新消息（永不搜索开会话）
    if title:
        # 坑（2026-11-28 实测）：同一会话标题会被 OCR 成「李健主号」/「李健 主号」两种变体，
        # 按原样当钥匙会把 seen/静默/回显全部劈成两份 → 切换判定抖动 + 自己的回声被当新消息
        # （自检时 AI 回复被标题变体判定为「切会话→停机漏收」实锤推回 DSH）。统一用归一键。
        ckey = norm(title)
        incoming_all = [t for side, t, s in bubbles if side == "in"]
        # 输入框残文回声闸：粘贴失败留下的草稿会让输入框向上生长，文字渗进消息区裁剪带，
        # 被当成「对方发来的消息」推给 AI（2026-12-02 14:16:47 实锤：天气回复残文被推回，
        # AI 还一本正经回了「你把我前半段弹回来了」）。已知残文模糊匹配的直接剔除。
        _lp = last_pasted.get(ckey, "")
        if _lp:
            _echo = []
            for _t in incoming_all:
                _nt = norm(_t)
                if not _nt:
                    continue
                if _nt in _lp or _lp in _nt:
                    _echo.append(_t)
                    continue
                _hits = _wins = 0
                _n = len(_nt)
                if _n >= 8:
                    _step = max(1, (_n - 8) // 8)
                    for _i in range(0, _n - 8, _step):
                        _wins += 1
                        if _nt[_i:_i + 8] in _lp:
                            _hits += 1
                if _wins > 0 and _hits >= max(2, _wins // 2):
                    _echo.append(_t)
            if _echo:
                log("⃷ 跳过 %d 条输入框残文回声（不当来报）" % len(_echo))
                incoming_all = [t for t in incoming_all if t not in _echo]
        incoming = incoming_all
        sender_of = {norm(t): s for side, t, s in bubbles if s}   # 正文→sender 映射
        seen = seen_bubbles.setdefault(ckey, deque(maxlen=40))
        is_group = is_group_chat(title, bubbles)
        newly = [t for t in incoming if norm(t) not in seen]
        if newly:
            ring = recent_texts.setdefault(ckey, deque(maxlen=20))
            for t in newly:   # 群上下文原料 + 群日记：只在「新读到的」上记，避免每轮重复
                if not ring or ring[-1] != t:
                    ring.append(t)
            if is_group and CFG.get("日记") and title not in (CFG.get("屏蔽") or []):
                for t in newly:
                    diary_append(title, time.time(), sender_of.get(norm(t), ""), t)
        if ckey != last_open_title:
            # 刚切到这个会话：铺底防回环。
            # 坑（2026-11-28 实测）：停机期间到达的消息不在持久指纹里，整体铺底会把
            # 它们当历史吞掉（用户 3 条消息实锤被吞、桥无回复）。改为：持久指纹里
            # 已有的照旧吞（历史回放），没有的视为停机漏收 → 补推（≤3 条，过 5s 节流）；
            # 仅首次运行（无任何持久状态）才整体铺底，避免首跑推送全部历史。
            # 回声兜底：180 秒内自己发过的文本（全局键）永不当「漏收」补推。
            last_open_title = ckey
            backlogged = [t for t in incoming
                          if norm(t) not in seen
                          and now - sent_texts.get(norm(t), 0) >= 180
                          ] if seen_bubbles else []
            if now < muted_until.get(ckey, 0):
                # 静默窗内（刚发过文本/图片，屏幕上还是自家内容）：不补推、也不把新气泡标 seen，
                # 留给静默窗过后的 fresh 路径自然收（最多延迟 ~30s，绝不丢）。
                # 2026-12-01 实锤：发图 4s 后切会话，图内 OCR 文字被当「停机漏收」推回 DSH。
                backlogged = []
            else:
                for t in incoming:
                    if norm(t) not in seen:
                        seen.append(norm(t))
            if backlogged:
                log("采集会话：「%s」｜ 发现 %d 条停机漏收，补推" % (title, len(backlogged)))
                for t in backlogged[-3:]:
                    if deliver(title, t, sender_of.get(norm(t), ""), gate=False, is_group=is_group):
                        processed += 1
                    time.sleep(5.2)  # push_message 每会话 5s 节流
            else:
                log("采集会话：「%s」（已有 %d 条，不推历史）" % (title, len(incoming)))
        else:
            # 2026-12-02 实锤修正（「停停停」被吞）：原逻辑先把 incoming 无条件标 seen
            # 再投递，而发送后有 15s 静默窗——静默窗里到达的真人消息被标读却没 deliver，
            # 直接丢失。现在静默窗内只拦不标，留给窗口过后的 fresh 自然收
            #（对齐停机补收路径「绝不丢」的口径）；回显窗/武装层原样保留。
            mute = now < muted_until.get(ckey, 0)
            fresh = [t for t in incoming
                     if norm(t) not in seen
                     and not mute
                     and now - sent_texts.get(norm(t), 0) >= 180]
            for t in fresh[-3:]:
                if deliver(title, t, sender_of.get(norm(t), ""), is_group=is_group):
                    processed += 1
            for t in incoming:
                nt = norm(t)
                if nt in seen:
                    continue
                if mute:
                    continue  # 静默窗内到达的一律不标读：绝不允许「标了读却没送」
                seen.append(nt)

    # 入站图片/表情包：本轮没有新文字时检查「文字以下」是否有成块新内容（去重后推送）
    if title and not PUSH_OFF and processed == 0 and now >= muted_until.get(ckey, 0):
        _maybe_inbound_image(title, info, png, is_group, rows)

    # 侧栏差分：仅提示「未打开会话有新消息」，不推送（无法免搜索读取）
    if cur:
        first = not sidebar_snap
        for name, preview in cur.items():
            if (first or sidebar_snap.get(name) != preview) \
                    and name != title and name not in CFG["屏蔽"] \
                    and now >= muted_until.get(norm(name), 0) and preview:
                log("ℹ「%s」有新消息但未打开该会话（桥只读打开的会话）：%s"
                    % (name, preview[:24]))
        for name in list(sidebar_snap):
            if name not in cur:
                del sidebar_snap[name]
        if first:
            log("侧栏快照初始化（%d 个会话）" % len(cur))
        sidebar_snap = dict(cur)
        save_state()
    if processed:
        save_state()
    return processed


def _detect_mode():
    """检测模式：db(默认，读库为主) | ocr | shadow，读配置「检测模式」，30s 缓存。"""
    v = getattr(_detect_mode, "_cache", None)
    now = time.time()
    if v is None or now - v[1] >= 30:
        try:
            with open("/Users/leon/.dsh/wechat-bridge-detect.json", encoding="utf-8") as f:
                m = str(json.load(f).get("检测模式") or "db").strip().lower()
        except Exception:
            m = "db"
        _detect_mode._cache = (m if m in ("db", "ocr", "shadow") else "db", now)
        return _detect_mode._cache[0]
    return v[0]


_DB = {"fallback": False, "fail": 0, "probe_ts": 0.0, "pending": []}


def _db_deliver(rows):
    """同会话合并投递（push 有 5s 同会话节流，逐条推会丢第二条）。节流被拦的进暂存队列下轮重试。"""
    for m in _DB.get("pending", []):
        rows = [m] + rows
    _DB["pending"] = []
    n = 0
    by = {}
    for m in rows:
        by.setdefault(m["title"], []).append(m)
    for title, ms in by.items():
        text = "\n".join(m["text"] for m in ms if m.get("text"))
        img = next((m.get("image_path") for m in ms if m.get("image_path")), None)
        ok = deliver(title, text, ms[-1].get("sender") or "", gate=True,
                     is_group=ms[-1].get("is_group"), image_path=img)
        log("【DB】%s ｜ %d 条(lid %s…%s) → %s" % (
            title[:12], len(ms), ms[0]["local_id"], ms[-1]["local_id"],
            "已推送" if ok else "节流暂存"))
        if ok:
            n += 1
        else:
            for m in ms:
                m["_att"] = m.get("_att", 0) + 1
                if m["_att"] <= 2:
                    _DB["pending"].append(m)
                else:
                    log("【DB】lid=%s 重试超限放弃" % m.get("local_id"))
    return n


def _db_inbound():
    """db 模式入站：读库增量→deliver；连续失败/库结构校验失配→自动回退 OCR，恢复后自动切回。"""
    global _DB
    if _DB["fallback"]:
        if time.time() - _DB["probe_ts"] >= 60:
            _DB["probe_ts"] = time.time()
            rows = _dbd.db_poll(log=log, force=True)
            if isinstance(rows, list):
                _DB["fallback"], _DB["fail"] = False, 0
                log("【DB】已恢复 → 切回读库模式")
                return _db_deliver(rows)
        return receive_once()
    rows = _dbd.db_poll(log=log)
    if rows is None:
        _DB["fail"] += 1
        if _DB["fail"] >= 3:
            _DB["fallback"] = True
            log("【DB】连续 %d 轮失败 → 自动回退 OCR 模式（恢复后自动切回）" % _DB["fail"])
        return 0
    if isinstance(rows, dict) and rows.get("fallback"):
        _DB["fallback"] = True
        log("【DB】库结构校验失配 → 自动回退 OCR 模式")
        return 0
    _DB["fail"] = 0
    return _db_deliver(rows)


def receive_loop(once=False, debug=False):
    global sidebar_snap, seen_bubbles, sent_texts, last_pasted
    st = load_state()
    sidebar_snap = st.get("sidebar") or {}
    seen_bubbles = {k: deque(v, maxlen=40) for k, v in (st.get("seen") or {}).items()}
    now = time.time()
    sent_texts = {k: float(v) for k, v in (st.get("sent_texts") or {}).items()
                  if now - float(v) < 180}
    last_pasted.update({str(k): str(v) for k, v in (st.get("last_pasted") or {}).items()})
    if sidebar_snap:
        log("恢复状态：快照 %d 会话" % len(sidebar_snap))
        # 启动预热：恢复的快照视为「已访问」，避免重启后把全部绑定会话当变化点逐个点开
        visit_snap.update({norm(k): v for k, v in sidebar_snap.items()})
    empty_streak = 0
    if _dbd is not None:
        try:
            _dbd.load_chat_map(log=log)
        except Exception as e:
            log("会话映射加载失败：", repr(e))
    log("检测模式：%s" % _detect_mode())
    if _detect_mode() == "db" and _dbd is None:
        # W70：18:04-22:41 实锤——dbdetect 语法坏时 import 静默失败，日志仍打「db」、
        # 实际跑 OCR，4.6 小时检测降级无人知晓。启动时如实告警。
        log("⚠️ 配置 db 检测但 dbdetect 模块不可用——实际已回退 OCR（查 bridge/wechat_bridge_dbdetect.py）")
    while True:
        try:
            mode = _detect_mode()
            if mode == "db" and _dbd is not None:
                n = _db_inbound()
            else:
                if mode == "shadow" and _dbd is not None:
                    try:
                        rows = _dbd.db_poll(log=log)
                        if isinstance(rows, dict) and rows.get("fallback"):
                            log("【DB库结构校验】失配（shadow 仅告警）")
                        elif rows:
                            for m in rows:
                                log("【DB影子】%s lid=%s type=%s len=%s"
                                    % (m.get("title", "")[:12], m.get("local_id"),
                                       m.get("type"), m.get("len")))
                    except Exception as e:
                        log("【DB影子】异常：", repr(e))
                n = receive_once(debug=debug)
            if n == 0:
                empty_streak += 1
            else:
                empty_streak = 0
            if empty_streak > 0 and empty_streak % 40 == 0:
                log("…仍在轮询（暂无新消息，连续 %d 轮空转）" % empty_streak)
            if not once and not debug:
                if time.time() - getattr(receive_loop, "_cfg", 0.0) >= 30:
                    receive_loop._cfg = time.time()
                    refresh_config()   # 群名单/频率/日记开关改了 30 秒内生效，不用重启桥
                lv = getattr(receive_loop, "_lv", 0.0)
                if mode != "db" and time.time() - lv >= VISIT_MIN_GAP:   # db 模式不巡访会话（不再标已读）
                    receive_loop._lv = time.time()
                    cands = pick_visit_candidates()
                    if cands:
                        visit_cycle(cands)
        except Exception as e:
            log("收消息轮询出错：", repr(e))
        if once:
            break
        time.sleep(POLL_SEC)


# ---------------- 入口 ----------------

def doctor():
    """环境自检（--doctor）：权限 / 工具 / 窗口 / OCR / 配置 / 连通性一次体检。
    全过退出 0，任一不过退出 1——装机、排查、改动验收都用它。"""
    checks = []

    def ck(name, ok, note=""):
        checks.append(bool(ok))
        print("%s %s%s" % ("✅" if ok else "❌", name, ("｜" + str(note)) if note else ""))

    tools_ok = all(os.path.isfile(os.path.join(TOOL_DIR, t)) for t in ("wx_winid", "wx_ocr"))
    ck("自带工具（wx_winid/wx_ocr）", tools_ok, TOOL_DIR or "（工具目录未解析）")
    info = window_info()
    ck("微信主窗口", bool(info),
       ("%s @(%s,%s) %sx%s scale%s" % (info.get("windowid"), info.get("x"), info.get("y"),
                                       info.get("w"), info.get("h"), info.get("scale")) if info
        else "没找到（微信开了吗）"))
    os.makedirs(STATE_DIR, exist_ok=True)
    png = os.path.join(STATE_DIR, "wx_doctor.png")
    cap = bool(info) and capture_window(info.get("windowid", 0), png)
    ck("屏幕录制权限（截窗）", cap,
       "" if cap else "失败 → 系统设置 → 隐私与安全性 → 屏幕录制，勾选运行本桥的终端/DSH")
    rows = ocr_png(png) if cap else []
    ck("OCR（wx_ocr）", bool(rows), ("%d 行文本" % len(rows)) if rows else "无输出")
    title = ""
    if cap and info:
        title, _b = read_open_chat(info, png)
    ck("读已打开会话", bool(title), title or "读不到标题（搜索面板开着/窗口异常）")
    click_tool = os.path.join(TOOL_DIR, "wx_click")
    click_ok = _HAVE_CG or (os.path.isfile(click_tool) and os.access(click_tool, os.X_OK))
    ck("点击原语（多会话调度）", click_ok,
       "pyobjc CGEvent" if _HAVE_CG else ("wx_click" if click_ok else "缺 pyobjc 且无 wx_click"))
    r = http_json("/dsh-wechat-bridge/state")
    st = isinstance(r, dict) and r.get("ok")
    ck("DSH 连通", bool(st), DSH + ("" if st else " → " + str((r or {}).get("说") or "无响应")))
    cfg_ok = False
    nb, 默认 = 0, ""
    try:
        with open(CONFIG_FILE, encoding="utf-8") as f:
            c = json.load(f)
        nb = len([x for x in (c.get("绑定") or []) if isinstance(x, dict)
                  and str(x.get("聊天") or "").strip() and str(x.get("会话") or "").strip()])
        默认 = str(c.get("默认会话") or "").strip()
        cfg_ok = True
    except Exception:
        pass
    ck("配置与绑定", cfg_ok and (nb > 0 or bool(默认)),
       ("%d 条绑定%s" % (nb, ("｜默认会话 " + 默认) if 默认 else "")) if cfg_ok else "配置文件读不到")
    r2 = http_json("/dsh-wechat-bridge/bridge/status")
    running = isinstance(r2, dict) and r2.get("运行中") is True
    ck("host 桥进程登记", running,
       "" if running else "host 认为桥没在跑（重启 DSH 会自动拉起，或设置页手动启动）")
    bad = [i for i, ok in enumerate(checks) if not ok]
    print("\n自检结果：%d/%d 通过%s" % (len(checks) - len(bad), len(checks),
                                       "" if not bad else "（❌ 项见上）"))
    return 0 if not bad else 1


def main():
    global DSH, TOKEN, POLL_SEC, MY_NICK, log_fd, TOOL_DIR, PUSH_OFF
    here = os.path.dirname(os.path.abspath(__file__))
    p = argparse.ArgumentParser()
    p.add_argument("--dsh", default=os.environ.get("DSH_ORIGIN", "http://127.0.0.1:3080"))
    p.add_argument("--token", default="")
    p.add_argument("--poll", type=float, default=3.0)
    p.add_argument("--nick", default="", help="小号昵称（预留）")
    p.add_argument("--aliases", default="", help="群里叫这些名字算点名（逗号分隔）")
    p.add_argument("--tools-dir", default="")
    p.add_argument("--dry-send", action="store_true", help="不真发，只打日志（测试用）")
    p.add_argument("--once", action="store_true", help="收消息只跑一轮（测试用）")
    p.add_argument("--no-keep-awake", action="store_true",
                   help="不阻止显示器睡眠（睡眠期间截图全黑、点击全失效）")
    p.add_argument("--scan-debug", action="store_true",
                   help="扫一轮：侧栏快照 + 打开会话气泡解析")
    p.add_argument("--rotate-test", action="store_true",
                   help="多会话轮询自测：逐个点开绑定会话再切回（不推送，只打日志）")
    p.add_argument("--doctor", action="store_true",
                   help="环境自检：权限/工具/窗口/OCR/配置/连通性，全过退出 0")
    args = p.parse_args()

    DSH, TOKEN, MY_NICK = args.dsh, args.token, args.nick
    ALIASES[:] = [x.strip() for x in str(args.aliases or "").split(",") if x.strip()]
    POLL_SEC = max(2.0, args.poll)
    # 仓库布局用 mac-bin/，部署布局（插件目录重命名）用 bin/：两边都开箱即用
    TOOL_DIR = args.tools_dir or (
        os.path.join(here, "mac-bin") if os.path.isdir(os.path.join(here, "mac-bin"))
        else os.path.join(here, "bin"))

    os.makedirs(STATE_DIR, exist_ok=True)
    log_path = os.path.join(STATE_DIR, "bridge.log")
    try:  # 简单轮转：超 5MB 挪到 .1，防长期运行无限膨胀
        if os.path.exists(log_path) and os.path.getsize(log_path) > 5 * 1024 * 1024:
            os.replace(log_path, log_path + ".1")
    except Exception:
        pass
    log_fd = open(log_path, "a", encoding="utf-8")

    if args.doctor:
        sys.exit(doctor())

    keep_awake = None
    if not args.no_keep_awake:
        try:
            keep_awake = subprocess.Popen(
                ["caffeinate", "-d"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            log("显示器防睡眠已开启（caffeinate -d）")
        except Exception as e:
            log("⚠ 防睡眠启动失败：", repr(e))

    log("=== Mac 桥 v2 启动 → %s（工具=%s，发=%s，轮询=%.0fs）===" % (
        DSH, TOOL_DIR, "dry" if args.dry_send else "OCR验证", POLL_SEC))

    def _on_sigterm(signum, frame):
        raise KeyboardInterrupt  # 借既有退出路径：记退出日志并走 finally 终止 caffeinate（防孤儿堆积）

    try:
        signal.signal(signal.SIGTERM, _on_sigterm)
    except Exception:
        pass

    refresh_config()
    # 群里主人说话=点名（Windows 同语义）：把设置页「主人」并进别名表，OCR 变体也不劈态
    for _m in CFG.get("主人") or []:
        if _m and _m not in ALIASES:
            ALIASES.append(_m)
    click_note = "pyobjc CGEvent" if _HAVE_CG else \
        ("wx_click 二进制" if os.path.isfile(os.path.join(TOOL_DIR, "wx_click")) else "无")
    log("点击原语：%s（多会话调度/自动开窗依赖它）" % click_note)
    try:
        with open(CONFIG_FILE, encoding="utf-8") as f:
            _cfg = json.load(f)
        _nb = len([x for x in (_cfg.get("绑定") or []) if isinstance(x, dict)
                   and str(x.get("聊天") or "").strip() and str(x.get("会话") or "").strip()])
        if not _nb and not str(_cfg.get("默认会话") or "").strip():
            log("⚠ 没有任何绑定、也没设默认会话——微信消息进来也无处可去（去设置页「绑定」一栏配置）")
    except Exception:
        pass
    log("配置：群上下文 %d 条｜日记 %s｜群频率 间隔%.0fs/上限%.0f｜主人 %s｜屏蔽 %d 个" % (
        int(CFG.get("群上下文条数") or 0), "开" if CFG.get("日记") else "关",
        CFG.get("群回复间隔秒") or 0, CFG.get("群每小时上限") or 0,
        "、".join(CFG.get("主人") or []) or "（空）", len(CFG.get("屏蔽") or [])))
    if args.rotate_test:
        PUSH_OFF = True
        info = window_info()
        if not info:
            log("rotate-test：微信窗口不在")
            return
        _rows, tops = sidebar_tops(info, os.path.join(STATE_DIR, "wx_nav.png"))
        names = [r["text"] for r in tops if len(norm(r.get("text"))) >= 2]
        try:
            with open(CONFIG_FILE, encoding="utf-8") as f:
                cfg = json.load(f)
            bound = {norm(str(x.get("聊天") or "")) for x in (cfg.get("绑定") or []) if isinstance(x, dict)}
            bound.discard("")
        except Exception:
            bound = set()
        targets = [n for n in names if norm(n) in bound][:4]
        log("rotate-test：绑定候选=%s" % targets)
        n = visit_cycle(targets)
        log("rotate-test 完成：访问 %d 个会话" % n)
        return
    import threading
    def _线程异常钩子(a):
        try:
            log("线程未捕获异常（已兜底，进程继续）：", getattr(a.exc_type, "__name__", str(a.exc_type)), repr(a.exc_value)[:200])
        except Exception:
            pass
    threading.excepthook = _线程异常钩子
    threading.Thread(target=outbox_loop, args=(args.dry_send,), daemon=True).start()
    try:
        receive_loop(once=args.once or args.scan_debug, debug=args.scan_debug)
    except KeyboardInterrupt:
        log("收到中断，退出")
    finally:
        if keep_awake:
            keep_awake.terminate()


if __name__ == "__main__":
    main()
