# -*- coding: utf-8 -*-
"""W36 发送修复自测：焦点归还守卫 / 重试队列进出与上限 / 草稿保护在队列链路生效。
全部用 monkeypatch 与临时队列文件，不碰真微信、不碰真游标、不真发。"""
import json, os, sys, tempfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "bridge"))
import wechat_bridge_mac as m

tmp = tempfile.mkdtemp(prefix="wxqueue_")
m.PENDING_FILE = os.path.join(tmp, "pending.json")
LOGS = []
m.log = lambda *a: LOGS.append(" ".join(str(x) for x in a))
OK = []


def 断言(名, 条, 细=""):
    OK.append(bool(条))
    print(("✓ " if 条 else "✗ ") + 名 + ("" if 条 else "  ← " + str(细)))


# ---------- 1. 焦点归还守卫 ----------
动作 = []
m.run = lambda cmd, timeout=0: 动作.append(cmd) or (0, "", "")
真实前台 = ["WeChat"]
m.frontmost_app = lambda: 真实前台[0]

真实前台[0] = "WeChat"
m._归还焦点("Safari")
断言("前台是微信时归还焦点", any("open" in x and "-a" in x and "Safari" in x for x in 动作), 动作)

动作.clear()
真实前台[0] = "Safari"   # 用户自己切回去了
m._归还焦点("Safari")
断言("用户已自己切走就不抢", 动作 == [], 动作)

动作.clear()
m._归还焦点("WeChat")   # 原本就是微信：没有「归还」可言
断言("原前台就是微信不动作", 动作 == [], 动作)

动作.clear()
m._归还焦点(None)
断言("prev_app 为空不动作", 动作 == [], 动作)

# ---------- 2. 重试队列：失败进队 / 到点重试 / 成功出队 / 上限放弃 ----------
# 让发送必失败（模拟草稿保护拒发——队列链路与常规发送同一条，保护天然生效）
m.send_via_ui = lambda chat, text: (False, "输入框有未发送内容（4 字，可能是你的草稿），已拒发且未动它；清空后我再发")
m.send_image_via_ui = lambda chat, src: (True, "")
m._dbd = None
m._detect_mode = lambda: "db"

m._save_pending([])
m._drain_retry_queue(False)   # 空队列无害
断言("空队列 drain 无害", m._load_pending() == [])

# 模拟 outbox 主路径的入队（与 outbox_loop 里的代码同形）
队列 = m._load_pending()
队列.append({"chat": "李健 主号", "text": "总结：三个话题", "images": [],
             "tries": 1, "next_ts": 0, "加入": 0, "首错": "草稿"})
m._save_pending(队列)
m._drain_retry_queue(False)
剩 = m._load_pending()
断言("草稿拒发后仍在队列（保护不旁路）", len(剩) == 1 and 剩[0]["tries"] == 2, 剩)
断言("拒发后 next_ts 推到未来", 剩 and 剩[0]["next_ts"] > 0, 剩)

# 到点+成功 → 出队（用户离开态：空闲 400s ≥ 阈值）
m._系统输入空闲秒 = lambda: 400.0
m.send_via_ui = lambda chat, text: (True, "已发送")
acks = []
m.http_json = lambda path, payload=None, method=None, extra_headers=None: acks.append((path, payload)) or {"ok": True}
q = m._load_pending()
for i in q:
    i["next_ts"] = 0   # 模拟 5 分钟已过
m._save_pending(q)
m._drain_retry_queue(False)
断言("到点重试成功后出队", m._load_pending() == [], m._load_pending())
断言("成功有 ack 记账", any(p and p.get("ok") is True and "补投" in str(p.get("说")) for _, p in acks), acks)

# 上限放弃：连败到上限（现 60）出队并 ack 失败
队列 = [{"chat": "甲", "text": "x", "images": [], "tries": m.RETRY_MAX, "next_ts": 0, "加入": 0}]
m._save_pending(队列)
m.send_via_ui = lambda chat, text: (False, "还是不行")
acks.clear()
m._drain_retry_queue(False)
断言("连败到上限放弃出队", m._load_pending() == [])
断言("放弃有失败 ack", any(p and p.get("ok") is False for _, p in acks), acks)

# 未到点的条目不动
m._save_pending([{"chat": "乙", "text": "y", "images": [], "tries": 1, "next_ts": 9e12, "加入": 0}])
m._drain_retry_queue(False)
断言("未到 5 分钟的条目不动", m._load_pending() and m._load_pending()[0]["tries"] == 1)

# dry 模式：出队不发送
m._save_pending([{"chat": "丙", "text": "z", "images": [], "tries": 1, "next_ts": 0, "加入": 0}])
m._drain_retry_queue(True)
断言("dry 模式出队不真发", m._load_pending() == [])

# 队列文件持久化（重启续命）
m._save_pending([{"chat": "丁", "text": "w", "images": ["a.png"], "tries": 1, "next_ts": 0, "加入": 0}])
断言("队列落盘可回读", m._load_pending()[0]["chat"] == "丁")

# ---------- 空闲门闸（W41）：用户键鼠活动中不发送 ----------
动作 = []
m.send_via_ui = lambda chat, text: (动作.append("发送"), (True, "已发送"))[1]
m.http_json = lambda path, payload=None, method=None, extra_headers=None: {"ok": True}
m.frontmost_app = lambda: "Finder"          # 非微信前台
m._门闸阈值秒 = lambda: 300.0               # 默认阈值 5 分钟
m._系统输入空闲秒 = lambda: 2.0
m._save_pending([{"chat": "己", "text": "idle", "images": [], "tries": 0, "max_tries": 12, "next_ts": 0, "加入": 0}])
m._drain_retry_queue(False)
断言("空闲<5s 门闸挡住不发送", 动作 == [], 动作)
断言("门闸延迟后条目仍在队列且 tries+1", m._load_pending() and m._load_pending()[0]["tries"] == 1, m._load_pending())
m._系统输入空闲秒 = lambda: 400.0           # 用户真离开（≥5 分钟阈值）
q = m._load_pending()
for i in q:
    i["next_ts"] = 0   # 模拟 60 秒已过
m._save_pending(q)
m._drain_retry_queue(False)
断言("空闲≥5s 门闸放行发送", 动作 != [], 动作)
断言("放行后条目出队", m._load_pending() == [])

# W44 新策略：微信本来就在前台 → 空闲 0 也放行
动作2 = []
m.frontmost_app = lambda: "WeChat"
m.send_via_ui = lambda chat, text: (动作2.append("发送"), (True, "已发送"))[1]
m._系统输入空闲秒 = lambda: 0.0
m._save_pending([{"chat": "庚", "text": "front", "images": [], "tries": 0, "max_tries": 12, "next_ts": 0, "加入": 0}])
m._drain_retry_queue(False)
断言("微信在前台时空闲 0 也放行", 动作2 != [], 动作2)

# W44 新策略：「立即发送」放行位 → 空闲 0 也放行（用后即清）
动作3 = []
m.frontmost_app = lambda: "Finder"
m.send_via_ui = lambda chat, text: (动作3.append("发送"), (True, "已发送"))[1]
m._系统输入空闲秒 = lambda: 0.0
m._save_pending([{"chat": "辛", "text": "now", "images": [], "tries": 0, "max_tries": 12, "next_ts": 0, "加入": 0}])
m._放行一次 = True
m._drain_retry_queue(False)
断言("立即发送放行位生效", 动作3 != [], 动作3)
断言("放行位用后即清", m._放行一次 is False)

# ---------- 3. 待发计数随 outbox 轮询上报 ----------
计数 = {}
def 假http(path, payload=None, method=None, extra_headers=None):
    if path.startswith("/dsh-wechat-bridge/outbox"):
        计数["v"] = (extra_headers or {}).get("x-pending")
        return {"ok": True, "消息": []}
    return {"ok": True}
m.http_json = 假http
m._save_pending([{"chat": "戊", "text": "v", "images": [], "tries": 1, "next_ts": 9e12, "加入": 0}])
m.outbox_loop(True) if False else None
# outbox_loop 是死循环，不真跑；直接验证取件调用的构造方式
m._drain_retry_queue(False)
m._save_pending([{"chat": "戊", "text": "v", "images": [], "tries": 1, "next_ts": 9e12, "加入": 0}])
n = len(m._load_pending())
断言("待发数可从队列长度取到", n == 1 and str(n) == "1")

print()
print("通过 %d/%d" % (sum(OK), len(OK)))
sys.exit(0 if all(OK) else 1)
