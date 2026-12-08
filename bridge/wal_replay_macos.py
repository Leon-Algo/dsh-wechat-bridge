#!/usr/bin/env python3
"""wal_replay_macos.py — 微信 4.x (WCDB/SQLCipher) 克隆库 -wal 帧重演器

红线: 只读克隆文件（绝不写原库）；明文产物只写调用方指定路径（约定 /tmp）。
原理: WAL 格式 = 32B 头 + N 帧（24B 帧头 + 一页数据）；帧合法性 = salt 匹配 + checksum 链连续；
     合并 = 取到最后一个 commit 帧、按 pgno 后帧覆盖前帧、解密后覆盖到解密主库上；
     收尾 = 修正 header 页数(28)/change counter(24)/version-valid-for(92)。

用法:
  import wal_replay_macos as wr
  info = wr.replay(clone_db_path, enc_key_bytes, out_plain_path)
CLI:
  python3 wal_replay_macos.py <clone_db> <enc_key_hex> <out_plain_path>
"""
import os
import struct
import sys

PAGE_SZ = 4096
WAL_HDR = 32
FRAME_HDR = 24
MAGICS = (0x377F0682, 0x377F0683)


def wal_checksum(data: bytes, s0: int, s1: int, big: bool):
    """WAL 官方 checksum 算法（大/小端由 magic 决定），返回 (s0, s1)。"""
    fmt = ">I" if big else "<I"
    n = len(data)
    for i in range(0, n - 7, 8):
        x0 = struct.unpack_from(fmt, data, i)[0]
        x1 = struct.unpack_from(fmt, data, i + 4)[0]
        s0 = (s0 + x0 + s1) & 0xFFFFFFFF
        s1 = (s1 + x1 + s0) & 0xFFFFFFFF
    return s0, s1


def parse_wal(wal_path: str):
    """解析 wal，返回 (有效帧列表, 元信息)。遇到 salt 不匹配或 checksum 断链即停（旧 checkpoint 残帧/撕裂尾）。"""
    with open(wal_path, "rb") as f:
        blob = f.read()
    if len(blob) < WAL_HDR:
        raise ValueError("wal too small")
    magic, _ver, psz, ckpt, s1, s2, c1, c2 = struct.unpack(">8I", blob[:WAL_HDR])
    if magic not in MAGICS:
        raise ValueError(f"bad magic {magic:#x}")
    big = magic == 0x377F0683
    if psz != PAGE_SZ:
        raise ValueError(f"page size {psz} != {PAGE_SZ}")
    frames = []
    off = WAL_HDR
    fsz = FRAME_HDR + psz
    ps0, ps1 = c1, c2
    while off + fsz <= len(blob):
        pgno, dbsize, fs1, fs2, fc1, fc2 = struct.unpack(">6I", blob[off:off + FRAME_HDR])
        if (fs1, fs2) != (s1, s2):
            break
        page = blob[off + FRAME_HDR:off + fsz]
        ns0, ns1 = wal_checksum(blob[off:off + 8] + page, ps0, ps1, big)
        if (ns0, ns1) != (fc1, fc2):
            break
        frames.append({"pgno": pgno, "dbsize": dbsize, "page": page})
        ps0, ps1 = ns0, ns1
        off += fsz
    meta = {
        "magic": hex(magic),
        "big_endian": big,
        "ckpt_seq": ckpt,
        "frames_total": (len(blob) - WAL_HDR) // fsz,
        "frames_valid": len(frames),
        "trailing_bytes": len(blob) - WAL_HDR - len(frames) * fsz,
    }
    return frames, meta


def replay(clone_db: str, enc_key: bytes, out_plain: str, decrypt_db=None, decrypt_page=None) -> dict:
    """解密主库 + 重演 wal → 明文 sqlite。返回合并信息 dict。"""
    if decrypt_db is None or decrypt_page is None:
        here = os.path.dirname(os.path.abspath(__file__))
        if here not in sys.path:
            sys.path.insert(0, here)
        import wcdb_key_tool_macos as base
        decrypt_db = base._decrypt_database
        decrypt_page = base._decrypt_page
    if not decrypt_db(clone_db, out_plain, enc_key):
        raise RuntimeError("main db decrypt failed")
    with open(out_plain, "rb") as f:
        buf = bytearray(f.read())
    main_pages = len(buf) // PAGE_SZ
    info = {"main_pages": main_pages, "wal": None, "final_pages": main_pages,
            "overlay": 0, "commits": 0}
    wal_path = clone_db + "-wal"
    if not os.path.isfile(wal_path) or os.path.getsize(wal_path) < WAL_HDR + FRAME_HDR:
        return info
    frames, meta = parse_wal(wal_path)
    info["wal"] = meta
    if not frames:
        return info
    last_commit = 0
    for i, fr in enumerate(frames):
        if fr["dbsize"] > 0:
            last_commit = i
    info["commits"] = sum(1 for fr in frames if fr["dbsize"] > 0)
    frames = frames[:last_commit + 1]
    dbz = frames[last_commit]["dbsize"]
    final_pages = dbz if dbz > main_pages else main_pages
    pagemap = {}
    for fr in frames:
        pagemap[fr["pgno"]] = fr["page"]
    if final_pages > main_pages:
        buf.extend(b"\x00" * PAGE_SZ * (final_pages - main_pages))
    for pgno in sorted(pagemap):
        if pgno > final_pages:
            continue
        off = (pgno - 1) * PAGE_SZ
        buf[off:off + PAGE_SZ] = decrypt_page(enc_key, pagemap[pgno], pgno)
        info["overlay"] += 1
    struct.pack_into(">I", buf, 28, final_pages)
    cc = struct.unpack_from(">I", buf, 24)[0] + 1
    struct.pack_into(">I", buf, 24, cc)
    struct.pack_into(">I", buf, 92, cc)
    with open(out_plain, "wb") as f:
        f.write(bytes(buf))
    info["final_pages"] = final_pages
    return info


if __name__ == "__main__":
    db, keyhex, out = sys.argv[1], sys.argv[2], sys.argv[3]
    print(replay(db, bytes.fromhex(keyhex), out))
