#!/usr/bin/env python3
"""离线验证 app.sparse 的解析/CRC/分卷不变量与错误路径。

用法（在仓库根目录）：python3 tests/verify_split.py
"""
from __future__ import annotations

import struct
import sys
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import sparse as sp  # noqa: E402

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


def reconstruct(img: sp.SparseImage) -> bytes:
    """把 sparse 解成完整逻辑镜像（DONT_CARE 为零），仅供测试。"""
    out = bytearray(img.logical_size)
    for ch in img.chunks:
        start = ch.block_start * img.block_size
        length = ch.block_count * img.block_size
        if ch.ctype == sp.CHUNK_RAW:
            out[start:start + length] = img.data[
                ch.payload_offset:ch.payload_offset + ch.payload_len]
        elif ch.ctype == sp.CHUNK_FILL:
            out[start:start + length] = ch.fill * (length // 4)
        # DONT_CARE 保持零
    return bytes(out)


def verify_partition(orig: sp.SparseImage, limit: int, plans: list[sp.VolumePlan],
                     volumes: list[bytes]) -> None:
    check(len(plans) == len(volumes), f"[{limit}] 规划卷数 {len(plans)} == 渲染卷数 {len(volumes)}")
    covered_original: dict[int, int] = {}  # 原始块下标 -> 出现在哪个卷
    expected_logical = reconstruct(orig)

    for vi, (plan, raw) in enumerate(zip(plans, volumes)):
        check(len(raw) == plan.size, f"[L={limit} v{vi}] 渲染字节数 {len(raw)} == 规划尺寸 {plan.size}")
        check(len(raw) <= limit, f"[L={limit} v{vi}] 卷大小 {len(raw)} <= 上限 {limit}")

        vol = sp.parse_sparse(raw)  # 每卷必须自带合法 CRC 并通过校验
        check(vol.magic == sp.SPARSE_MAGIC, f"[L={limit} v{vi}] magic 正确")
        check(vol.major == 1 and vol.minor == 0, f"[L={limit} v{vi}] 版本 1.0")
        check(vol.block_size == orig.block_size, f"[L={limit} v{vi}] block_size 一致")
        check(vol.total_blocks == orig.total_blocks,
              f"[L={limit} v{vi}] 逻辑块数 {vol.total_blocks} == 原包 {orig.total_blocks}")
        check(vol.logical_size == orig.logical_size, f"[L={limit} v{vi}] 逻辑长度与原包一致")
        check(vol.total_chunks == plan.emitted_chunk_count,
              f"[L={limit} v{vi}] 卷头 total_chunks={vol.total_chunks} == 发射块数")

        # 卷内块序列必须从块 0 连续铺到 total_blocks
        cursor = 0
        for ch in vol.chunks:
            check(ch.block_start == cursor,
                  f"[L={limit} v{vi}] 块 {ch.index} 起始地址 {ch.block_start} == 游标 {cursor}")
            cursor += ch.block_count
        check(cursor == orig.total_blocks, f"[L={limit} v{vi}] 卷内块连续覆盖到 {cursor}")

        # 校验本卷逻辑镜像：本卷分到的原始块字节必须在原地址；其余位置为零
        vol_logical = reconstruct(vol)
        expect = bytearray(orig.logical_size)
        for k in range(plan.first_chunk, plan.last_chunk + 1):
            och = orig.chunks[k]
            s = och.block_start * orig.block_size
            length = och.block_count * orig.block_size
            expect[s:s + length] = expected_logical[s:s + length]
            if k in covered_original:
                check(False, f"[L={limit} v{vi}] 原始块 {k} 被重复分配到卷 {covered_original[k]}")
            covered_original[k] = vi
        check(vol_logical == bytes(expect),
              f"[L={limit} v{vi}] 逻辑镜像仅在本卷所属块地址上保留原字节，其余位置跳过(零)")

        # 原始块必须以相同类型/块数/保留值/负载出现在卷中，且地址一致
        orig_by_addr = {ch.block_start: ch for ch in orig.chunks}
        for ch in vol.chunks:
            if ch.ctype == sp.CHUNK_DONT_CARE and (
                    ch.block_start not in orig_by_addr
                    or orig_by_addr[ch.block_start].ctype != sp.CHUNK_DONT_CARE
                    or orig_by_addr[ch.block_start].block_count != ch.block_count):
                # 补齐块：允许；但若恰好与某个原始 DC 同地址同长度则视为原始块（下面统一核对）
                pass
        for k in range(plan.first_chunk, plan.last_chunk + 1):
            och = orig.chunks[k]
            matches = [c for c in vol.chunks
                       if c.block_start == och.block_start
                       and c.ctype == och.ctype
                       and c.block_count == och.block_count
                       and c.reserved == och.reserved]
            check(len(matches) == 1,
                  f"[L={limit} v{vi}] 原始块 #{k}({sp.chunk_type_name(och.ctype)} "
                  f"@block {och.block_start}) 在卷内原样保留且唯一")
            if matches:
                mc = matches[0]
                if och.ctype == sp.CHUNK_RAW:
                    check(vol.data[mc.payload_offset:mc.payload_offset + mc.payload_len]
                          == orig.data[och.payload_offset:och.payload_offset + och.payload_len],
                          f"[L={limit} v{vi}] 原始块 #{k} RAW 字节逐字节一致")
                elif och.ctype == sp.CHUNK_FILL:
                    check(mc.fill == och.fill, f"[L={limit} v{vi}] 原始块 #{k} FILL 值一致")

    check(set(covered_original.keys()) == set(range(len(orig.chunks))),
          f"[L={limit}] 全部 {len(orig.chunks)} 个原始块各归一卷（实际覆盖 "
          f"{len(covered_original)} 个）")

    # 确定性：重复渲染字节一致
    for p in plans:
        a = sp.render_volume(orig, p)
        b = sp.render_volume(orig, p)
        check(a == b, f"[L={limit} v{p.index}] 重复渲染字节完全一致（可重复下载）")


def test_sample() -> None:
    print("\n[1] 内置样包")
    sample = sp.build_sample()
    print(f"  sample size = {len(sample)} bytes")
    img = sp.parse_sparse(sample)
    check(img.magic == sp.SPARSE_MAGIC, "样包 magic")
    check(img.total_blocks == 7 and img.block_size == 4096, "样包 7×4096")
    check(img.total_chunks == 6, "样包 6 个块")
    check(img.checksum_scheme == "logical-image-crc32",
          f"样包 CRC 方案={img.checksum_scheme}")
    check(img.image_checksum == zlib.crc32(reconstruct(img)) & 0xFFFFFFFF,
          "样包头部 CRC32 == 逻辑镜像 CRC32")

    for limit in (5000, 4200, 4176, 4175, 8300, 100000):
        print(f"  -- limit={limit}")
        plans = sp.plan_volumes(img, limit)
        vols = [sp.render_volume(img, p) for p in plans]
        for p in plans:
            print(f"     vol {p.index}: chunks[{p.first_chunk}..{p.last_chunk}] "
                  f"size={p.size} lead={p.lead_gap_blocks} trail={p.trail_gap_blocks} "
                  f"emitted={p.emitted_chunk_count}")
        verify_partition(img, limit, plans, vols)

    # L = 原包大小 → 单卷且与原包逐字节相同
    plans = sp.plan_volumes(img, len(sample))
    check(len(plans) == 1, "L=原包大小 时只出 1 卷")
    only = sp.render_volume(img, plans[0])
    check(only == sample, "单卷渲染结果与原包逐字节相同")

    # 过小上限必须报 limit_too_small，并给出最小可行上限
    try:
        sp.plan_volumes(img, 100)
        check(False, "L=100 应当抛出 limit_too_small")
    except sp.SparseError as e:
        check(e.code == "limit_too_small", f"L=100 错误码={e.code}")
        check(e.status == 400, f"错误状态码 400（实际 {e.status}）")
        check(e.detail.get("minimum_limit_bytes", 0) > 100,
              f"给出最小可行上限 {e.detail.get('minimum_limit_bytes')}")
        print(f"  预期错误信息：{e.message}")

    # 临界：最小可行上限本身必须可分卷
    min_lim = sp.minimum_feasible_limit(img)
    plans = sp.plan_volumes(img, min_lim)
    check(all(p.size <= min_lim for p in plans), f"最小上限 {min_lim} 下所有卷达标")


def make_custom_package() -> tuple[bytes, dict]:
    """构造一个块大小 512、含多种布局的自定义包（含跨地址 FILL/DC）。"""
    blk = 512
    chunks_spec = [
        (sp.CHUNK_RAW, 3, b"RAW-A-" * 256),            # 3 块 = 1536
        (sp.CHUNK_DONT_CARE, 2, None),              # 2 块
        (sp.CHUNK_FILL, 4, struct.pack("<I", 0x01020304)),  # 4 块
        (sp.CHUNK_RAW, 1, b"X" * 512),              # 1 块
        (sp.CHUNK_DONT_CARE, 5, None),              # 5 块
        (sp.CHUNK_FILL, 2, struct.pack("<I", 0xFFFFFFFF)),  # 2 块
        (sp.CHUNK_RAW, 2, bytes((i * 17) & 0xFF for i in range(1024))),  # 2 块
    ]
    total_blocks = sum(c[1] for c in chunks_spec)  # 19
    logical = bytearray(total_blocks * blk)
    off_block = 0
    out = bytearray()
    for ctype, count, payload in chunks_spec:
        if ctype == sp.CHUNK_RAW:
            assert len(payload) == count * blk
            logical[off_block * blk:(off_block + count) * blk] = payload
            out += sp.CHUNK_STRUCT.pack(ctype, 0, count, sp.CHUNK_HEADER_SIZE + len(payload))
            out += payload
        elif ctype == sp.CHUNK_FILL:
            logical[off_block * blk:(off_block + count) * blk] = payload * (count * blk // 4)
            out += sp.CHUNK_STRUCT.pack(ctype, 0, count, sp.CHUNK_HEADER_SIZE + 4)
            out += payload
        else:
            out += sp.CHUNK_STRUCT.pack(ctype, 0, count, sp.CHUNK_HEADER_SIZE)
        off_block += count
    crc = zlib.crc32(bytes(logical)) & 0xFFFFFFFF
    header = sp.HEADER_STRUCT.pack(
        sp.SPARSE_MAGIC, 1, 0, sp.SPARSE_HEADER_SIZE, sp.CHUNK_HEADER_SIZE,
        blk, total_blocks, len(chunks_spec), crc)
    return bytes(header + out), {"total_blocks": total_blocks, "chunks": len(chunks_spec)}


def test_custom() -> None:
    print("\n[2] 自定义多类型包（blk=512）")
    pkg, meta = make_custom_package()
    img = sp.parse_sparse(pkg)
    check(img.total_blocks == meta["total_blocks"] == 19, "总块数 19")
    check(img.logical_size == 19 * 512, "逻辑长度 9728")
    min_lim = sp.minimum_feasible_limit(img)
    print(f"  自定义包最小可行上限 = {min_lim}")
    for limit in (200, 512, 1000, 2048, 4096, 99999):
        if limit < min_lim:
            try:
                sp.plan_volumes(img, limit)
                check(False, f"[custom L={limit}] 低于最小上限应报错")
            except sp.SparseError as e:
                check(e.code == "limit_too_small",
                      f"[custom L={limit}] 正确拒绝 code={e.code}")
            continue
        plans = sp.plan_volumes(img, limit)
        vols = [sp.render_volume(img, p) for p in plans]
        verify_partition(img, limit, plans, vols)


def test_error_paths() -> None:
    print("\n[3] 损坏/校验失败路径")
    sample = sp.build_sample()

    # 截断头部
    try:
        sp.parse_sparse(sample[:20]); check(False, "截断头部应报错")
    except sp.SparseError as e:
        check(e.code == "truncated_header", f"截断头部 code={e.code}")

    # 魔数错误
    bad = bytearray(sample); bad[0:4] = struct.pack("<I", 0x12345678)
    try:
        sp.parse_sparse(bytes(bad)); check(False, "坏魔数应报错")
    except sp.SparseError as e:
        check(e.code == "bad_magic", f"坏魔数 code={e.code}")

    # 版本错误
    bad = bytearray(sample); struct.pack_into("<H", bad, 4, 2)
    try:
        sp.parse_sparse(bytes(bad)); check(False, "major=2 应报错")
    except sp.SparseError as e:
        check(e.code == "unsupported_version", f"版本 code={e.code}")

    # CRC 失败：翻转一个 RAW 数据字节（样包第一个 RAW 负载从 28+12=40 开始）
    bad = bytearray(sample); bad[100] ^= 0xFF
    try:
        sp.parse_sparse(bytes(bad)); check(False, "数据翻转后 CRC 应失败")
    except sp.SparseError as e:
        check(e.code == "crc_mismatch", f"CRC 失败 code={e.code}（{e.message[:60]}…）")

    # 头部 CRC 字段被改
    bad = bytearray(sample); struct.pack_into("<I", bad, 24, 0xDEADBEEF)
    try:
        sp.parse_sparse(bytes(bad)); check(False, "错误 CRC 字段应失败")
    except sp.SparseError as e:
        check(e.code == "crc_mismatch", f"错 CRC code={e.code}")

    # 缺少 CRC（字段为 0）
    bad = bytearray(sample); struct.pack_into("<I", bad, 24, 0)
    try:
        sp.parse_sparse(bytes(bad)); check(False, "CRC=0 应被拒绝")
    except sp.SparseError as e:
        check(e.code == "checksum_missing", f"缺 CRC code={e.code}")

    # 不支持的块类型：把第一个块类型改成 0xCAC4
    bad = bytearray(sample); struct.pack_into("<H", bad, 28, 0xCAC4)
    try:
        sp.parse_sparse(bytes(bad)); check(False, "未知块类型应报错")
    except sp.SparseError as e:
        check(e.code == "unsupported_chunk_type", f"块类型 code={e.code}")

    # 块 total_sz 被改大 → 截断/尺寸不一致
    bad = bytearray(sample); struct.pack_into("<I", bad, 28 + 4 + 4, 999999)  # total_sz 字段偏移
    try:
        sp.parse_sparse(bytes(bad)); check(False, "非法 total_sz 应报错")
    except sp.SparseError as e:
        check(e.code in ("bad_chunk_size", "truncated_chunk"),
              f"坏 total_sz code={e.code}")

    # 末尾多余字节
    try:
        sp.parse_sparse(sample + b"\x00")
        check(False, "多余尾字节应报错")
    except sp.SparseError as e:
        check(e.code == "trailing_bytes", f"尾字节 code={e.code}")

    # 空字节
    try:
        sp.parse_sparse(b"")
        check(False, "空文件应报错")
    except sp.SparseError as e:
        check(e.code == "truncated_header", f"空文件 code={e.code}")

    # limit 解析
    check(sp.parse_limit("64K") == 65536, "parse_limit 64K")
    check(sp.parse_limit("1M") == 1048576, "parse_limit 1M")
    check(sp.parse_limit("5000") == 5000, "parse_limit 纯数字")
    for bad_limit in ("", "abc", "0", "-5", "12.5"):
        try:
            sp.parse_limit(bad_limit); check(False, f"非法 limit {bad_limit!r} 应报错")
        except sp.SparseError as e:
            check(e.code == "bad_limit", f"非法 limit {bad_limit!r} code={e.code}")


def test_file_level_crc_compat() -> None:
    print("\n[4] 兼容：校验字段清零后整包 CRC 的自制包")
    sample = bytearray(sp.build_sample())
    file_crc = zlib.crc32(bytes(sample[:24]))
    file_crc = zlib.crc32(b"\x00\x00\x00\x00", file_crc)
    file_crc = zlib.crc32(bytes(sample[28:]), file_crc) & 0xFFFFFFFF
    struct.pack_into("<I", sample, 24, file_crc)
    img = sp.parse_sparse(bytes(sample))
    check(img.checksum_scheme == "sparse-file-crc32-field-zeroed",
          f"识别文件级 CRC 方案={img.checksum_scheme}")


if __name__ == "__main__":
    test_sample()
    test_custom()
    test_error_paths()
    test_file_level_crc_compat()
    print(f"\n==== 共 {CHECKS} 项检查，失败 {len(FAILURES)} 项 ====")
    if FAILURES:
        for f in FAILURES:
            print(" -", f)
        sys.exit(1)
    print("全部通过 ✅")
