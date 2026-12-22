#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""wechat_bridge_imgdec.py — WXGF-V2 dat 图片解码器（只读，产物落调用方指定路径）

配方（2026-12-09 实战验证）：
  - 文件 = 15B 明文头 + AES-128-ECB 主体 + 尾部余数（raw，逐字节 XOR uin&0xff）
  - key = md5(str(uin) + wxid)[:16] 的 ASCII 字节；uin 取 kvcomm/key_<uin>_*.statistic 文件名
  - 解密产物内嵌完整图：JPEG(SOI..EOI) / PNG(签名..IEND) / RIFF(WEBP)，提取第一个完整图
"""
import glob
import hashlib
import os
import re

UIN_FILE_GLOB = ("/Users/leon/Library/Containers/com.tencent.xinWeChat/Data/Documents/"
                 "app_data/net/kvcomm/key_*_*.statistic")
_uin_cache = {"v": None}


def get_uin():
    if _uin_cache["v"]:
        return _uin_cache["v"]
    for f in sorted(glob.glob(UIN_FILE_GLOB)):
        base = os.path.basename(f).split("_")
        if len(base) >= 2 and base[0] == "key" and base[1].isdigit():
            _uin_cache["v"] = base[1]
            return _uin_cache["v"]
    return None


def decode_dat(path: str, wxid: str):
    """解密一个 .dat → (ext, clean_bytes) | None。"""
    uin = get_uin()
    if not uin:
        return None
    blob = open(path, "rb").read()
    if len(blob) < 31 or blob[:2] != b"\x07\x08":
        return None
    body = blob[15:]
    aligned = body[: len(body) - len(body) % 16]
    tail = body[len(aligned):]
    key = hashlib.md5((uin + wxid).encode()).hexdigest()[:16].encode()
    out = AES_ecb(key, aligned) + bytes(b ^ (int(uin) & 0xFF) for b in tail)
    return extract_image(out)


def AES_ecb(key: bytes, data: bytes) -> bytes:
    from Crypto.Cipher import AES
    return AES.new(key, AES.MODE_ECB).decrypt(data)


def extract_image(buf: bytes):
    i = buf.find(b"\xff\xd8\xff")
    if i >= 0:
        e = buf.rfind(b"\xff\xd9")
        if e > i + 100:
            return ("jpg", buf[i:e + 2])
    i = buf.find(b"\x89PNG\r\n\x1a\n")
    if i >= 0:
        e = buf.rfind(b"IEND")
        if e > i + 100:
            return ("png", buf[i:e + 8])
    i = buf.find(b"RIFF")
    if i >= 0 and len(buf) >= i + 12:
        size = int.from_bytes(buf[i + 4:i + 8], "little") + 8
        if 100 < size <= len(buf) - i:
            return ("webp", buf[i:i + size])
    return None


def find_dat(attach_root: str, chat_md5: str, file_md5: str):
    """按 会话md5/日期/Img/<文件md5> 变体 定位 dat：原图 > _h > _t。"""
    pats = []
    for suf in ("", "_h", "_t"):
        pats.append(os.path.join(attach_root, chat_md5, "*", "Img", file_md5 + suf + ".dat"))
    for pat in pats:
        hits = sorted(glob.glob(pat), key=os.path.getsize, reverse=True)
        if hits:
            return hits[0]
    return None


def packed_md5(pk: bytes):
    """packed_info_data 里 field4(0x22) 的文件 md5。12-22 实锤：4.x 部分消息该字段
    是「32 位 hex + 尾部杂字符」（如 90f6...b2X），直接整串当文件名会找不到 dat——
    提取其中 32 位 hex 才是 dat 文件名。这是图片「时好时坏只有占位符」的根因。"""
    i = 0
    while i + 2 <= len(pk):
        tag = pk[i]
        ln = pk[i + 1]
        if tag == 0x22 and ln >= 32:
            import re as _re
            value = pk[i + 2:i + 2 + ln].decode("ascii", "ignore")
            m = _re.search(r"[0-9a-f]{32}", value)
            return m.group(0) if m else value[:32]
        i += 2 + ln
    return ""


def find_dat_all(attach_root: str, chat_md5: str, file_md5: str):
    """按 原图 > _h > _t 返回**全部存在**的 dat 变体（decode 失败可逐个兜底）。"""
    m = re.search(r"[0-9a-f]{32}", str(file_md5) or "")
    if not m:
        return []
    file_md5 = m.group(0)
    pats = []
    for suf in ("", "_h", "_t"):
        pats.append(os.path.join(attach_root, chat_md5, "*", "Img", file_md5 + suf + ".dat"))
    hits = []
    for pat in pats:
        for p in sorted(glob.glob(pat), key=os.path.getsize, reverse=True):
            hits.append(p)
    return hits
