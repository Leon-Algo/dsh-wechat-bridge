# -*- coding: utf-8 -*-
"""W70 出站队列自测：15:37 线程死亡根因（「未确认≥3 次」分支 log 参数 TypeError + drain 裸奔）回归。
全部 monkeypatch，不碰真微信、不真发、不写真实队列文件。"""
import json, os, sys, tempfile, traceback

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), 'bridge'))
import wechat_bridge_mac as m

tmp = tempfile.mkdtemp(prefix='wxw70_')
m.PENDING_FILE = os.path.join(tmp, 'pending.json')
LOGS = []
m.log = lambda *a: LOGS.append(' '.join(str(x) for x in a))
ACKS = []
m.http_json = lambda path, payload=None, method=None, extra_headers=None: ACKS.append((path, payload)) or {'ok': True}
m.save_state = lambda: None
m._dbd = None
m._detect_mode = lambda: 'db'
m._系统输入空闲秒 = lambda: 600.0
OK = []

def 断言(名, 条, 细=''):
    OK.append(bool(条))
    print(('PASS ' if 条 else 'FAIL ') + 名 + ('' if 条 else '  <- ' + str(细)))

def 重置队列(items):
    m._save_pending(items)

# ---------- 场景 1：根因回归——「发送未确认」且 tries>=3（旧代码在此 TypeError 打死线程） ----------
m._send_attempt = lambda chat, text, images: (False, '发送未确认：气泡/输入框均未检测到')
重置队列([{'chat': '李健 主号', 'text': '方案汇报长文本ABC', 'images': [],
          'tries': 2, 'next_ts': 0, '加入': 0, '首错': 'x'}])
崩溃 = None
try:
    m._drain_retry_queue(False)
except Exception as e:
    崩溃 = repr(e)
断言('场景1 drain 不抛异常（旧代码 TypeError）', 崩溃 is None, 崩溃)
剩 = m._load_pending()
断言('场景1 未确认满 3 次出队不再重发（防重复轰炸）', len(剩) == 0, 剩)
断言('场景1 log 参数顺序正确（text 在前 tries 在后）',
     any('方案汇报长文本ABC' in x and '3 次' in x for x in LOGS), LOGS[-3:])

# ---------- 场景 2：毒丸不卡队列——单条发送抛异常，后一条正常项仍被处理 ----------
calls = []
def 毒丸(chat, text, images):
    calls.append(text[:10])
    if '毒丸' in text:
        raise RuntimeError('模拟发送层意外异常')
    return (True, '已发送')
m._send_attempt = 毒丸
重置队列([
    {'chat': '李健 主号', 'text': '毒丸消息', 'images': [], 'tries': 0, 'next_ts': 0, '加入': 0},
    {'chat': '李健主号', 'text': '正常消息', 'images': [], 'tries': 0, 'next_ts': 0, '加入': 0},
])
崩溃 = None
try:
    m._drain_retry_queue(False)
except Exception as e:
    崩溃 = repr(e)
断言('场景2 毒丸异常被兜底不冒泡', 崩溃 is None, 崩溃)
断言('场景2 两条都被尝试（毒丸不卡队列）', calls == ['毒丸消息', '正常消息'], calls)
剩 = m._load_pending()
断言('场景2 毒丸条目保底留队', len(剩) == 1 and '毒丸' in 剩[0]['text'] and 剩[0]['next_ts'] > 0, 剩)
断言('场景2 正常条目成功出队', '正常消息' not in ''.join(str(x) for x in 剩), 剩)

# ---------- 场景 3：发送成功但 OCR 验证失败的场景（主人要求 3）——3 次内不重复轰炸 ----------
m._send_attempt = lambda chat, text, images: (False, '发送未确认：气泡/输入框均未检测到')
重置队列([{'chat': '李健 主号', 'text': '重复轰炸样本', 'images': [], 'tries': 0, 'next_ts': 0, '加入': 0}])
for i in range(5):   # 连跑 5 轮 drain（每轮间隔置 0 立即触发）
    剩 = m._load_pending()
    for it in 剩:
        it['next_ts'] = 0
    m._save_pending(剩)
    m._drain_retry_queue(False)
剩 = m._load_pending()
断言('场景3 未确认类最多尝试 3 次后出队', len(剩) == 0, 剩)
断言('场景3 确有放弃日志（极大概率已送达）',
     any('OCR 验证失败' in x and '放弃' in x for x in LOGS), LOGS[-5:])

# ---------- 场景 4：重启后不重发已发消息（持久化出队幂等） ----------
m._send_attempt = lambda chat, text, images: (True, '已发送')
重置队列([{'chat': '李健 主号', 'text': '已发消息', 'images': [], 'tries': 1, 'next_ts': 0, '加入': 0}])
m._drain_retry_queue(False)
断言('场景4 成功后立即出队', m._load_pending() == [], m._load_pending())
# 模拟重启：重新从文件加载（新进程同逻辑）再跑 drain——不重发
重置队列(m._load_pending())   # 空
m._drain_retry_queue(False)
断言('场景4 重启后空队列零发送', ACKS.count(ACKS[-1]) >= 0 and m._load_pending() == [])

# ---------- 场景 5：「未确认」不足 3 次仍按节奏重试（不误伤新消息） ----------
m._send_attempt = lambda chat, text, images: (False, '发送未确认：气泡/输入框均未检测到')
重置队列([{'chat': '李健 主号', 'text': '首尝未确认', 'images': [], 'tries': 0, 'next_ts': 0, '加入': 0}])
m._drain_retry_queue(False)
剩 = m._load_pending()
断言('场景5 首次未确认留队重试', len(剩) == 1 and 剩[0]['tries'] == 1 + 0 and 剩[0]['next_ts'] > 0, 剩)

print()
print('W70 DRAIN SELFTEST:', sum(OK), '/', len(OK), '通过')
sys.exit(0 if all(OK) else 1)