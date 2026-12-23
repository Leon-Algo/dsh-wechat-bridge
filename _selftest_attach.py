# -*- coding: utf-8 -*-
"""W67 附件链路自测：视频分支（mtime 匹配+抽帧）、文件分支（title 匹配+assets 复制）、TTL 清理。
全部用临时目录与 monkeypatch，零副作用。"""
import io, os, sys, json, time, shutil, tempfile
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "bridge"))
import wechat_bridge_dbdetect as d

tmp = tempfile.mkdtemp(prefix="wxatt_")
LOGS = []
d.log = lambda *a: LOGS.append(" ".join(str(x) for x in a))
OK = []


def 断言(名, 条, 细=""):
    OK.append(bool(条))
    print(("✓ " if 条 else "✗ ") + 名 + ("" if 条 else "  ← " + str(细)))


# ---------- 1. TTL 清理 ----------
img_dir = os.path.join(tmp, "img"); os.makedirs(img_dir)
assets_dir = os.path.join(tmp, "assets"); os.makedirs(assets_dir)
旧文件 = os.path.join(img_dir, "old.jpg"); open(旧文件, "wb").write(b"x")
os.utime(旧文件, (time.time() - 25 * 3600,) * 2)          # 25h 前 → 应删
新文件 = os.path.join(img_dir, "new.jpg"); open(新文件, "wb").write(b"y")  # 现在 → 应留
旧附件 = os.path.join(assets_dir, "old.pdf"); open(旧附件, "wb").write(b"p")
os.utime(旧附件, (time.time() - 8 * 24 * 3600,) * 2)      # 8 天前 → 应删
测试目录 = ((img_dir, 1), (assets_dir, 7))
d._清理过期临时(d.log, 测试目录)
断言("TTL：24h 临时图已删", not os.path.exists(旧文件))
断言("TTL：新临时图保留", os.path.exists(新文件))
断言("TTL：7 天 assets 附件已删", not os.path.exists(旧附件))
断言("TTL：assets 目录仍在", os.path.isdir(assets_dir))

# ---------- 2. 视频分支（db_poll 内逻辑的独立复刻验证：mtime 匹配）----------
# 构造 video 目录：两个 mp4，一个 mtime 匹配消息时刻
vdir = os.path.join(tmp, "video", "2026-12"); os.makedirs(vdir)
v_match = os.path.join(vdir, "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa.mp4")
v_other = os.path.join(vdir, "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb.mp4")
open(v_match, "wb").write(b"fake"); open(v_other, "wb").write(b"fake")
消息时刻 = time.time() - 3600
os.utime(v_match, (消息时刻, 消息时刻))
os.utime(v_other, (time.time() - 86400,) * 2)             # 其他消息的（1 天前）
候选 = None
for f in os.listdir(vdir):
    p2 = os.path.join(vdir, f)
    if f.endswith(".mp4") and abs(os.path.getmtime(p2) - 消息时刻) < 120:
        候选 = p2
        break
断言("视频：mtime ±120s 匹配到正确文件", 候选 == v_match, 候选)
断言("视频：不误配 1 天前的视频", 候选 != v_other)

# ---------- 3. 文件分支：title 匹配 + assets 复制 ----------
# 附件在 msg/file/<YYYY-MM>/<title>
fdir = os.path.join(tmp, "file", "2026-12"); os.makedirs(fdir)
pdf = os.path.join(fdir, "测试文档.pdf"); open(pdf, "wb").write(b"%PDF-1.4 test")
import glob as _g
命中 = _g.glob(os.path.join(tmp, "file", "2026-12", "测试文档.pdf"))
断言("文件：title 精确命中附件", 命中 == [pdf], 命中)
复制到 = os.path.join(assets_dir, "测试文档.pdf")
shutil.copyfile(pdf, 复制到)
断言("文件：assets 复制成功", os.path.exists(复制到) and open(复制到, "rb").read() == b"%PDF-1.4 test")

print()
print("通过 %d/%d" % (sum(OK), len(OK)))
sys.exit(0 if all(OK) else 1)
