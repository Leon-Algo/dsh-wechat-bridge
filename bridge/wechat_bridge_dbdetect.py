#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""wechat_bridge_dbdetect.py — 只读解密数据库检测层（P3a-M2）

设计要点（Phase 2 实证输入）：
  - 触发：双 mtime(.db/.db-wal) 变化 + 1.5s 防抖；force 兜底轮询由调用方控频
  - 采集：cp -c(APFS clone) 三件套到 /tmp 副本，wal_replay 重演（0 帧无害），绝不碰原库
  - 增量：水位线 local_id（每 Msg 表独立游标）；崩溃恢复=游标回退 50 行重放+去重
  - 方向：real_sender_id → Name2Id.rowid → username；==SELF_WXID 即自发（跳过）
  - 正文：WCDB_CT_message_content==4 → zstd 解压；local_type==1 文本优先
  - 看门狗：sqlite_master 哈希失配 → fallback=True（上层回退 OCR 并告警）
  - 看门狗语义：本模块绝不向调用方抛异常，异常一律返回 None 由上层计数
"""
import hashlib
import json
import os
import shutil
import sqlite3
import time

HERE = os.path.dirname(os.path.abspath(__file__))
import sys
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import wal_replay_macos as wr  # noqa: E402

try:
    import zstandard
except ImportError:
    zstandard = None

KEYS_FILE = "/Users/leon/.wxq/all_keys.json"
CURSOR_FILE = "/Users/leon/.dsh/wx-mac-bridge/db_cursor.json"
CLONE_DIR = "/tmp/wxbridge/dbclone"
REL = "message/message_0.db"
SELF_WXID = "wxid_w8syjtioi80q29"     # 19 位本体；容器目录名的 _109e 是实例后缀，勿用
DEBOUNCE = 1.5
CRASH_REWIND = 50
_TEXT_TYPES = {1}


def _log(*a):
    try:
        print("[dbdetect]", *a, flush=True)
    except Exception:
        pass


def _load_keys():
    with open(KEYS_FILE, encoding="utf-8") as f:
        keys = json.load(f)
    return keys[REL]["enc_key"], keys.get("_db_dir")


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


def _schema_md5(path):
    try:
        c = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        rows = c.execute("SELECT name, sql FROM sqlite_master ORDER BY name").fetchall()
        c.close()
        return hashlib.md5(repr(rows).encode()).hexdigest()
    except Exception as e:
        _log("schema_md5 失败:", e)
        return None


def _mtime_pair(db):
    wal = db + "-wal"
    try:
        return (os.stat(db).st_mtime, os.stat(wal).st_mtime if os.path.exists(wal) else 0)
    except OSError:
        return None


def _clone_trio(src_db):
    """APFS clone 三件套 db+wal+shm 到固定 /tmp 目录（只读源）。"""
    os.makedirs(CLONE_DIR, exist_ok=True)
    dst = os.path.join(CLONE_DIR, os.path.basename(src_db))
    for suf in ("", "-wal", "-shm"):
        s, d = src_db + suf, dst + suf
        if os.path.exists(s):
            shutil.copyfile(s, d) if not _try_clone(s, d) else None
    return dst


def _try_clone(s, d):
    try:
        import subprocess
        r = subprocess.run(["cp", "-c", s, d], capture_output=True, timeout=10)
        return r.returncode == 0
    except Exception:
        try:
            shutil.copyfile(s, d)
            return True
        except Exception:
            return False


def _decompress(content, flag):
    if flag and flag > 0 and content:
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


_state = {"mtime": None, "last_force": 0.0, "self_rowid": None}


def db_poll(log=None, force=False):
    """一轮检测。返回: list[dict] 新消息 | [] 无新 | None 本轮失败 | {"fallback": True} 看门狗触发。"""
    log = log or _log
    global _state
    try:
        enc_key_hex, db_dir = _load_keys()
    except Exception as e:
        log("密钥读取失败:", e)
        return None
    src = os.path.join(db_dir, REL)
    mt = _mtime_pair(src)
    if mt is None:
        return None
    now = time.time()
    if not force and _state["mtime"] == mt and now - _state["last_force"] < 30.0:
        return []
    if not force and _state["mtime"] == mt:
        return []
    if _state["mtime"] == mt and now - _state["last_force"] < 30.0:
        return []
    _state["last_force"] = now
    _state["mtime"] = mt
    try:
        enc_key = bytes.fromhex(enc_key_hex)
        clone = _clone_trio(src)
        plain = os.path.join(CLONE_DIR, "plain_" + os.path.basename(src))
        info = wr.replay(clone, enc_key, plain)
        cur = _load_cursor()
        smd5 = _schema_md5(plain)
        prev_md5 = cur.get("schema_md5")
        if prev_md5 and smd5 and prev_md5 != smd5:
            log("⚠️ sqlite_master 哈希失配:", prev_md5, "->", smd5, "→ 建议回退 OCR")
            cur["fallback"] = True
            _save_cursor(cur)
            return {"fallback": True, "schema_md5": smd5}
        if smd5:
            cur["schema_md5"] = smd5

        conn = sqlite3.connect(f"file:{plain}?mode=ro", uri=True)
        try:
            # self rowid（缓存）
            if _state["self_rowid"] is None:
                for rid, un in conn.execute("SELECT rowid, user_name FROM Name2Id"):
                    if str(un) == SELF_WXID:
                        _state["self_rowid"] = rid
                        break
            sr = _state["self_rowid"]
            # 每表游标增量
            out = []
            tables = {r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'Msg_%'")}
            cur_t = cur.setdefault("tables", {})
            for tbl in sorted(tables):
                st = cur_t.setdefault(tbl, {"last_local_id": 0})
                last = st["last_local_id"]
                if cur.get("crash_rewind"):
                    last = max(0, last - CRASH_REWIND)
                    cur["crash_rewind"] = False
                seen = set()
                rows = conn.execute(
                    f"SELECT local_id, create_time, sort_seq, local_type, real_sender_id, "
                    f"message_content, WCDB_CT_message_content FROM {tbl} "
                    f"WHERE local_id > ? ORDER BY local_id", (last,)).fetchall()
                for lid, cts, ss, ltype, rsid, content, ctflag in rows:
                    if (tbl, lid) in seen:
                        continue
                    seen.add((tbl, lid))
                    if ltype not in _TEXT_TYPES:
                        continue
                    if sr is not None and rsid == sr:
                        continue  # 自发
                    text = _decompress(content, ctflag)
                    out.append({"table": tbl, "chat": tbl[4:], "local_id": lid,
                                "create_time": cts, "sort_seq": ss, "type": ltype,
                                "sender_rowid": rsid, "text": text, "len": len(text or "")})
                    st["last_local_id"] = max(st["last_local_id"], lid)
            cur.setdefault("tables", {}).update(cur_t)
            cur["last_poll"] = now
            _save_cursor(cur)
            try:
                conn.close()
            except Exception:
                pass
            return out
        finally:
            try:
                conn.close()
            except Exception:
                pass
    except Exception as e:
        log("db_poll 异常:", repr(e))
        return None


def selftest(enc_db, key_hex, table, cursor_local_id):
    """合成增量自检：对给定加密库+帧，用游标 cursor_local_id 跑增量，返回新消息列表。"""
    global _state
    _state = {"mtime": None, "last_force": 0.0, "self_rowid": None}
    os.makedirs(CLONE_DIR, exist_ok=True)
    plain = os.path.join(CLONE_DIR, "selftest_plain.db")
    info = wr.replay(enc_db, bytes.fromhex(key_hex), plain)
    conn = sqlite3.connect(f"file:{plain}?mode=ro", uri=True)
    rows = conn.execute(
        f"SELECT local_id, create_time, sort_seq, local_type, real_sender_id, "
        f"message_content, WCDB_CT_message_content FROM {table} "
        f"WHERE local_id > ? ORDER BY local_id", (cursor_local_id,)).fetchall()
    conn.close()
    out = []
    for lid, cts, ss, ltype, rsid, content, ctflag in rows:
        if ltype not in _TEXT_TYPES:
            continue
        out.append({"local_id": lid, "type": ltype, "sender_rowid": rsid,
                    "text": _decompress(content, ctflag), "len": len(_decompress(content, ctflag))})
    return {"replay": info, "new": out}


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--selftest", nargs=3, metavar=("ENC_DB", "KEY_HEX", "TABLE"))
    ap.add_argument("--cursor", type=int, default=0)
    a = ap.parse_args()
    if a.selftest:
        r = selftest(a.selftest[0], a.selftest[1], a.selftest[2], a.cursor)
        print("replay:", r["replay"])
        for m in r["new"]:
            print("  new:", m["local_id"], m["type"], "len", m["len"], repr(m["text"][:20]))
        print("SELFTEST new =", len(r["new"]))
