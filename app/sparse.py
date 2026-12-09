"""Android sparse image v1.0 —— 解析、CRC32 校验、保地址分卷。

支持的块类型仅限：
    RAW        0xCAC1  后跟 chunk_sz * block_size 字节原始数据
    FILL       0xCAC2  后跟 4 字节填充值，整块按该 4 字节循环填充
    DONT_CARE  0xCAC3  无数据，覆盖 chunk_sz 个块（落盘/烧录时可跳过）

头部 28 字节中的 image_checksum 是标准 CRC32（IEEE 802.3 多项式，
与 zlib.crc32 一致），覆盖“解稀疏后的逻辑镜像”：DONT_CARE 区间按 0 计，
FILL 区间按 4 字节填充值展开。语义与 AOSP system/core/libsparse 一致。

分卷策略（关键）：
  * 原始块按顺序切成连续组，每组归一卷；每个原始块只出现在一卷中，
    其类型、块数、保留字段与字节原样保留。
  * sparse 的块头本身不带绝对块地址，块按顺序拼接隐含地址。为让每卷
    的数据落在与原包相同的块地址上，组前/组后不属于本卷的区间用
    DONT_CARE 块补齐（即“其余位置在该卷跳过”）。
  * 每卷头部 total_blocks 仍为原包 total_blocks，因此逻辑长度与原包一致，
    且每卷都是可独立解析、独立校验 CRC 的合法 sparse 文件。
"""

from __future__ import annotations

import hashlib
import re
import struct
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

SPARSE_MAGIC = 0xED26FF3A
SPARSE_HEADER_SIZE = 28
CHUNK_HEADER_SIZE = 12

CHUNK_RAW = 0xCAC1
CHUNK_FILL = 0xCAC2
CHUNK_DONT_CARE = 0xCAC3
CHUNK_TYPE_NAMES = {
    CHUNK_RAW: "RAW",
    CHUNK_FILL: "FILL",
    CHUNK_DONT_CARE: "DONT_CARE",
}

HEADER_STRUCT = struct.Struct("<IHHHHIIII")   # magic, major, minor, file_hdr_sz,
                                              # chunk_hdr_sz, blk_sz, total_blks,
                                              # total_chunks, image_checksum
CHUNK_STRUCT = struct.Struct("<HHII")         # type, reserved, chunk_sz(blocks), total_sz

DEFAULT_MAX_LOGICAL_BYTES = 512 * 1024 * 1024
_CRC_PIECE = b"\x00" * (1 << 20)              # 1 MiB 零块，用于增量 CRC
_FILL_PIECE_BLOCKS = 1 << 18                  # 262144 个 4 字节模式 = 1 MiB


class SparseError(Exception):
    """所有可向用户说明的分卷/校验错误。"""

    def __init__(self, code: str, message: str, status: int = 400,
                 detail: Optional[dict] = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.detail = detail or {}


def chunk_type_name(ctype: int) -> str:
    return CHUNK_TYPE_NAMES.get(ctype, f"0x{ctype:04X}")


def human_bytes(n: int) -> str:
    n = float(n)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if n < 1024.0 or unit == "TiB":
            if unit == "B":
                return f"{int(n)} B"
            return f"{n:.2f} {unit}"
        n /= 1024.0
    return f"{n:.2f} TiB"


def _crc_zeros(length: int, crc: int = 0) -> int:
    """对 length 个零字节计算增量 CRC32。"""
    while length >= len(_CRC_PIECE):
        crc = zlib.crc32(_CRC_PIECE, crc)
        length -= len(_CRC_PIECE)
    if length:
        crc = zlib.crc32(_CRC_PIECE[:length], crc)
    return crc & 0xFFFFFFFF


def _crc_repeated(pattern: bytes, length: int, crc: int = 0) -> int:
    """对 4 字节模式重复构成的 length 字节计算增量 CRC32（length 是 4 的倍数）。"""
    if len(pattern) != 4:
        raise ValueError("fill pattern must be 4 bytes")
    piece = pattern * _FILL_PIECE_BLOCKS  # 1 MiB
    piece_len = len(piece)
    while length >= piece_len:
        crc = zlib.crc32(piece, crc)
        length -= piece_len
    if length:
        crc = zlib.crc32(piece[:length], crc)
    return crc & 0xFFFFFFFF


@dataclass
class Chunk:
    index: int
    ctype: int
    reserved: int
    block_count: int          # 覆盖的块数
    total_sz: int             # 源文件中该块（含块头）的总字节数
    block_start: int          # 在逻辑镜像中的绝对起始块号
    payload_offset: int       # 负载在 SparseImage.data 中的偏移
    payload_len: int          # 规范负载字节数
    fill: Optional[bytes] = None  # FILL 的 4 字节值


@dataclass
class SparseImage:
    data: bytes
    magic: int
    major: int
    minor: int
    file_hdr_sz: int
    chunk_hdr_sz: int
    block_size: int
    total_blocks: int
    total_chunks: int
    image_checksum: int
    chunks: list[Chunk]
    crc_logical: int
    crc_file_zeroed: int
    checksum_scheme: Optional[str]
    sha256: str

    @property
    def logical_size(self) -> int:
        return self.total_blocks * self.block_size


def parse_sparse(data: bytes, max_logical_bytes: int = DEFAULT_MAX_LOGICAL_BYTES) -> SparseImage:
    """解析并完整校验一个 sparse 包。任何结构/校验问题都抛 SparseError。"""
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise SparseError("bad_input", "上传内容不是字节数据。")
    data = bytes(data)
    n = len(data)

    if n < SPARSE_HEADER_SIZE:
        raise SparseError(
            "truncated_header",
            f"文件只有 {n} 字节，不足 sparse 头所需的 {SPARSE_HEADER_SIZE} 字节，"
            "无法识别为 Android sparse 包。",
            detail={"size": n, "required": SPARSE_HEADER_SIZE},
        )

    (magic, major, minor, file_hdr_sz, chunk_hdr_sz, blk_sz,
     total_blocks, total_chunks, image_checksum) = HEADER_STRUCT.unpack_from(data, 0)

    if magic != SPARSE_MAGIC:
        raise SparseError(
            "bad_magic",
            f"魔数错误：期望 Android sparse 魔数 0x{SPARSE_MAGIC:08X}，"
            f"实际为 0x{magic:08X}。该文件不是 Android sparse 镜像。",
            detail={"expected": f"0x{SPARSE_MAGIC:08X}", "actual": f"0x{magic:08X}"},
        )

    if major != 1:
        raise SparseError(
            "unsupported_version",
            f"仅支持 Android sparse v1.0（major_version=1），本包版本为 "
            f"{major}.{minor}，不予处理。",
            detail={"major": major, "minor": minor},
        )

    if file_hdr_sz < SPARSE_HEADER_SIZE:
        raise SparseError(
            "bad_header_size",
            f"file_header_size={file_hdr_sz} 小于标准头部 {SPARSE_HEADER_SIZE} 字节，包结构异常。",
        )
    if chunk_hdr_sz < CHUNK_HEADER_SIZE:
        raise SparseError(
            "bad_chunk_header_size",
            f"chunk_header_size={chunk_hdr_sz} 小于标准块头 {CHUNK_HEADER_SIZE} 字节，包结构异常。",
        )
    if blk_sz < 4 or blk_sz % 4 != 0:
        raise SparseError(
            "bad_block_size",
            f"block_size={blk_sz} 非法：sparse 块大小必须是 4 的倍数且不小于 4。",
            detail={"block_size": blk_sz},
        )

    logical_size = total_blocks * blk_sz
    if logical_size > max_logical_bytes:
        raise SparseError(
            "image_too_large",
            f"逻辑镜像长度为 {human_bytes(logical_size)}（{total_blocks} 块 × {blk_sz} 字节），"
            f"超过服务端允许的 {human_bytes(max_logical_bytes)}，为保护服务不予处理。",
            status=413,
            detail={"logical_size": logical_size, "max": max_logical_bytes},
        )

    if image_checksum == 0:
        raise SparseError(
            "checksum_missing",
            "头部 image_checksum=0：该包没有携带 CRC32 校验值。"
            "本服务只接受带头部 CRC32 的 Android sparse v1.0 更新包。",
            detail={"image_checksum": 0},
        )

    chunks: list[Chunk] = []
    off = file_hdr_sz
    cursor = 0
    crc = 0
    mv = memoryview(data)

    for idx in range(total_chunks):
        if off + CHUNK_HEADER_SIZE > n:
            raise SparseError(
                "truncated_chunk_header",
                f"第 {idx + 1}/{total_chunks} 个块的 12 字节块头在文件末尾被截断"
                f"（偏移 {off}，文件共 {n} 字节），包已损坏。",
                detail={"chunk_index": idx, "offset": off, "file_size": n},
            )

        ctype, reserved, chunk_blocks, total_sz = CHUNK_STRUCT.unpack_from(data, off)
        type_label = chunk_type_name(ctype)

        if ctype not in CHUNK_TYPE_NAMES:
            raise SparseError(
                "unsupported_chunk_type",
                f"第 {idx + 1} 个块使用了不支持的块类型 0x{ctype:04X}。"
                f"本服务只接受 RAW(0xCAC1)、FILL(0xCAC2)、DONT_CARE(0xCAC3) 三种块。",
                detail={"chunk_index": idx, "chunk_type": f"0x{ctype:04X}"},
            )

        if chunk_blocks == 0:
            raise SparseError(
                "bad_chunk",
                f"第 {idx + 1} 个块（{type_label}）声明覆盖 0 个块，属于损坏包。",
                detail={"chunk_index": idx},
            )

        logical_payload = chunk_blocks * blk_sz
        if ctype == CHUNK_RAW:
            payload_len = logical_payload
            expected_total = chunk_hdr_sz + payload_len
        elif ctype == CHUNK_FILL:
            payload_len = 4
            expected_total = chunk_hdr_sz + 4
        else:
            payload_len = 0
            expected_total = chunk_hdr_sz

        if total_sz != expected_total or total_sz < CHUNK_HEADER_SIZE:
            raise SparseError(
                "bad_chunk_size",
                f"第 {idx + 1} 个块（{type_label}）的 total_sz={total_sz} 与按块数 "
                f"{chunk_blocks}、块大小 {blk_sz} 及类型推算的 {expected_total} 不一致，包已损坏。",
                detail={"chunk_index": idx, "type": type_label,
                        "total_sz": total_sz, "expected_total": expected_total},
            )

        if off + total_sz > n:
            raise SparseError(
                "truncated_chunk",
                f"第 {idx + 1} 个块（{type_label}）声明占 {total_sz} 字节，"
                f"但文件在偏移 {off + total_sz} 处提前结束（文件共 {n} 字节），包已损坏。",
                detail={"chunk_index": idx, "end_offset": off + total_sz, "file_size": n},
            )

        start = cursor
        end = cursor + chunk_blocks
        if end > total_blocks:
            raise SparseError(
                "block_overflow",
                f"第 {idx + 1} 个块（{type_label}）的绝对块地址 [{start}, {end}) "
                f"超出头部 total_blocks={total_blocks}，块地址越界，包已损坏。",
                detail={"chunk_index": idx, "start_block": start, "end_block": end,
                        "total_blocks": total_blocks},
            )

        payload_off = off + chunk_hdr_sz
        fill = None
        if ctype == CHUNK_FILL:
            fill = bytes(data[payload_off:payload_off + 4])
            crc = _crc_repeated(fill, logical_payload, crc)
        elif ctype == CHUNK_RAW:
            crc = zlib.crc32(mv[payload_off:payload_off + payload_len], crc)
        else:
            crc = _crc_zeros(logical_payload, crc)

        chunks.append(Chunk(
            index=idx, ctype=ctype, reserved=reserved, block_count=chunk_blocks,
            total_sz=total_sz, block_start=start, payload_offset=payload_off,
            payload_len=payload_len, fill=fill,
        ))
        cursor = end
        off += total_sz

    if off != n:
        raise SparseError(
            "trailing_bytes",
            f"全部 {total_chunks} 个块解析完毕后，文件末尾还剩 {n - off} 个多余字节，"
            "不符合 sparse 文件结构，包已损坏。",
            detail={"trailing_bytes": n - off},
        )

    if cursor != total_blocks:
        raise SparseError(
            "block_count_mismatch",
            f"所有块覆盖的块数合计为 {cursor}，与头部 total_blocks={total_blocks} 不一致，包已损坏。",
            detail={"covered_blocks": cursor, "total_blocks": total_blocks},
        )

    crc_logical = crc & 0xFFFFFFFF
    # 兼容部分自制工具：把校验字段清零后对整个 sparse 文件求 CRC32。
    crc_file_zeroed = zlib.crc32(mv[:24])
    crc_file_zeroed = zlib.crc32(b"\x00\x00\x00\x00", crc_file_zeroed)
    crc_file_zeroed = zlib.crc32(mv[28:], crc_file_zeroed) & 0xFFFFFFFF

    if image_checksum == crc_logical:
        scheme = "logical-image-crc32"
    elif image_checksum == crc_file_zeroed:
        scheme = "sparse-file-crc32-field-zeroed"
    else:
        raise SparseError(
            "crc_mismatch",
            f"头部 CRC32 校验失败：头部记录 0x{image_checksum:08X}，"
            f"按解稀疏逻辑镜像计算为 0x{crc_logical:08X}"
            f"（按整包校验字段清零计算为 0x{crc_file_zeroed:08X}）。"
            "包已损坏或校验值不正确，整批不予分卷、不提供下载。",
            detail={
                "header_checksum": f"0x{image_checksum:08X}",
                "computed_logical_crc32": f"0x{crc_logical:08X}",
                "computed_file_zeroed_crc32": f"0x{crc_file_zeroed:08X}",
            },
        )

    return SparseImage(
        data=data, magic=magic, major=major, minor=minor,
        file_hdr_sz=file_hdr_sz, chunk_hdr_sz=chunk_hdr_sz,
        block_size=blk_sz, total_blocks=total_blocks, total_chunks=total_chunks,
        image_checksum=image_checksum, chunks=chunks,
        crc_logical=crc_logical, crc_file_zeroed=crc_file_zeroed,
        checksum_scheme=scheme, sha256=hashlib.sha256(data).hexdigest(),
    )


# ---------------------------------------------------------------------------
# 样包生成（确定性，自带正确头部 CRC32）
# ---------------------------------------------------------------------------

SAMPLE_BLOCK_SIZE = 4096
SAMPLE_TOTAL_BLOCKS = 7
SAMPLE_LIMIT = 5000  # 试分卷默认上限：样包可分为 2 卷，每卷 4176 字节


def _pattern_block(seed: int, size: int) -> bytes:
    prefix = f"ANDROID-SPARSE-SAMPLE seed=0x{seed:02X} block-bytes={size}\n".encode("ascii")
    buf = bytearray(size)
    buf[:len(prefix)] = prefix
    for i in range(len(prefix), size):
        buf[i] = (i * 31 + seed * 7 + (i >> 8)) & 0xFF
    return bytes(buf)


def build_sample() -> bytes:
    """构造一份覆盖 RAW/FILL/DONT_CARE 三种类型、地址不连续的样包。

    块布局（blk=4096，共 7 块，逻辑长度 28672）：
      [0] RAW        1 块  确定性标记数据
      [1] FILL       1 块  0x11223344
      [2] DONT_CARE  1 块
      [3] RAW        1 块  确定性标记数据
      [4] FILL       1 块  0xAABBCCDD
      [5..6] DONT_CARE 2 块
    """
    blk = SAMPLE_BLOCK_SIZE
    raw0 = _pattern_block(0xA1, blk)
    raw3 = _pattern_block(0xB3, blk)
    fill1 = struct.pack("<I", 0x11223344)
    fill4 = struct.pack("<I", 0xAABBCCDD)

    logical = bytearray(SAMPLE_TOTAL_BLOCKS * blk)
    logical[0:blk] = raw0
    logical[blk:2 * blk] = fill1 * (blk // 4)
    # 块 2 为 DONT_CARE，保持零
    logical[3 * blk:4 * blk] = raw3
    logical[4 * blk:5 * blk] = fill4 * (blk // 4)
    # 块 5、6 为 DONT_CARE，保持零
    crc = zlib.crc32(bytes(logical)) & 0xFFFFFFFF

    out = bytearray()
    out += HEADER_STRUCT.pack(
        SPARSE_MAGIC, 1, 0, SPARSE_HEADER_SIZE, CHUNK_HEADER_SIZE,
        blk, SAMPLE_TOTAL_BLOCKS, 6, crc,
    )

    def add_raw(block_count: int, payload: bytes) -> None:
        nonlocal out
        out += CHUNK_STRUCT.pack(
            CHUNK_RAW, 0, block_count, CHUNK_HEADER_SIZE + len(payload))
        out += payload

    def add_fill(block_count: int, fill: bytes) -> None:
        nonlocal out
        out += CHUNK_STRUCT.pack(CHUNK_FILL, 0, block_count,
                                CHUNK_HEADER_SIZE + 4)
        out += fill

    def add_dc(block_count: int) -> None:
        nonlocal out
        out += CHUNK_STRUCT.pack(CHUNK_DONT_CARE, 0, block_count,
                                 CHUNK_HEADER_SIZE)

    add_raw(1, raw0)
    add_fill(1, fill1)
    add_dc(1)
    add_raw(1, raw3)
    add_fill(1, fill4)
    add_dc(2)
    return bytes(out)


# ---------------------------------------------------------------------------
# 分卷规划
# ---------------------------------------------------------------------------

@dataclass
class VolumePlan:
    index: int                 # 从 0 开始
    first_chunk: int           # 本组包含的第一个原始块下标（空包为 -1）
    last_chunk: int            # 本组包含的最后一个原始块下标（含）
    size: int                  # 渲染后完整卷文件字节数（精确）
    lead_gap_blocks: int       # 卷首用 DONT_CARE 跳过的块数
    trail_gap_blocks: int      # 卷尾用 DONT_CARE 跳过的块数
    emitted_chunk_count: int   # 卷头部 total_chunks（原始块 + 补齐块）

    @property
    def source_chunk_count(self) -> int:
        if self.first_chunk < 0:
            return 0
        return self.last_chunk - self.first_chunk + 1


def _group_size(img: SparseImage, i: int, j: int) -> int:
    """原始块连续区间 [i, j] 构成一卷时的精确文件字节数。"""
    total = SPARSE_HEADER_SIZE
    for k in range(i, j + 1):
        ch = img.chunks[k]
        total += CHUNK_HEADER_SIZE + ch.payload_len
    start_block = img.chunks[i].block_start
    end_block = img.chunks[j].block_start + img.chunks[j].block_count
    if start_block > 0:
        total += CHUNK_HEADER_SIZE          # 卷首补齐 DONT_CARE 块头
    if end_block < img.total_blocks:
        total += CHUNK_HEADER_SIZE          # 卷尾补齐 DONT_CARE 块头
    return total


def standalone_cost(img: SparseImage, k: int) -> int:
    """第 k 个原始块单独成卷（含两侧地址对齐补齐）的最小字节数。"""
    ch = img.chunks[k]
    cost = SPARSE_HEADER_SIZE + CHUNK_HEADER_SIZE + ch.payload_len
    if ch.block_start > 0:
        cost += CHUNK_HEADER_SIZE
    if ch.block_start + ch.block_count < img.total_blocks:
        cost += CHUNK_HEADER_SIZE
    return cost


def minimum_feasible_limit(img: SparseImage) -> int:
    """存在合法分卷时所需的最小单卷上限（硬下界 = 最大单块成卷成本）。"""
    if not img.chunks:
        return SPARSE_HEADER_SIZE
    return max(standalone_cost(img, k) for k in range(len(img.chunks)))


_LIMIT_RE = re.compile(
    r"^\s*(\d+)\s*(?:([KkMmGg])(?:[Ii]?[Bb])?|([Bb]))?\s*$"
)


def parse_limit(value) -> int:
    """把用户输入的字节上限解析为正整数（支持 4K / 4KB / 4KiB / 1M 等）。"""
    if isinstance(value, bool):
        raise SparseError("bad_limit", "单卷字节上限必须是正整数。")
    if isinstance(value, int):
        num, unit = value, ""
    else:
        if value is None:
            raise SparseError("bad_limit", "请填写单卷字节上限（字节数）。")
        m = _LIMIT_RE.match(str(value))
        if not m:
            raise SparseError(
                "bad_limit",
                f"单卷字节上限必须是正整数（可带 K/M/G 单位，如 65536、64K），"
                f"收到：{str(value)!r}。",
                detail={"raw": str(value)},
            )
        num = int(m.group(1))
        unit = (m.group(2) or m.group(3) or "").upper()
    multiplier = {"": 1, "B": 1, "K": 1024, "M": 1024 ** 2, "G": 1024 ** 3}[unit]
    limit = num * multiplier
    if limit <= 0:
        raise SparseError("bad_limit", "单卷字节上限必须大于 0。")
    return limit


def plan_volumes(img: SparseImage, limit: int) -> list[VolumePlan]:
    """把原始块切成连续组，贪心生成“不超过 limit 的最长组”。

    组成本随区间扩展单调不减（每加入一个原始块至少增加 12 字节块头，
    边界补齐头至多在到达镜像边缘时被抵消一次），因此该贪心在存在合法
    分卷时必然得到合法划分；若某个原始块单独成卷都超限，则任何划分都
    无法容纳它，直接报 limit_too_small。
    """
    if not isinstance(limit, int) or limit <= 0:
        raise SparseError("bad_limit", "单卷字节上限必须是正整数。")

    m = len(img.chunks)
    if m == 0:
        if img.total_blocks != 0:
            raise SparseError("block_count_mismatch", "空块列表但 total_blocks 非 0，包结构异常。")
        if SPARSE_HEADER_SIZE > limit:
            raise SparseError(
                "limit_too_small",
                f"即使是空 sparse 文件，一卷的头部也需要 {SPARSE_HEADER_SIZE} 字节，"
                f"大于填入的上限 {limit} 字节，无法分卷。",
                detail={"limit_bytes": limit, "minimum_limit_bytes": SPARSE_HEADER_SIZE},
            )
        return [VolumePlan(0, -1, -1, SPARSE_HEADER_SIZE, 0, 0, 0)]

    plans: list[VolumePlan] = []
    i = 0
    while i < m:
        j = i
        while j + 1 < m and _group_size(img, i, j + 1) <= limit:
            j += 1

        size = _group_size(img, i, j)
        if size > limit:
            ch = img.chunks[i]
            need = standalone_cost(img, i)
            min_limit = minimum_feasible_limit(img)
            raise SparseError(
                "limit_too_small",
                f"单卷上限 {limit} 字节无法完成分卷：第 {i + 1} 个原始块"
                f"（{chunk_type_name(ch.ctype)}，绝对块地址 "
                f"{ch.block_start}–{ch.block_start + ch.block_count - 1}）"
                f"单独成卷至少需要 {need} 字节（28 字节卷头 + 块头/负载 + "
                f"地址对齐所需 DONT_CARE 块头），已超过上限。"
                f"本包可行的最小单卷上限为 {min_limit} 字节（{human_bytes(min_limit)}）。",
                detail={
                    "limit_bytes": limit,
                    "offending_chunk_index": i,
                    "offending_type": chunk_type_name(ch.ctype),
                    "minimum_volume_bytes": need,
                    "minimum_limit_bytes": min_limit,
                },
            )

        start_block = img.chunks[i].block_start
        end_block = img.chunks[j].block_start + img.chunks[j].block_count
        lead_gap = start_block
        trail_gap = img.total_blocks - end_block
        emitted = (j - i + 1) + (1 if lead_gap > 0 else 0) + (1 if trail_gap > 0 else 0)
        plans.append(VolumePlan(
            index=len(plans), first_chunk=i, last_chunk=j, size=size,
            lead_gap_blocks=lead_gap, trail_gap_blocks=trail_gap,
            emitted_chunk_count=emitted,
        ))
        i = j + 1

    return plans


def render_volume(img: SparseImage, plan: VolumePlan) -> bytes:
    """按规划渲染一卷完整的合法 sparse 文件（含本卷自己的头部 CRC32）。"""
    out = bytearray()
    crc = 0
    blk = img.block_size
    mv = memoryview(img.data)

    # 先写头部占位，CRC 最后回填到 offset 24
    out += HEADER_STRUCT.pack(
        SPARSE_MAGIC, 1, 0, SPARSE_HEADER_SIZE, CHUNK_HEADER_SIZE,
        blk, img.total_blocks, plan.emitted_chunk_count, 0,
    )

    def emit_dc(block_count: int, reserved: int = 0) -> None:
        nonlocal out, crc
        out += CHUNK_STRUCT.pack(CHUNK_DONT_CARE, reserved, block_count, CHUNK_HEADER_SIZE)
        crc = _crc_zeros(block_count * blk, crc)

    def emit_original(ch: Chunk) -> None:
        nonlocal out, crc
        if ch.ctype == CHUNK_RAW:
            out += CHUNK_STRUCT.pack(
                CHUNK_RAW, ch.reserved, ch.block_count,
                CHUNK_HEADER_SIZE + ch.payload_len,
            )
            out += img.data[ch.payload_offset:ch.payload_offset + ch.payload_len]
            crc = zlib.crc32(
                mv[ch.payload_offset:ch.payload_offset + ch.payload_len], crc
            )
        elif ch.ctype == CHUNK_FILL:
            out += CHUNK_STRUCT.pack(
                CHUNK_FILL, ch.reserved, ch.block_count, CHUNK_HEADER_SIZE + 4,
            )
            out += ch.fill
            crc = _crc_repeated(ch.fill, ch.block_count * blk, crc)
        else:
            out += CHUNK_STRUCT.pack(
                CHUNK_DONT_CARE, ch.reserved, ch.block_count, CHUNK_HEADER_SIZE,
            )
            crc = _crc_zeros(ch.block_count * blk, crc)

    if plan.first_chunk >= 0:
        if plan.lead_gap_blocks > 0:
            emit_dc(plan.lead_gap_blocks)
        for k in range(plan.first_chunk, plan.last_chunk + 1):
            emit_original(img.chunks[k])
        if plan.trail_gap_blocks > 0:
            emit_dc(plan.trail_gap_blocks)
    else:
        # 空包：逻辑长度为 0，CRC 即 0
        crc = 0

    crc = crc & 0xFFFFFFFF
    struct.pack_into("<I", out, 24, crc)

    if len(out) != plan.size:
        raise RuntimeError(
            f"卷 {plan.index} 渲染长度 {len(out)} 与规划尺寸 {plan.size} 不一致（内部错误）"
        )
    return bytes(out)


def volume_filename(source_name: str, index: int) -> str:
    """生成下载文件名：<原包名去扩展名>-vol-01.sparse。"""
    stem = Path(source_name or "sparse").stem
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", stem).strip("._-") or "sparse"
    return f"{stem}-vol-{index + 1:02d}.sparse"
