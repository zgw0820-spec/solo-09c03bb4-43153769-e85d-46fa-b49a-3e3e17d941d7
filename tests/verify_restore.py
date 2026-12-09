#!/usr/bin/env python3
"""回刷包制备功能的离线不变量与 HTTP 端到端验证。

覆盖任务要求：
  * 双包均为现有 Android sparse v1.0、块大小/逻辑长度相同；
  * 回刷包写入集合 == 试刷包 RAW/FILL 地址集合，字节 == 备份原字节；
  * 备份全零块（RAW 零负载 / FILL 0）也必须显式写出；
  * 备份 DONT_CARE 与试写相交时，报告第一个无法恢复块号，且不留成品；
  * 截断/结构错误/CRC 失败/布局不一致均报明原因；
  * 成品可被现有 app.sparse.parse_sparse 独立通过，参数与输入一致；
  * 512 MiB 逻辑长度、两份磁盘文件均 < 1 MiB 的夹具下语义正确且不展开镜像；
  * 真实 HTTP 服务（线程内）走 multipart 上传 / 作业 JSON / 下载 / 一次性接口。

用法（仓库根目录）：python3 -B tests/verify_restore.py
"""
from __future__ import annotations

import http.client
import json
import struct
import sys
import tempfile
import threading
import zlib
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import sparse as sp  # noqa: E402
from app import restore as rs  # noqa: E402

FAILURES: list[str] = []
CHECKS = 0


def check(cond: bool, label: str) -> None:
    global CHECKS
    CHECKS += 1
    if cond:
        print(f"  ok  {label}")
    else:
        FAILURES.append(label)
        print(f"  FAIL {label}")


def expect_error(fn, code: str, label: str, **detail_contains) -> sp.SparseError:
    try:
        fn()
    except sp.SparseError as e:
        check(e.code == code, f"{label}：错误码 {e.code} == {code}（{e.message[:70]}…）")
        for k, v in detail_contains.items():
            check(e.detail.get(k) == v, f"{label}：detail.{k}={e.detail.get(k)!r} == {v!r}")
        return e
    except Exception as e:  # noqa: BLE001
        check(False, f"{label}：抛出了非 SparseError {type(e).__name__}: {e}")
        raise
    else:
        check(False, f"{label}：应当抛出 {code}")
        return None  # type: ignore[return-value]


def write_tmp(dir_path: Path, name: str, data: bytes) -> Path:
    p = dir_path / name
    p.write_bytes(data)
    return p


def reconstruct_small(data: bytes) -> tuple[sp.SparseImage, bytes]:
    """小夹具专用：解成完整逻辑镜像（测试进程可承受）。"""
    img = sp.parse_sparse(data)
    out = bytearray(img.logical_size)
    for ch in img.chunks:
        s = ch.block_start * img.block_size
        L = ch.block_count * img.block_size
        if ch.ctype == sp.CHUNK_RAW:
            out[s:s + L] = data[ch.payload_offset:ch.payload_offset + ch.payload_len]
        elif ch.ctype == sp.CHUNK_FILL:
            out[s:s + L] = ch.fill * (L // 4)
    return img, bytes(out)


# ---------------------------------------------------------------------------
# 1. 示例对：成功语义全量核对
# ---------------------------------------------------------------------------

def test_demo_success(tmp: Path) -> None:
    print("\n[1] 内置成功示例对：生成 + 现有校验 + 逐块语义")
    backup_b, trial_b = rs.build_demo_pair(conflict=False)
    bp = write_tmp(tmp, "demo-backup.sparse", backup_b)
    tp = write_tmp(tmp, "demo-trial.sparse", trial_b)
    out = tmp / "restore.sparse"
    res = rs.build_restore_package(bp, tp, out)

    check(out.exists() and out.stat().st_size == res.output_size, "成品文件已落盘且尺寸一致")
    out_bytes = out.read_bytes()
    img = sp.parse_sparse(out_bytes)  # 现有 sparse 校验独立通过
    check(img.magic == sp.SPARSE_MAGIC, "成品 magic 正确")
    check(img.major == 1 and img.minor == 0, "成品版本 1.0")
    check(img.block_size == 4096 and img.total_blocks == 16, "成品块大小/块数与输入相同")
    check(img.logical_size == 65536, "成品逻辑长度 64 KiB 与输入相同")
    check(img.checksum_scheme == "logical-image-crc32",
          f"成品 CRC 方案={img.checksum_scheme}（标准逻辑镜像 CRC32）")
    check(img.image_checksum == zlib.crc32(reconstruct_small(out_bytes)[1]) & 0xFFFFFFFF,
          "成品头部 CRC32 == 其逻辑镜像 CRC32")

    _, blog = reconstruct_small(backup_b)
    ti, tlog = reconstruct_small(trial_b)
    oi, olog = reconstruct_small(out_bytes)
    blk = 4096
    n = 16
    trial_writes = {b for c in ti.chunks if c.ctype != sp.CHUNK_DONT_CARE
                    for b in range(c.block_start, c.block_start + c.block_count)}
    out_type = {b: c.ctype for c in oi.chunks
                for b in range(c.block_start, c.block_start + c.block_count)}

    bad = 0
    for b in range(n):
        if b in trial_writes:
            if out_type[b] == sp.CHUNK_DONT_CARE:
                print(f"    block {b}: 试刷写但回刷为 DONT_CARE"); bad += 1
            if olog[b * blk:(b + 1) * blk] != blog[b * blk:(b + 1) * blk]:
                print(f"    block {b}: 回刷字节与备份不一致"); bad += 1
        else:
            if out_type[b] != sp.CHUNK_DONT_CARE:
                print(f"    block {b}: 试刷跳过但回刷写了 {sp.chunk_type_name(out_type[b])}"); bad += 1
            if olog[b * blk:(b + 1) * blk] != b"\x00" * blk:
                print(f"    block {b}: 跳过地址未保持 DONT_CARE(零)"); bad += 1
    check(bad == 0, f"16 个块逐块语义全部正确（差异 {bad}）")
    check(trial_writes == {0, 1, 2, 3, 6, 7, 8, 9},
          f"试刷写集合 == {{0,1,2,3,6,7,8,9}}，实际 {sorted(trial_writes)}")

    # 全零原值必须显式写：块 0 备份 RAW 全零 -> 输出必须是 RAW 且负载全零
    c0 = oi.chunks[0]
    check(c0.block_start == 0 and c0.ctype == sp.CHUNK_RAW and c0.block_count == 1,
          "块 0（备份全零 RAW）在成品中为 RAW×1，未被合并/跳过")
    p0 = out_bytes[c0.payload_offset:c0.payload_offset + c0.payload_len]
    check(p0 == b"\x00" * 4096, "块 0 写出的 4096 字节原字节全零（原值全零也要写）")

    # 块 9 备份 FILL=0x00000000 -> 成品 FILL 零模式
    c9 = [c for c in oi.chunks if c.block_start == 9][0]
    check(c9.ctype == sp.CHUNK_FILL and c9.fill == b"\x00\x00\x00\x00"
          and c9.block_count == 1, "块 9（备份全零 FILL）在成品中为 FILL(0)×1")

    # 备份 FILL 模式原样带到成品
    c2 = [c for c in oi.chunks if c.block_start == 2][0]
    check(c2.ctype == sp.CHUNK_FILL and c2.fill == struct.pack("<I", 0x11223344)
          and c2.block_count == 2, "块 2..3 还原备份 FILL 0x11223344×2")
    c7 = [c for c in oi.chunks if c.block_start == 7][0]
    check(c7.ctype == sp.CHUNK_FILL and c7.fill == struct.pack("<I", 0xAABBCCDD)
          and c7.block_count == 2, "块 7..8 还原备份 FILL 0xAABBCCDD×2")

    # 重复构建字节一致（可重复下载）
    out2 = tmp / "restore2.sparse"
    res2 = rs.build_restore_package(bp, tp, out2)
    check(out2.read_bytes() == out_bytes and res2.output_crc32 == res.output_crc32,
          "同一对输入重复生成的回刷包逐字节一致")


# ---------------------------------------------------------------------------
# 2. 冲突示例：第一个无法恢复块号 + 无成品
# ---------------------------------------------------------------------------

def test_conflict_demo(tmp: Path) -> None:
    print("\n[2] DONT_CARE 冲突示例：定位第一个无法恢复块")
    backup_b, trial_b = rs.build_demo_pair(conflict=True)
    bp = write_tmp(tmp, "c-backup.sparse", backup_b)
    tp = write_tmp(tmp, "c-trial.sparse", trial_b)
    out = tmp / "conflict-restore.sparse"
    err = expect_error(
        lambda: rs.build_restore_package(bp, tp, out),
        "backup_dont_care", "冲突对构建",
        block_number=5, block_number_1based=6)
    if err:
        check("5" in err.message and "第 6 块" in err.message,
              "错误文案同时包含 0 基块号 5 与 1 基第 6 块")
    check(not out.exists() and not (tmp / "conflict-restore.sparse.tmp").exists(),
          "失败后不留成品文件或临时文件")


def test_first_unrecoverable_ordering(tmp: Path) -> None:
    print("\n[3] 自定义布局：第一个无法恢复块按升序定位")
    blk = 512
    n = 12
    marker = bytes((i * 13 + 1) & 0xFF for i in range(blk))
    # 备份：[0] RAW; [1,3] DC(3); [4,5] RAW(2); [6,11] DC(6)
    backup = rs.build_sparse_file(blk, n, [
        (sp.CHUNK_RAW, 1, marker),
        (sp.CHUNK_DONT_CARE, 3, None),
        (sp.CHUNK_RAW, 2, marker * 2),
        (sp.CHUNK_DONT_CARE, 6, None),
    ])
    # 试刷：写块 0（可恢复）、块 2（落入备份 DC[1,4)，首个冲突=2）、
    #       块 4..5（可恢复）、块 8（落入备份 DC[6,12)）
    trial = rs.build_sparse_file(blk, n, [
        (sp.CHUNK_RAW, 1, marker),
        (sp.CHUNK_RAW, 1, marker),   # 块 1 也写 -> 实际首个冲突应为 1
        (sp.CHUNK_DONT_CARE, 2, None),  # 块 2..3 跳过
        (sp.CHUNK_RAW, 2, marker * 2),  # 块 4..5
        (sp.CHUNK_DONT_CARE, 2, None),  # 块 6..7
        (sp.CHUNK_RAW, 1, marker),      # 块 8 冲突
        (sp.CHUNK_DONT_CARE, 3, None),  # 块 9..11
    ])
    bp = write_tmp(tmp, "o-backup.sparse", backup)
    tp = write_tmp(tmp, "o-trial.sparse", trial)
    err = expect_error(
        lambda: rs.build_restore_package(bp, tp, tmp / "o.out.sparse"),
        "backup_dont_care", "块 1 即冲突的布局",
        block_number=1, block_number_1based=2)
    check(err is not None and err.detail["backup_range"] == [1, 4],
          f"冲突明细备份区间 [1,4)，实际 {err.detail['backup_range'] if err else None}")


# ---------------------------------------------------------------------------
# 3. 输入错误路径（扫描器与构建器）
# ---------------------------------------------------------------------------

def test_input_errors(tmp: Path) -> None:
    print("\n[4] 截断 / 结构 / CRC 错误路径")
    sample = sp.build_sample()  # 7×4096，CRC 正确

    def scan_bytes(name: str, data: bytes, code: str, label: str):
        p = write_tmp(tmp, name, data)
        expect_error(lambda: rs.scan_sparse_file(p), code, label)

    scan_bytes("e-header20.sparse", sample[:20], "truncated_header", "头部截断到 20B")
    scan_bytes("e-empty.sparse", b"", "truncated_header", "空文件")
    scan_bytes("e-header27.sparse", sample[:27], "truncated_header", "头部截断到 27B")

    bad = bytearray(sample); bad[0:4] = struct.pack("<I", 0x12345678)
    scan_bytes("e-magic.sparse", bytes(bad), "bad_magic", "魔数错误")

    bad = bytearray(sample); struct.pack_into("<H", bad, 4, 2)
    scan_bytes("e-version.sparse", bytes(bad), "unsupported_version", "major=2")

    bad = bytearray(sample); struct.pack_into("<H", bad, 28, 0xCAC4)
    scan_bytes("e-type.sparse", bytes(bad), "unsupported_chunk_type", "未知块类型 0xCAC4")

    bad = bytearray(sample); struct.pack_into("<I", bad, 28 + 4 + 4, 999999)
    try:
        rs.scan_sparse_file(write_tmp(tmp, "e-totalsz.sparse", bytes(bad)))
        check(False, "坏 total_sz 应报错")
    except sp.SparseError as e:
        check(e.code in ("bad_chunk_size", "truncated_chunk"),
              f"坏 total_sz 错误码 {e.code}")

    bad = bytearray(sample); bad[100] ^= 0xFF
    scan_bytes("e-crc.sparse", bytes(bad), "crc_mismatch", "RAW 字节翻转导致 CRC 失败")

    bad = bytearray(sample); struct.pack_into("<I", bad, 24, 0xDEADBEEF)
    scan_bytes("e-crcfield.sparse", bytes(bad), "crc_mismatch", "头部 CRC 字段错误")

    bad = bytearray(sample); struct.pack_into("<I", bad, 24, 0)
    scan_bytes("e-crczero.sparse", bytes(bad), "checksum_missing", "CRC 字段为 0")

    scan_bytes("e-tail.sparse", sample + b"\x00", "trailing_bytes", "末尾多余字节")

    # 块头截断：保留头部 + 第一个块头的前 6 字节
    scan_bytes("e-chdr.sparse", sample[:28 + 6], "truncated_chunk_header", "块头截断")

    # 构建时任一输入坏都失败且无输出
    good_b, good_t = rs.build_demo_pair(False)
    bp = write_tmp(tmp, "err-b.sparse", good_b)
    tp_bad = write_tmp(tmp, "err-t-bad.sparse", good_t[:-50])
    expect_error(
        lambda: rs.build_restore_package(bp, tp_bad, tmp / "err-out.sparse"),
        "truncated_chunk", "试刷包尾部截断（少 50B）")
    check(not (tmp / "err-out.sparse").exists(), "输入错误时不产生成品")

    # 块大小不一致
    other_blk = rs.build_sparse_file(512, 16, [
        (sp.CHUNK_DONT_CARE, 16, None)])
    tp2 = write_tmp(tmp, "layout-blk.sparse", other_blk)
    expect_error(
        lambda: rs.build_restore_package(bp, tp2, tmp / "layout-out.sparse"),
        "layout_mismatch", "块大小 4096 vs 512")

    # 逻辑块数不一致（同块大小）
    other_n = rs.build_sparse_file(4096, 8, [
        (sp.CHUNK_DONT_CARE, 8, None)])
    tp3 = write_tmp(tmp, "layout-n.sparse", other_n)
    expect_error(
        lambda: rs.build_restore_package(bp, tp3, tmp / "layout-out2.sparse"),
        "layout_mismatch", "总块数 16 vs 8（逻辑长度不同）")


def test_scanner_equivalence(tmp: Path) -> None:
    print("\n[5] 流式扫描器与现有 parse_sparse 校验口径等价")
    packages = {
        "sample": sp.build_sample(),
        "demo-ok-backup": rs.build_demo_pair(False)[0],
        "demo-ok-trial": rs.build_demo_pair(False)[1],
        "demo-conflict-trial": rs.build_demo_pair(True)[1],
    }
    # 文件级 CRC 兼容包
    s = bytearray(sp.build_sample())
    fc = zlib.crc32(bytes(s[:24]))
    fc = zlib.crc32(b"\x00\x00\x00\x00", fc)
    fc = zlib.crc32(bytes(s[28:]), fc) & 0xFFFFFFFF
    struct.pack_into("<I", s, 24, fc)
    packages["file-crc-compat"] = bytes(s)

    for name, data in packages.items():
        p = write_tmp(tmp, f"eq-{name}.sparse", data)
        scan = rs.scan_sparse_file(p)
        img = sp.parse_sparse(data)
        check(scan.block_size == img.block_size and scan.total_blocks == img.total_blocks
              and scan.total_chunks == img.total_chunks
              and scan.image_checksum == img.image_checksum
              and scan.crc_logical == img.crc_logical
              and scan.checksum_scheme == img.checksum_scheme,
              f"{name}: 头部/CRC/方案一致（{scan.checksum_scheme}）")
        sc = [(c.ctype, c.block_start, c.block_count, c.fill) for c in scan.chunks]
        ic = [(c.ctype, c.block_start, c.block_count, c.fill) for c in img.chunks]
        check(sc == ic, f"{name}: 逐块类型/地址/块数/FILL 一致（{len(sc)} 块）")


# ---------------------------------------------------------------------------
# 4. 512 MiB 逻辑长度、磁盘 <1 MiB 的大夹具
# ---------------------------------------------------------------------------

def _marker(seed: int, size: int, tag: str) -> bytes:
    prefix = f"LARGE {tag} seed={seed} blk={size}\n".encode()
    buf = bytearray(size)
    buf[:len(prefix)] = prefix
    for i in range(len(prefix), size):
        buf[i] = (i * 31 + seed * 7 + (i >> 8)) & 0xFF
    return bytes(buf)


def build_large_pair(blk: int = 4096, n: int = 131072) -> tuple[bytes, bytes]:
    """n*blk = 512 MiB；两份 sparse 文件均仅约 16 KiB（大块靠 DC/FILL 计数）。"""
    assert n * blk == 512 * 1024 * 1024
    zero = b"\x00" * blk
    m1 = _marker(0xA1, blk, "backup-block-1")
    m2 = _marker(0xB2, blk, "backup-block-64098")
    p1 = struct.pack("<I", 0x11223344)
    p2 = struct.pack("<I", 0xAABBCCDD)
    # 覆盖：1(zero@0)+1(m1@1)+4096(FILL@2)+60000(DC@4098)+2(RAW@64098)=64100
    tail = n - 64100  # 66972 块 FILL 到结尾
    backup = rs.build_sparse_file(blk, n, [
        (sp.CHUNK_RAW, 1, zero),
        (sp.CHUNK_RAW, 1, m1),
        (sp.CHUNK_FILL, 4096, p1),
        (sp.CHUNK_DONT_CARE, 60000, None),
        (sp.CHUNK_RAW, 2, m2 * 2),
        (sp.CHUNK_FILL, tail, p2),
    ])
    t1 = _marker(0xC1, blk, "trial-raw-0")
    t2 = _marker(0xC2, blk, "trial-raw-64098")
    trial = rs.build_sparse_file(blk, n, [
        (sp.CHUNK_RAW, 2, t1 * 2),                 # 0..1 写备份 RAW 区
        (sp.CHUNK_FILL, 4096, struct.pack("<I", 0xDEADBEEF)),  # 2..4097
        (sp.CHUNK_DONT_CARE, 60000, None),         # 4098..64097 跳过备份 DC
        (sp.CHUNK_RAW, 2, t2 * 2),                 # 64098..64099
        (sp.CHUNK_FILL, tail, struct.pack("<I", 0xCAFEBABE)),  # 64100..end
    ])
    return backup, trial


def test_large_logical(tmp: Path) -> None:
    print("\n[6] 512 MiB 逻辑长度 / 输入 <1 MiB 大夹具（流式 + 语义抽样）")
    backup_b, trial_b = build_large_pair()
    check(len(backup_b) < 1024 * 1024, f"备份磁盘大小 {len(backup_b)} B < 1 MiB")
    check(len(trial_b) < 1024 * 1024, f"试刷包磁盘大小 {len(trial_b)} B < 1 MiB")

    bp = write_tmp(tmp, "large-backup.sparse", backup_b)
    tp = write_tmp(tmp, "large-trial.sparse", trial_b)
    out = tmp / "large-restore.sparse"
    res = rs.build_restore_package(bp, tp, out)
    check(res.output_size < 1024 * 1024, f"回刷包磁盘大小 {res.output_size} B < 1 MiB")
    check(res.output_scan.block_size == 4096 and res.output_scan.total_blocks == 131072,
          "成品块大小 4096、总块数 131072（逻辑 512 MiB）")
    check(res.write_blocks == 2 + 4096 + 2 + 66972,
          f"试写块数 {res.write_blocks} == 71072")

    out_bytes = out.read_bytes()
    img = sp.parse_sparse(out_bytes)  # 现有校验（增量 CRC，不展开镜像）
    check(img.checksum_scheme == "logical-image-crc32", "大成品通过现有 parse_sparse 且 CRC 正确")
    check(img.total_blocks == 131072 and img.block_size == 4096, "大成品参数一致")

    bscan = rs.scan_sparse_file(bp)
    oscan = rs.scan_sparse_file(out)

    def backup_block_bytes(block: int) -> bytes:
        for c in bscan.chunks:
            if c.block_start <= block < c.block_start + c.block_count:
                off = c.payload_offset + (block - c.block_start) * bscan.block_size
                if c.ctype == sp.CHUNK_RAW:
                    with open(bp, "rb") as f:
                        f.seek(off)
                        return f.read(bscan.block_size)
                if c.ctype == sp.CHUNK_FILL:
                    return c.fill * (bscan.block_size // 4)
                raise AssertionError("backup DC block")
        raise AssertionError("block not covered")

    def output_chunk_at(block: int) -> sp.Chunk:
        for c in img.chunks:
            if c.block_start <= block < c.block_start + c.block_count:
                return c
        raise AssertionError("output block not covered")

    # 块 0：备份全零 RAW -> 成品 RAW 零负载
    c0 = output_chunk_at(0)
    check(c0.ctype == sp.CHUNK_RAW and c0.block_count == 1, "大块 0 成品为 RAW×1")
    p0 = out_bytes[c0.payload_offset:c0.payload_offset + 4096]
    check(p0 == b"\x00" * 4096 and p0 == backup_block_bytes(0), "大块 0 回写备份全零字节")
    # 块 1：备份 marker RAW 逐字节一致
    c1 = output_chunk_at(1)
    check(c1.ctype == sp.CHUNK_RAW, "大块 1 成品为 RAW")
    p1 = out_bytes[c1.payload_offset:c1.payload_offset + 4096]
    check(p1 == backup_block_bytes(1) == _marker(0xA1, 4096, "backup-block-1"),
          "大块 1 与备份 RAW 逐字节一致")
    # 块 2 与块 4097（FILL P1 两端）：成品 FILL 模式为备份 P1
    for blk in (2, 4097):
        c = output_chunk_at(blk)
        check(c.ctype == sp.CHUNK_FILL and c.fill == struct.pack("<I", 0x11223344),
              f"大块 {blk} 成品 FILL 还原备份 P1")
    # 块 4098（备份/试刷同为 DC 起点）：成品 DONT_CARE
    c4098 = output_chunk_at(4098)
    check(c4098.ctype == sp.CHUNK_DONT_CARE, "大块 4098（DC 区间）成品 DONT_CARE 跳过")
    # 块 64099：备份 RAW marker B 第二块
    c64099 = output_chunk_at(64099)
    check(c64099.ctype == sp.CHUNK_RAW, "大块 64099 成品为 RAW")
    p = out_bytes[c64099.payload_offset:c64099.payload_offset + 4096]
    check(p == backup_block_bytes(64099), "大块 64099 与备份 RAW 逐字节一致")
    # 块 100000（尾部大 FILL P2 内）：成品 FILL P2
    c100k = output_chunk_at(100000)
    check(c100k.ctype == sp.CHUNK_FILL and c100k.fill == struct.pack("<I", 0xAABBCCDD),
          "大块 100000 成品 FILL 还原备份 P2（261 MiB 区间）")
    # 输出块序列连续覆盖到 131072
    cursor = 0
    for c in img.chunks:
        assert c.block_start == cursor
        cursor += c.block_count
    check(cursor == 131072, f"大成品块序列连续覆盖 {cursor} 块")


# ---------------------------------------------------------------------------
# 5. 真实 HTTP 端到端（线程内起服务）
# ---------------------------------------------------------------------------

def build_multipart(fields: list[tuple[str, str | None, bytes]]) -> tuple[bytes, str]:
    boundary = "----verifyRestoreBoundary0xED26FF3A"
    buf = bytearray()
    for name, filename, data in fields:
        buf += f"--{boundary}\r\n".encode()
        disp = f'Content-Disposition: form-data; name="{name}"'
        if filename is not None:
            disp += f'; filename="{filename}"'
        buf += (disp + "\r\n").encode("utf-8")
        buf += b"Content-Type: application/octet-stream\r\n\r\n"
        buf += data
        buf += b"\r\n"
    buf += f"--{boundary}--\r\n".encode()
    return bytes(buf), f"multipart/form-data; boundary={boundary}"


def http_request(port: int, method: str, path: str, body: bytes | None = None,
                 headers: dict | None = None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
    h = dict(headers or {})
    if body is not None:
        h.setdefault("Content-Length", str(len(body)))
    conn.request(method, path, body=body, headers=h)
    resp = conn.getresponse()
    data = resp.read()
    hdrs = {k.lower(): v for k, v in resp.getheaders()}
    conn.close()
    return resp.status, hdrs, data


def test_http_e2e(tmp: Path) -> None:
    print("\n[7] HTTP 端到端（线程内 ThreadingHTTPServer）")
    from app import server as srv

    data_dir = tmp / "http-data"
    data_dir.mkdir(parents=True, exist_ok=True)
    old_data_dir = srv.DATA_DIR
    srv.DATA_DIR = data_dir
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), srv.Handler)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        status, _, health = http_request(port, "GET", "/api/health")
        hj = json.loads(health)
        check(status == 200 and hj["ok"] and hj["restore_job_count"] == 0,
              "GET /api/health 200 且含 restore_job_count")

        status, _, page = http_request(port, "GET", "/")
        check(status == 200 and b"backupZone" in page and b"trialZone" in page
              and b"/static/restore.js" in page, "GET / 为双包回刷页面")
        status, _, split = http_request(port, "GET", "/split")
        check(status == 200 and b"app.js" in split and b"dropzone" in split,
              "GET /split 仍为原分卷页面")
        for asset in ("/static/restore.js", "/static/restore.css"):
            status, ctype, _ = http_request(port, "GET", asset)
            check(status == 200 and "javascript" in ctype.get("content-type", "")
                  or (asset.endswith(".css") and status == 200),
                  f"静态资源 {asset} 200")

        backup_b, trial_b = rs.build_demo_pair(False)

        # 主流程：字段名 backup/trial -> 作业 JSON -> 下载
        body, ct = build_multipart([
            ("backup", "station-backup.sparse", backup_b),
            ("trial", "station-trial.sparse", trial_b),
        ])
        status, _, raw = http_request(port, "POST", "/api/restore/jobs", body,
                                       {"Content-Type": ct})
        check(status == 200, f"POST /api/restore/jobs 200（实际 {status}）")
        job = json.loads(raw)
        jid = job["job_id"]
        check(jid.startswith("rst-") and job["backup"]["filename"] == "station-backup.sparse"
              and job["trial"]["filename"] == "station-trial.sparse",
              "作业 JSON 含 job_id 与原始文件名")
        check(job["restore"]["block_size"] == 4096
              and job["restore"]["total_blocks"] == 16
              and job["restore"]["checksum_valid"] is True,
              "作业 JSON 回刷元数据正确")

        status, dh, out = http_request(port, "GET", job["download_url"])
        check(status == 200 and dh.get("content-type", "").startswith("application/octet-stream"),
              "下载路由 200 application/octet-stream")
        check(dh.get("x-restore-block-size") == "4096"
              and dh.get("x-restore-total-blocks") == "16"
              and dh.get("x-restore-crc32") == f"0x{job['restore']['image_checksum'][2:]}",
              "下载响应头携带块参数与 CRC32")
        parsed = sp.parse_sparse(out)
        check(parsed.total_blocks == 16 and parsed.block_size == 4096
              and parsed.checksum_scheme == "logical-image-crc32",
              "HTTP 下载的回刷包通过现有 parse_sparse")
        check((data_dir / "restore-jobs" / jid / "restore.sparse").exists()
              and (data_dir / "restore-jobs" / jid / "backup.sparse").exists()
              and (data_dir / "restore-jobs" / jid / "trial.sparse").exists(),
              "作业目录落盘 backup.sparse / trial.sparse / restore.sparse")

        # 作业详情与列表
        status, _, jraw = http_request(port, "GET", f"/api/restore/jobs/{jid}")
        check(status == 200 and json.loads(jraw)["job_id"] == jid, "GET 作业详情 200")
        status, _, lraw = http_request(port, "GET", "/api/restore/jobs")
        check(status == 200 and len(json.loads(lraw)["jobs"]) >= 1, "GET 作业列表")

        # 冲突 -> 400 JSON，且无下载
        cb, ct2 = rs.build_demo_pair(True)
        body, ct = build_multipart([
            ("backup", "conf-backup.sparse", cb),
            ("trial", "conf-trial.sparse", ct2),
        ])
        status, _, raw = http_request(port, "POST", "/api/restore/jobs", body,
                                      {"Content-Type": ct})
        check(status == 400, f"冲突 POST 返回 400（实际 {status}）")
        err = json.loads(raw)["error"]
        check(err["code"] == "backup_dont_care"
              and err["detail"]["block_number"] == 5
              and err["detail"]["block_number_1based"] == 6,
              "HTTP 冲突错误含第一个无法恢复块号 5/第 6 块")

        # 截断 -> 400 且报码
        body, ct = build_multipart([
            ("backup", "trunc.sparse", backup_b[:60]),
            ("trial", "t.sparse", trial_b),
        ])
        status, _, raw = http_request(port, "POST", "/api/restore/jobs", body,
                                      {"Content-Type": ct})
        check(status == 400 and json.loads(raw)["error"]["code"]
              in ("truncated_header", "truncated_chunk_header", "truncated_chunk"),
              f"HTTP 截断输入返回明确错误（status={status}）")

        # 字段名兜底：file1/file2 按顺序归类
        body, ct = build_multipart([
            ("file1", "first-is-backup.sparse", backup_b),
            ("file2", "second-is-trial.sparse", trial_b),
        ])
        status, _, raw = http_request(port, "POST", "/api/restore/jobs", body,
                                      {"Content-Type": ct})
        check(status == 200, f"非约定字段名按顺序兜底成功（status={status}）")
        j2 = json.loads(raw)
        check(j2["backup"]["filename"] == "first-is-backup.sparse"
              and j2["trial"]["filename"] == "second-is-trial.sparse",
              "顺序兜底正确识别备份/试刷")

        # 一次性接口直接回二进制
        body, ct = build_multipart([
            ("backup", "b.sparse", backup_b),
            ("trial", "t.sparse", trial_b),
        ])
        status, dh, out = http_request(port, "POST", "/api/restore", body,
                                       {"Content-Type": ct})
        check(status == 200 and dh.get("content-type", "").startswith("application/octet-stream"),
              "POST /api/restore 一次性返回二进制")
        check(sp.parse_sparse(out).total_blocks == 16, "一次性接口成品通过校验")

        # 缺文件
        body, ct = build_multipart([("backup", "b.sparse", backup_b)])
        status, _, raw = http_request(port, "POST", "/api/restore/jobs", body,
                                      {"Content-Type": ct})
        check(status == 400 and json.loads(raw)["error"]["code"] == "missing_files",
              "只传一个文件返回 missing_files")

        # 未知作业下载 404
        status, _, raw = http_request(port, "GET", "/api/restore/jobs/rst-nope/download")
        check(status == 404 and json.loads(raw)["error"]["code"] == "restore_job_not_found",
              "未知作业下载 404")

        # 样包接口
        status, _, sb = http_request(port, "GET", "/api/restore/sample/backup?case=ok")
        check(status == 200 and sp.parse_sparse(sb).total_blocks == 16, "示例备份接口")
        status, _, sc = http_request(port, "GET", "/api/restore/sample/trial?case=conflict")
        check(status == 200 and sp.parse_sparse(sc).total_blocks == 16, "冲突示例试刷接口")

        # 旧分卷 API 仍可用
        sample = sp.build_sample()
        body, ct = build_multipart([
            ("file", "sample.sparse", sample),
            ("limit", None, b"5000"),
        ])
        # 注意：limit 是普通字段（无 filename），build_multipart 也能编码
        status, _, raw = http_request(port, "POST", "/api/batches", body,
                                      {"Content-Type": ct})
        check(status == 200, f"旧 /api/batches 分卷接口仍 200（实际 {status}）")
        bid = json.loads(raw)["batch_id"]
        status, _, vol = http_request(port, "GET", f"/api/batches/{bid}/volumes/0/download")
        check(status == 200 and sp.parse_sparse(vol).total_blocks == 7,
              "旧分卷下载仍通过现有校验")
    finally:
        httpd.shutdown()
        httpd.server_close()
        srv.DATA_DIR = old_data_dir


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="verify-restore-") as td:
        tmp = Path(td)
        test_demo_success(tmp)
        test_conflict_demo(tmp)
        test_first_unrecoverable_ordering(tmp)
        test_input_errors(tmp)
        test_scanner_equivalence(tmp)
        test_large_logical(tmp)
        test_http_e2e(tmp)
    print(f"\n==== 回刷验证共 {CHECKS} 项检查，失败 {len(FAILURES)} 项 ====")
    if FAILURES:
        for f in FAILURES:
            print(" -", f)
        sys.exit(1)
    print("全部通过 ✅")
