#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""wechat_bridge_dbdetect.py — 只读解密数据库检测层（P3a-M2 → P3c-1 转正版）

要点：
  - 触发：双 mtime(.db/.db-wal) 变化 + 1.5s 防抖；force 由调用方控频
  - 采集：cp -c 三件套到 /tmp 副本 → wal_replay 重演（0 帧无害），绝不碰原库
  - 基线：游标版本 v!=CURSOR_V 或表无游标 → 以 MAX(local_id) 为基线、不投递（不回放历史）
  - 增量：local_id 水位线；所有见到的行都推进游标（含自发/非文本），投递才过滤
  - 方向：real_sender_id → Name2Id.rowid → username；==SELF_WXID 即自发（跳过）
  - 显示名：contact.db(备注>昵称>别名)，1h 缓存；缺失用 md5 前 8 位兜底
  - 非文本：类型占位提示（图/语音/视频/表情/链接），49 类尝试取 XML <title>
  - 库结构校验：核心骨架哈希（排除 Msg_% 动态表）失配 1-2 次按 wal 抖动重试；连续 3 次
    → 更新基线 + 告警一次 + 回退 OCR 一轮（桥侧探针自动切回，不再永久锁死）
  - 绝不向调用方抛异常：失败返回 None
"""
import hashlib
import html
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import wal_replay_macos as wr  # noqa: E402
import wcdb_key_tool_macos as _tmod  # noqa: E402
_tmod._print = lambda *a, **k: None

try:
    import zstandard
except ImportError:
    zstandard = None

KEYS_FILE = "/Users/leon/.wxq/all_keys.json"
CURSOR_FILE = "/Users/leon/.dsh/wx-mac-bridge/db_cursor.json"
CLONE_DIR = "/tmp/wxbridge/dbclone"
REL = "message/message_0.db"
CONTACT_REL = "contact/contact.db"
SELF_WXID = "wxid_w8syjtioi80q29"
CURSOR_V = 2
CRASH_REWIND = 50
_PLACEHOLDER = {3: "（发来一张图片）", 34: "（发来一段语音）", 43: "（发来一个视频）",
                47: "（发来一个表情）"}
_上次TTL清理 = 0.0
_TITLE_RE = re.compile(r"<title>(.*?)</title>", re.S)
_URL_RE = re.compile(r"<url>(.*?)</url>", re.S)
_FWD_ITEM_PH = {2: "[图片]", 3: "[视频]", 4: "[语音]", 5: "[链接]", 6: "[文件]",
                8: "[名片]", 9: "[位置]"}
_FWD_MAX = 50


def _xml_g(pat, s, default=""):
    m = re.search(pat, s, re.S)
    return html.unescape(m.group(1)).strip() if m else default


def _forward_digest(xml):
    """合并转发（聊天记录）卡片：提取各条「发送者+内容摘要」，上限 50 条。
    兼容两种形态：recordinfo 直挂 appmsg（data_item）与 recorditem CDATA 内嵌
    （dataitem 无下划线，4.x 实测形态，2026-12-17 真实样本）。无数据项返回空串。"""
    seg = re.search(r"<recordinfo>(.*?)</recordinfo>", xml, re.S)
    seg = seg.group(1) if seg else xml
    items = re.findall(r"<data_?item(?:\s[^>]*)?>(.*?)</data_?item>", seg, re.S)
    if not items:
        return ""
    lines = []
    for it in items[:_FWD_MAX]:
        who = _xml_g(r"<sourcename>(.*?)</sourcename>", it) or "某人"
        dt = _xml_g(r"<datatype>\s*(\d+)", it)
        body = (_xml_g(r"<datadesc>(.*?)</datadesc>", it)
                or _xml_g(r"<datatitle>(.*?)</datatitle>", it)
                or _FWD_ITEM_PH.get(int(dt or 0), ""))
        body = re.sub(r"\s+", " ", body)[:200] if body else ""
        lines.append(f"{who}：{body}" if body else f"{who}：（无文本内容）")
    head = _xml_g(r"<title>(.*?)</title>", xml)[:40]
    out = "（聊天记录）" + (head + "\n" if head else "")
    out += "\n".join(f"{i}. {ln}" for i, ln in enumerate(lines, 1))
    total = len(items)
    mc = _xml_g(r"<datacount>\s*(\d+)", seg) or _xml_g(r'<datalist count="(\d+)"', seg)
    try:
        total = max(total, int(mc)) if mc else total
    except ValueError:
        pass
    if total > _FWD_MAX:
        out += f"\n…（共 {total} 条，已截取前 {_FWD_MAX} 条）"
    return out


def _log(*a):
    try:
        print("[dbdetect]", *a, flush=True)
    except Exception:
        pass


def _clone(src_db, dst):
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    for suf in ("", "-wal", "-shm"):
        s, d = src_db + suf, dst + suf
        if os.path.exists(s):
            if d.endswith("-shm") or d.endswith("-wal"):
                pass
            try:
                r = subprocess.run(["cp", "-c", s, d], capture_output=True, timeout=10)
                if r.returncode != 0:
                    shutil.copyfile(s, d)
            except Exception:
                try:
                    shutil.copyfile(s, d)
                except Exception:
                    pass
        elif os.path.exists(d):
            try:
                os.remove(d)  # 源无 wal 时不留旧 wal，避免重演到过期帧
            except Exception:
                pass


def _decrypt_rel(db_dir, rel, enc_key_hex, tag):
    src = os.path.join(db_dir, rel)
    clone = os.path.join(CLONE_DIR, tag + ".db")
    plain = os.path.join(CLONE_DIR, tag + ".plain.db")
    _clone(src, clone)
    wr.replay(clone, bytes.fromhex(enc_key_hex), plain)
    return plain


def _core_schema(path):
    """核心骨架指纹（排除 Msg_% 动态表）：md5 + 对象名清单。
    每会话消息表 Msg_<chat> 与其索引（实测 _SENDERSID/_SERVERID/_SORTSEQ/_TYPE_SEQ 四件）
    随聊天增删，且 4.x 会在 wal 里滚动建索引——属正常演进，不该触发回退；
    骨架只看 DeleteInfo/Name2Id 这类核心对象。读不开返回 None（交给失败计数路径）。"""
    try:
        c = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        rows = [(n, s) for n, s in c.execute(
            "SELECT name, sql FROM sqlite_master ORDER BY name")
            if not str(n).startswith("Msg_")]
        c.close()
        return hashlib.md5(repr(rows).encode()).hexdigest(), [r[0] for r in rows]
    except Exception as e:
        _log("schema_md5 失败:", e)
        return None


def _schema_check(cur, smd5, snames, log):
    """库结构校验判定（2026-12-19 修复，替换旧「失配即永久回退」）：
    - 无基线 → 直接落基线；
    - 哈希一致 → 连败清零；
    - 失配 1-2 次 → 视为 wal schema 事务可见性抖动，只计数重试（不回退、不换基线），读库继续；
    - 连续 3 次 → 骨架确认真变：告警一次（含新旧骨架差异摘要）、更新基线、回退 OCR 一轮；
      下一轮哈希已一致，桥侧 60s 探针自动切回读库——不再永久锁死。
    返回 True = 本轮应回退 OCR。"""
    基线 = cur.get("schema_md5")
    if not 基线:
        cur["schema_md5"], cur["schema_names"], cur["schema_连败"] = smd5, snames, 0
        _save_cursor(cur)
        return False
    if smd5 == 基线:
        if cur.get("schema_连败"):
            cur["schema_连败"] = 0
            _save_cursor(cur)
        return False
    连败 = (cur.get("schema_连败") or 0) + 1
    cur["schema_连败"] = 连败
    if 连败 < 3:
        log("⚠️ 核心骨架哈希失配 %d/3 —— 按 wal 抖动重试，读库继续" % 连败)
        _save_cursor(cur)
        return False
    旧 = set(cur.get("schema_names") or [])
    新 = set(snames)
    增 = sorted(新 - 旧)[:8]
    减 = sorted(旧 - 新)[:8]
    log("⚠️ 核心骨架确认变更（连续 %d 次失配）→ 更新基线并回退 OCR 一轮；新增:%s 移除:%s"
        % (连败, "、".join(增) or "无", "、".join(减) or "无"))
    cur["schema_md5"], cur["schema_names"], cur["schema_连败"] = smd5, snames, 0
    _save_cursor(cur)
    return True


def _mtime_pair(db):
    wal = db + "-wal"
    try:
        return (os.stat(db).st_mtime, os.stat(wal).st_mtime if os.path.exists(wal) else 0)
    except OSError:
        return None


def _decompress(content, flag):
    if flag and content:
        if isinstance(content, str):
            content = content.encode("utf-8", "ignore")
        if zstandard:
            try:
                return zstandard.ZstdDecompressor().decompress(content).decode("utf-8", "ignore")
            except Exception:
                return ""
        return ""
    if isinstance(content, bytes):
        return content.decode("utf-8", "ignore")
    return content or ""


def _text_for(ltype, content, ctflag):
    if ltype == 1:
        return _decompress(content, ctflag)
    if ltype == 49:
        xml = _decompress(content, ctflag) or ""
        if "<recordinfo>" in xml:
            digest = _forward_digest(xml)
            if digest:
                return digest
        m = _TITLE_RE.search(xml)
        u = _URL_RE.search(xml)
        title = (m.group(1).strip()[:60] if m else "")
        url = (u.group(1).strip() if u else "")
        base = "（公众号文章）" + title if title else "（链接/文件）"
        return base + ("\n" + url if url else "")
    return _PLACEHOLDER.get(ltype, "")


_names_cache = {"ts": 0.0, "map": {}}


def _display_names(db_dir, keys, log):
    """username → 显示名（备注>昵称>别名），1h 缓存。"""
    now = time.time()
    if now - _names_cache["ts"] < 3600 and _names_cache["map"]:
        return _names_cache["map"]
    try:
        ent = keys.get(CONTACT_REL)
        if not ent:
            return _names_cache["map"]
        plain = _decrypt_rel(db_dir, CONTACT_REL, ent["enc_key"], "contact")
        c = sqlite3.connect(f"file:{plain}?mode=ro", uri=True)
        m = {}
        for un, remark, nick, alias in c.execute(
                "SELECT username, remark, nick_name, alias FROM contact"):
            m[str(un)] = (str(remark) if remark else "") or (str(nick) if nick else "") or (str(alias) if alias else "")
        c.close()
        _names_cache["map"], _names_cache["ts"] = m, now
        log("显示名表刷新：%d 条" % len(m))
    except Exception as e:
        log("显示名解析失败:", repr(e))
    return _names_cache["map"]


_state = {"mtime": None, "last_force": 0.0, "self_rowid": None, "schema": None}


def _清理过期临时(log, 目录列表=None):
    """12-23 W67：临时产物 TTL 清理——解密图/抽帧 /tmp/wxbridge/img 24h；
    交付掌柜的 assets 附件 7 天（主人明确不要本地堆积）。失败不影响主流程。"""
    import time as _t
    now = _t.time()
    for 目录, 天数 in (目录列表 or (("/tmp/wxbridge/img", 1), ("/Users/leon/.dsh/bot/workspace/assets", 7))):
        try:
            for f in os.listdir(目录):
                p = os.path.join(目录, f)
                if os.path.isfile(p) and now - os.path.getmtime(p) > 天数 * 86400:
                    os.remove(p)
        except FileNotFoundError:
            pass
        except Exception as e:
            log("TTL 清理失败（不影响主流程）:", repr(e))


def db_poll(log=None, force=False):
    """一轮检测。返回 list[dict] 新消息 | [] | None 失败 | {"fallback": True}。"""
    log = log or _log
    global _上次TTL清理
    _now0 = time.time()
    if _now0 - _上次TTL清理 > 3600:
        _上次TTL清理 = _now0
        _清理过期临时(log)
    try:
        with open(KEYS_FILE, encoding="utf-8") as f:
            keys = json.load(f)
        db_dir = keys.get("_db_dir")
        enc_key_hex = keys[REL]["enc_key"]
        src = os.path.join(db_dir, REL)
    except Exception as e:
        log("密钥读取失败:", repr(e))
        return None
    mt = _mtime_pair(src)
    if mt is None:
        return None
    now = time.time()
    if not force and _state["mtime"] == mt and now - _state["last_force"] < 30.0:
        return []
    _state["mtime"], _state["last_force"] = mt, now
    try:
        plain = _decrypt_rel(db_dir, REL, enc_key_hex, "message_0")
        cur = _load_cursor()
        sch = _core_schema(plain)
        if sch and _schema_check(cur, sch[0], sch[1], log):
            return {"fallback": True}
        baseline = cur.get("v") != CURSOR_V
        names = _display_names(db_dir, keys, log)
        conn = sqlite3.connect(f"file:{plain}?mode=ro", uri=True)
        try:
            if _state["self_rowid"] is None:
                for rid, un in conn.execute("SELECT rowid, user_name FROM Name2Id"):
                    if str(un) == SELF_WXID:
                        _state["self_rowid"] = rid
                        break
            sr = _state["self_rowid"]
            n2i = {rid: str(un) for rid, un in conn.execute("SELECT rowid, user_name FROM Name2Id")}
            tables = sorted(r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'Msg_%'"))
            cur_t = cur.setdefault("tables", {})
            out = []
            for tbl in tables:
                mx = conn.execute(f"SELECT MAX(local_id) FROM {tbl}").fetchone()[0] or 0
                st = cur_t.setdefault(tbl, {})
                if baseline or "last_local_id" not in st:
                    st["last_local_id"] = mx
                    continue
                last = st["last_local_id"]
                if cur.get("crash_rewind"):
                    last = max(0, last - CRASH_REWIND)
                    cur["crash_rewind"] = False
                rows = conn.execute(
                    f"SELECT local_id, create_time, sort_seq, local_type, real_sender_id, "
                    f"message_content, WCDB_CT_message_content, packed_info_data FROM {tbl} "
                    f"WHERE local_id > ? ORDER BY local_id", (last,)).fetchall()
                for lid, cts, ss, ltype, rsid, content, ctflag, pk in rows:
                    st["last_local_id"] = max(st.get("last_local_id", 0), lid)
                    if sr is not None and rsid == sr:
                        continue
                    # 4.x 类型字段高位带标志位（如 0x500000031 的低 32 位才是 49）——按掩码取基类型
                    ltype = ltype & 0xFFFFFFFF
                    image_path = None
                    if ltype == 3:
                        try:
                            import wechat_bridge_imgdec as imdec
                            fmd5 = imdec.packed_md5(pk or b"")
                            chat_md5 = tbl[4:]
                            att_root = os.path.join(os.path.dirname(db_dir), "msg", "attach")
                            # 12-22 W57：主图 dat 可能是解不开的新加密变体——按 原> _h> _t
                            # 逐个尝试，原图失败自动落缩略图（有图有描述优于纯占位符）
                            变体 = imdec.find_dat_all(att_root, chat_md5, fmd5) if fmd5 else []
                            if not 变体:
                                # dat 可能比消息入库晚 1-2 秒落盘（写盘竞态）：等 2 秒重找一次
                                time.sleep(2)
                                变体 = imdec.find_dat_all(att_root, chat_md5, fmd5) if fmd5 else []
                            for dat in 变体:
                                r = imdec.decode_dat(dat, SELF_WXID)
                                if r:
                                    ext, data = r
                                    os.makedirs("/tmp/wxbridge/img", exist_ok=True)
                                    后缀 = "_t" if dat.endswith("_t.dat") else ("_h" if dat.endswith("_h.dat") else "")
                                    image_path = f"/tmp/wxbridge/img/{chat_md5[:10]}_{lid}{后缀}.{ext}"
                                    with open(image_path, "wb") as f:
                                        f.write(data)
                                    break
                                    with open(image_path, "wb") as f:
                                        f.write(data)
                        except Exception as e2:
                            log("图片解码失败 lid=%s:" % lid, repr(e2))
                    elif ltype == 47:
                        try:
                            xml = _decompress(content, ctflag) or ""
                            mu = re.search(r'md5="([0-9a-f]{32})"', xml)
                            cu = re.search(r'cdnurl\s*=\s*"([^"]+)"', xml)
                            if cu:
                                url = cu.group(1).replace("&amp;", "&")
                                md5s = mu.group(1) if mu else hashlib.md5(url.encode()).hexdigest()
                                os.makedirs("/tmp/wxbridge/img", exist_ok=True)
                                dst = "/tmp/wxbridge/img/" + md5s[:12] + ".bin"
                                r2 = subprocess.run(["curl", "-s", "-m", "20", "-o", dst, url],
                                                    capture_output=True, timeout=25)
                                if r2.returncode == 0 and os.path.exists(dst) and os.path.getsize(dst) > 100:
                                    head = open(dst, "rb").read(12)
                                    ext = ("png" if head[:4] == b"\x89PNG" else
                                           "jpg" if head[:2] == b"\xff\xd8" else
                                           "gif" if head[:3] == b"GIF" else
                                           "webp" if head[:4] == b"RIFF" else "bin")
                                    final = "/tmp/wxbridge/img/" + md5s[:12] + "." + ext
                                    os.replace(dst, final)
                                    if ext != "bin":
                                        image_path = final
                        except Exception as e3:
                            log("表情下载失败 lid=%s:" % lid, repr(e3))
                    elif ltype == 43:
                        # 视频消息（12-23 W67）：明文 MP4 在 msg/video/<YYYY-MM>/<id>.mp4，
                        # 按 mtime 与消息时刻（±120s）匹配；抽 3 帧（开头/中点/临近尾）横排合一
                        try:
                            xml43 = _decompress(content, ctflag) or ""
                            时长 = float(re.search(r'playlength="(\d+)"', xml43).group(1)) if 'playlength="' in xml43 else 0.0
                            年月 = datetime.datetime.fromtimestamp(ct).strftime("%Y-%m")
                            vdir = os.path.join(os.path.dirname(db_dir), "msg", "video", 年月)
                            候选 = None
                            for f in os.listdir(vdir):
                                p2 = os.path.join(vdir, f)
                                if f.endswith(".mp4") and abs(os.path.getmtime(p2) - ct) < 120:
                                    候选 = p2
                                    break
                            if 候选:
                                os.makedirs("/tmp/wxbridge/img", exist_ok=True)
                                帧们 = []
                                for i, ss in enumerate((0.1, max(0.1, 时长 / 2), max(0.1, 时长 - 0.3))):
                                    f2 = f"/tmp/wxbridge/img/vid_{lid}_{i}.jpg"
                                    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-ss", str(ss),
                                                    "-i", 候选, "-frames:v", "1", "-q:v", "3", f2],
                                                   capture_output=True, timeout=30)
                                    if os.path.exists(f2):
                                        帧们.append(f2)
                                if 帧们:
                                    三联 = f"/tmp/wxbridge/img/vid_{lid}_3f.jpg"
                                    输入, 滤镜 = [], ""
                                    for i, f2 in enumerate(帧们):
                                        输入 += ["-i", f2]
                                        滤镜 += f"[{i}:v]"
                                    滤镜 += f"hstack=inputs={len(帧们)}"
                                    subprocess.run(["ffmpeg", "-y", "-loglevel", "error"] + 输入 +
                                                   ["-filter_complex", 滤镜, "-frames:v", "1",
                                                    "-q:v", "3", 三联], capture_output=True, timeout=30)
                                    if os.path.exists(三联):
                                        image_path = 三联
                        except Exception as e4:
                            log("视频抽帧失败 lid=%s:" % lid, repr(e4))
                    text = _text_for(ltype, content, ctflag)
                    if ltype == 49 and image_path is None:
                        # 文件消息（appmsg type=6，12-23 W67）：附件明文存 msg/file/<YYYY-MM>/，
                        # 复制到掌柜工作区 assets/，正文带路径交付；未下载则明确提示
                        try:
                            xml49 = _decompress(content, ctflag) or ""
                            if "<type>6</type>" in xml49 and "<title>" in xml49:
                                标题 = xml49.split("<title>")[1].split("</title>")[0].strip()
                                年月 = datetime.datetime.fromtimestamp(ct).strftime("%Y-%m")
                                附件源 = os.path.join(os.path.dirname(db_dir), "msg", "file", 年月, 标题)
                                if os.path.isfile(附件源):
                                    assets = "/Users/leon/.dsh/bot/workspace/assets"
                                    os.makedirs(assets, exist_ok=True)
                                    import shutil
                                    目标 = os.path.join(assets, 标题)
                                    shutil.copyfile(附件源, 目标)
                                    text = f"📎 收到文件：{标题}（已存 {目标}，掌柜可直接读取）"
                                else:
                                    text = f"📎 收到文件：{标题}（文件尚未下载到本地，主人点开下载后下轮自动补存）"
                        except Exception as e6:
                            log("文件消息处理失败 lid=%s:" % lid, repr(e6))
                    if not text:
                        text = "（发来一张图片）" if image_path else ""
                    if not text and not image_path:
                        continue
                    username = n2i.get(rsid, "")
                    sender_un = n2i.get(rsid, "")
                    chat_user = _chat_username(tbl)
                    title = names.get(chat_user) or names.get(chat_user.split("@")[0] if chat_user else "") or tbl[4:12]
                    is_group = chat_user.endswith("@chatroom")
                    sender = (names.get(sender_un) or sender_un or "群里的人") if is_group else title
                    out.append({"table": tbl, "chat": tbl[4:], "title": title,
                                "is_group": is_group, "local_id": lid, "create_time": cts,
                                "sort_seq": ss, "type": ltype, "sender": sender,
                                "text": text, "len": len(text), "image_path": image_path})
            cur["v"] = CURSOR_V
            cur["last_poll"] = now
            _save_cursor(cur)
            if baseline:
                log("基线已建立（不回放历史）")
            return out
        finally:
            try:
                conn.close()
            except Exception:
                pass
    except Exception as e:
        log("db_poll 异常:", repr(e))
        return None


def _chat_username(tbl):
    """Msg_<md5(username)> → 需反查 username；由 SessionTable 缓存反查（启动时建）。"""
    return _CHAT_MAP.get(tbl[4:], "")


_CHAT_MAP = {}


def load_chat_map(log=None):
    """SessionTable: username 列表 → md5 → username（供表名反查）。"""
    log = log or _log
    try:
        with open(KEYS_FILE, encoding="utf-8") as f:
            keys = json.load(f)
        ent = keys.get("session/session.db")
        if not ent:
            return
        plain = _decrypt_rel(keys["_db_dir"], "session/session.db", ent["enc_key"], "session")
        c = sqlite3.connect(f"file:{plain}?mode=ro", uri=True)
        for (un,) in c.execute("SELECT username FROM SessionTable"):
            _CHAT_MAP[hashlib.md5(str(un).encode()).hexdigest()] = str(un)
        c.close()
        log("会话→表名映射：%d 条" % len(_CHAT_MAP))
    except Exception as e:
        log("会话映射失败:", repr(e))


def _load_cursor():
    try:
        with open(CURSOR_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _save_cursor(cur):
    tmp = CURSOR_FILE + ".tmp"
    os.makedirs(os.path.dirname(CURSOR_FILE), exist_ok=True)
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cur, f, ensure_ascii=False)
    os.replace(tmp, CURSOR_FILE)


def confirm_self_text(fragment: str, since_ts: float) -> bool:
    """发送送达确认：库内查自发消息是否含给定文本片段（时间窗 60s 容差）。
    OCR 发送验证在窗口非前台时误判高发，以库内自发记录为送达凭据。"""
    try:
        with open(KEYS_FILE, encoding="utf-8") as f:
            keys = json.load(f)
        db_dir = keys["_db_dir"]
        plain = _decrypt_rel(db_dir, REL, keys[REL]["enc_key"], "confirm")
        conn = sqlite3.connect(f"file:{plain}?mode=ro", uri=True)
        try:
            if _state.get("self_rowid") is None:
                for rid, un in conn.execute("SELECT rowid, user_name FROM Name2Id"):
                    if str(un) == SELF_WXID:
                        _state["self_rowid"] = rid
                        break
            sr = _state.get("self_rowid")
            if sr is None:
                return False
            frag = "".join(str(fragment).split())[:24]
            if not frag:
                return False
            tables = [r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'Msg_%'")]
            for tbl in tables:
                for (content, flag) in conn.execute(
                        f"SELECT message_content, WCDB_CT_message_content FROM {tbl} "
                        f"WHERE real_sender_id=? AND create_time>=?",
                        # W70：60s 窗口在「每 60s 重试一次的未确认循环」下结构性失效——
                        # 上一条刚好出窗、本次落库 4s 又追不上，13 连 False 实锤。放宽到 300s。
                        (sr, int(since_ts) - 300)):
                    c = _decompress(content, flag) or ""
                    if frag in "".join(c.split()):
                        return True
            return False
        finally:
            try:
                conn.close()
            except Exception:
                pass
    except Exception as e:
        _log("confirm_self_text 异常:", repr(e))
        return False


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--selftest", nargs=3, metavar=("ENC_DB", "KEY_HEX", "TABLE"))
    ap.add_argument("--cursor", type=int, default=0)
    ap.add_argument("--live", action="store_true", help="对真库跑一轮（只读）")
    a = ap.parse_args()
    if a.selftest:
        os.makedirs(CLONE_DIR, exist_ok=True)
        plain = os.path.join(CLONE_DIR, "selftest_plain.db")
        info = wr.replay(a.selftest[0], bytes.fromhex(a.selftest[1]), plain)
        c = sqlite3.connect(f"file:{plain}?mode=ro", uri=True)
        rows = c.execute(f"SELECT local_id, local_type, real_sender_id, message_content FROM {a.selftest[2]} "
                         f"WHERE local_id > ? ORDER BY local_id", (a.cursor,)).fetchall()
        c.close()
        for lid, lt, rs, ct in rows:
            print("  new:", lid, lt, "len", len(str(ct)), repr(str(ct)[:20]))
        print("SELFTEST new =", len(rows), "| replay", info.get("overlay"), "页覆盖")
    if a.live:
        load_chat_map()
        res = db_poll(log=_log, force=True)
        print("live:", res if not isinstance(res, list) else "%d 条新消息" % len(res))
        for m in (res if isinstance(res, list) else [])[:5]:
            print("  ", m["title"][:12], m["type"], m["len"], m["sender"][:12])
