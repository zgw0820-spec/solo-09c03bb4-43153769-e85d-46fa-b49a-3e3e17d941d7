"""回刷包制备：双包（刷前备份 + 试刷包）比对，生成保地址回刷 sparse v1.0。

工位语义（对应任务要求）：

* 输入两份均为「现有 Android sparse v1.0」包（校验规则与 ``app.sparse`` 完全
  一致：魔数/版本/头长/块大小/块类型/块长/越界/尾字节/头部 CRC32），且
  ``block_size`` 与逻辑长度（``total_blocks * block_size``）必须相同。
* 试刷包中 ``RAW`` / ``FILL`` 块覆盖的地址就是试刷时会写的地址；
  ``DONT_CARE`` 块在烧录时跳过、不产生写操作。
* 回刷包**只**在试刷包会写的地址上写回备份里的原字节：
  - 备份为 ``RAW``：逐字节原样拷贝对应块的负载（原值全零也照样写 RAW）；
  - 备份为 ``FILL``：用备份自带的 4 字节填充模式重新发射 FILL 块
    （模式为 0 时同样是显式写零）；
  - 备份为 ``DONT_CARE``：该区间没有记录原值 -> 按块号升序报告**第一个**
    无法恢复的块号，作业失败、不登记、不提供下载。
* 其余地址一律用 ``DONT_CARE`` 块跳过，保证输出块序列从块 0 连续铺到
  ``total_blocks``，头部 ``block_size/total_blocks`` 与输入相同，且输出自带
  正确的逻辑镜像 CRC32，可被现有 ``app.sparse.parse_sparse`` 独立通过。

内存设计：扫描与渲染都基于磁盘文件顺序/区间读取，复制缓冲为 256 KiB，
CRC 增量计算；任何时刻都不分配 ``total_blocks * block_size`` 的逻辑镜像
（512 MiB 场景下两份输入磁盘上均不足 1 MiB，服务进程 RSS 增量因此很小）。
"""

from __future__ import annotations

import hashlib
import os
import struct
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

try:  # 既支持 ``python -m app.server``，也支持直接脚本引用
    from . import sparse as sp
except ImportError:  # pragma: no cover
    import sparse as sp  # type: ignore


COPY_BUFFER = 1 << 18          # RAW 负载流式复制缓冲 256 KiB
HASH_BUFFER = 1 << 20          # 文件级 CRC/SHA 流式哈希缓冲 1 MiB
_FILL_FAST_LIMIT = 1 << 20     # 短 FILL 区间直接展开（最多 1 MiB）算 CRC


def crc_fill(pattern: bytes, length: int, crc: int = 0) -> int:
    """对 4 字节模式重复 ``length`` 字节（length 为 4 的倍数）增量算 CRC32。

    短区间直接拼出恰好 length 字节，避免“每个小 FILL 块都重建 1 MiB 模板”；
    长区间委托 ``app.sparse._crc_repeated`` 的 1 MiB 分块流式实现。
    """
    if length <= _FILL_FAST_LIMIT:
        return zlib.crc32(pattern * (length // 4), crc) & 0xFFFFFFFF
    return sp._crc_repeated(pattern, length, crc)


# ---------------------------------------------------------------------------
# 流式扫描结果
# ---------------------------------------------------------------------------

@dataclass(slots=True)
class ScanChunk:
    index: int                  # 块在源包中的序号（0 基）
    ctype: int                  # CHUNK_RAW / CHUNK_FILL / CHUNK_DONT_CARE
    reserved: int
    block_start: int            # 在逻辑镜像中的绝对起始块号（0 基）
    block_count: int            # 覆盖块数
    header_offset: int          # 块头在文件中的绝对偏移
    payload_offset: int         # 负载（FILL 的 4 字节 / RAW 数据）起始偏移
    total_sz: int               # 块在文件中占用的总字节（含块头）
    fill: Optional[bytes] = None  # FILL 的 4 字节模式


@dataclass(slots=True)
class SparseScan:
    path: Path
    size: int
    magic: int
    major: int
    minor: int
    file_hdr_sz: int
    chunk_hdr_sz: int
    block_size: int
    total_blocks: int
    total_chunks: int
    image_checksum: int
    chunks: list[ScanChunk] = field(default_factory=list)
    crc_logical: int = 0
    crc_file_zeroed: int = 0
    checksum_scheme: Optional[str] = None
    sha256: str = ""

    @property
    def logical_size(self) -> int:
        return self.total_blocks * self.block_size

    def to_meta(self) -> dict:
        return {
            "filename": self.path.name,
            "size": self.size,
            "size_human": sp.human_bytes(self.size),
            "sha256": self.sha256,
            "magic": f"0x{self.magic:08X}",
            "version": f"{self.major}.{self.minor}",
            "file_header_size": self.file_hdr_sz,
            "chunk_header_size": self.chunk_hdr_sz,
            "block_size": self.block_size,
            "block_size_human": sp.human_bytes(self.block_size),
            "total_blocks": self.total_blocks,
            "logical_size": self.logical_size,
            "logical_size_human": sp.human_bytes(self.logical_size),
            "total_chunks": self.total_chunks,
            "image_checksum": f"0x{self.image_checksum:08X}",
            "crc32_scheme": self.checksum_scheme,
            "checksum_valid": True,
        }


def _hash_file_zeroed(path: Path) -> tuple[int, str]:
    """流式计算「校验字段（偏移 24..27）清零后的整包 CRC32」与文件 SHA-256。

    与 ``app.sparse.parse_sparse`` 的兼容口径一致：
    ``crc32(data[:24]) -> crc32(b'\\0'*4) -> crc32(data[28:])``。
    SHA-256 始终针对文件原始字节。
    """
    crc = 0
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        head = f.read(sp.SPARSE_HEADER_SIZE)
        if len(head) == sp.SPARSE_HEADER_SIZE:
            digest.update(head)
            crc = zlib.crc32(head[:24], crc)
            crc = zlib.crc32(b"\x00\x00\x00\x00", crc)
            crc = zlib.crc32(head[28:], crc)
        while True:
            buf = f.read(HASH_BUFFER)
            if not buf:
                break
            digest.update(buf)
            crc = zlib.crc32(buf, crc)
    return crc & 0xFFFFFFFF, digest.hexdigest()


def scan_sparse_file(path: str | Path,
                     max_logical_bytes: int = sp.DEFAULT_MAX_LOGICAL_BYTES,
                     label: str | None = None,
                     store_chunks: bool = True) -> SparseScan:
    """从磁盘流式解析并完整校验一个 sparse 包；任何问题都抛 ``sp.SparseError``。

    校验顺序、错误码与文案口径与 ``app.sparse.parse_sparse`` 保持一致，
    区别仅在于不把整个文件读入内存、不保存负载字节。
    ``label`` 用于错误信息中展示用户上传时的原始文件名。
    ``store_chunks=False`` 时只做校验与 CRC、不保留逐块元数据（回刷管线
    渲染时改用 :class:`ChunkStream` 前向读取，使内存与块数无关）。
    """
    path = Path(path)
    fname = label or path.name
    try:
        size = path.stat().st_size
    except FileNotFoundError as e:
        raise sp.SparseError("file_not_found", f"找不到上传包文件：{fname}。") from e

    with open(path, "rb") as f:
        head = f.read(sp.SPARSE_HEADER_SIZE)
        if len(head) < sp.SPARSE_HEADER_SIZE:
            raise sp.SparseError(
                "truncated_header",
                f"文件 {fname} 只有 {len(head)} 字节，不足 sparse 头所需的 "
                f"{sp.SPARSE_HEADER_SIZE} 字节，无法识别为 Android sparse 包。",
                detail={"file": fname, "size": size,
                        "required": sp.SPARSE_HEADER_SIZE},
            )

        (magic, major, minor, file_hdr_sz, chunk_hdr_sz, blk_sz,
         total_blocks, total_chunks, image_checksum) = sp.HEADER_STRUCT.unpack(head)

        if magic != sp.SPARSE_MAGIC:
            raise sp.SparseError(
                "bad_magic",
                f"魔数错误：期望 Android sparse 魔数 0x{sp.SPARSE_MAGIC:08X}，"
                f"文件 {fname} 实际为 0x{magic:08X}，不是 Android sparse 镜像。",
                detail={"file": fname, "expected": f"0x{sp.SPARSE_MAGIC:08X}",
                        "actual": f"0x{magic:08X}"},
            )

        if major != 1:
            raise sp.SparseError(
                "unsupported_version",
                f"仅支持 Android sparse v1.0（major_version=1），文件 {fname} "
                f"版本为 {major}.{minor}，不予处理。",
                detail={"file": fname, "major": major, "minor": minor},
            )

        if file_hdr_sz < sp.SPARSE_HEADER_SIZE:
            raise sp.SparseError(
                "bad_header_size",
                f"file_header_size={file_hdr_sz} 小于标准头部 "
                f"{sp.SPARSE_HEADER_SIZE} 字节，文件 {fname} 包结构异常。",
            )
        if chunk_hdr_sz < sp.CHUNK_HEADER_SIZE:
            raise sp.SparseError(
                "bad_chunk_header_size",
                f"chunk_header_size={chunk_hdr_sz} 小于标准块头 "
                f"{sp.CHUNK_HEADER_SIZE} 字节，文件 {fname} 包结构异常。",
            )
        if blk_sz < 4 or blk_sz % 4 != 0:
            raise sp.SparseError(
                "bad_block_size",
                f"block_size={blk_sz} 非法：sparse 块大小必须是 4 的倍数且不小于 4"
                f"（文件 {fname}）。",
                detail={"file": fname, "block_size": blk_sz},
            )

        logical_size = total_blocks * blk_sz
        if logical_size > max_logical_bytes:
            raise sp.SparseError(
                "image_too_large",
                f"文件 {fname} 逻辑镜像长度为 {sp.human_bytes(logical_size)}"
                f"（{total_blocks} 块 × {blk_sz} 字节），超过服务端允许的 "
                f"{sp.human_bytes(max_logical_bytes)}，为保护服务不予处理。",
                status=413,
                detail={"file": fname, "logical_size": logical_size,
                        "max": max_logical_bytes},
            )

        if image_checksum == 0:
            raise sp.SparseError(
                "checksum_missing",
                f"文件 {fname} 头部 image_checksum=0：该包没有携带 CRC32 校验值。"
                "本工位只接受带头部 CRC32 的 Android sparse v1.0 包。",
                detail={"file": fname, "image_checksum": 0},
            )

        # 块序列从 file_header_size 之后开始（标准包该值为 28）。
        f.seek(file_hdr_sz)
        off = file_hdr_sz
        cursor = 0
        crc = 0
        chunks: list[ScanChunk] = []

        for idx in range(total_chunks):
            if off + sp.CHUNK_HEADER_SIZE > size:
                raise sp.SparseError(
                    "truncated_chunk_header",
                    f"文件 {fname} 第 {idx + 1}/{total_chunks} 个块的 12 字节块头"
                    f"在文件末尾被截断（偏移 {off}，文件共 {size} 字节），包已损坏。",
                    detail={"file": fname, "chunk_index": idx,
                            "offset": off, "file_size": size},
                )

            chdr = f.read(sp.CHUNK_HEADER_SIZE)
            if len(chdr) < sp.CHUNK_HEADER_SIZE:  # 理论上上面已挡住，双保险
                raise sp.SparseError(
                    "truncated_chunk_header",
                    f"文件 {fname} 第 {idx + 1} 个块头读取不完整，包已截断。",
                )
            ctype, reserved, chunk_blocks, total_sz = sp.CHUNK_STRUCT.unpack(chdr)
            type_label = sp.chunk_type_name(ctype)

            if ctype not in sp.CHUNK_TYPE_NAMES:
                raise sp.SparseError(
                    "unsupported_chunk_type",
                    f"文件 {fname} 第 {idx + 1} 个块使用了不支持的块类型 "
                    f"0x{ctype:04X}。本工位只接受 RAW(0xCAC1)、FILL(0xCAC2)、"
                    "DONT_CARE(0xCAC3) 三种块。",
                    detail={"file": fname, "chunk_index": idx,
                            "chunk_type": f"0x{ctype:04X}"},
                )

            if chunk_blocks == 0:
                raise sp.SparseError(
                    "bad_chunk",
                    f"文件 {fname} 第 {idx + 1} 个块（{type_label}）声明覆盖 "
                    "0 个块，属于损坏包。",
                    detail={"file": fname, "chunk_index": idx},
                )

            logical_payload = chunk_blocks * blk_sz
            if ctype == sp.CHUNK_RAW:
                payload_len = logical_payload
                expected_total = chunk_hdr_sz + payload_len
            elif ctype == sp.CHUNK_FILL:
                payload_len = 4
                expected_total = chunk_hdr_sz + 4
            else:
                payload_len = 0
                expected_total = chunk_hdr_sz

            if total_sz != expected_total or total_sz < sp.CHUNK_HEADER_SIZE:
                raise sp.SparseError(
                    "bad_chunk_size",
                    f"文件 {fname} 第 {idx + 1} 个块（{type_label}）的 "
                    f"total_sz={total_sz} 与按块数 {chunk_blocks}、块大小 {blk_sz}、"
                    f"块头长 {chunk_hdr_sz} 及类型推算的 {expected_total} 不一致，"
                    "包已损坏。",
                    detail={"file": fname, "chunk_index": idx, "type": type_label,
                            "total_sz": total_sz, "expected_total": expected_total},
                )

            if off + total_sz > size:
                raise sp.SparseError(
                    "truncated_chunk",
                    f"文件 {fname} 第 {idx + 1} 个块（{type_label}）声明占 "
                    f"{total_sz} 字节，但文件在偏移 {off + total_sz} 处提前结束"
                    f"（文件共 {size} 字节），包已损坏。",
                    detail={"file": fname, "chunk_index": idx,
                            "end_offset": off + total_sz, "file_size": size},
                )

            start = cursor
            end = cursor + chunk_blocks
            if end > total_blocks:
                raise sp.SparseError(
                    "block_overflow",
                    f"文件 {fname} 第 {idx + 1} 个块（{type_label}）的绝对块地址 "
                    f"[{start}, {end}) 超出头部 total_blocks={total_blocks}，"
                    "块地址越界，包已损坏。",
                    detail={"file": fname, "chunk_index": idx,
                            "start_block": start, "end_block": end,
                            "total_blocks": total_blocks},
                )

            payload_off = off + chunk_hdr_sz
            fill = None
            if ctype == sp.CHUNK_FILL:
                f.seek(payload_off)
                fill = f.read(4)
                if len(fill) < 4:
                    raise sp.SparseError(
                        "truncated_chunk",
                        f"文件 {fname} 第 {idx + 1} 个 FILL 块的 4 字节填充值"
                        "在文件末尾被截断，包已损坏。",
                    )
                crc = crc_fill(fill, logical_payload, crc)
            elif ctype == sp.CHUNK_RAW:
                f.seek(payload_off)
                remaining = payload_len
                while remaining > 0:
                    buf = f.read(min(COPY_BUFFER, remaining))
                    if not buf:
                        raise sp.SparseError(
                            "truncated_chunk",
                            f"文件 {fname} 第 {idx + 1} 个 RAW 块负载读取中途结束，"
                            "包已截断。",
                        )
                    crc = zlib.crc32(buf, crc)
                    remaining -= len(buf)
            else:
                crc = sp._crc_zeros(logical_payload, crc)

            if store_chunks:
                chunks.append(ScanChunk(
                    index=idx, ctype=ctype, reserved=reserved,
                    block_start=start, block_count=chunk_blocks,
                    header_offset=off, payload_offset=payload_off,
                    total_sz=total_sz, fill=fill,
                ))

            cursor = end
            off += total_sz
            f.seek(off)

        if off != size:
            raise sp.SparseError(
                "trailing_bytes",
                f"文件 {fname} 全部 {total_chunks} 个块解析完毕后，文件末尾还剩 "
                f"{size - off} 个多余字节，不符合 sparse 文件结构，包已损坏。",
                detail={"file": fname, "trailing_bytes": size - off},
            )

        if cursor != total_blocks:
            raise sp.SparseError(
                "block_count_mismatch",
                f"文件 {fname} 所有块覆盖的块数合计为 {cursor}，与头部 "
                f"total_blocks={total_blocks} 不一致，包已损坏。",
                detail={"file": fname, "covered_blocks": cursor,
                        "total_blocks": total_blocks},
            )

    crc_logical = crc & 0xFFFFFFFF
    crc_file_zeroed, sha256 = _hash_file_zeroed(path)

    if image_checksum == crc_logical:
        scheme = "logical-image-crc32"
    elif image_checksum == crc_file_zeroed:
        scheme = "sparse-file-crc32-field-zeroed"
    else:
        raise sp.SparseError(
            "crc_mismatch",
            f"文件 {fname} 头部 CRC32 校验失败：头部记录 "
            f"0x{image_checksum:08X}，按解稀疏逻辑镜像计算为 "
            f"0x{crc_logical:08X}（按整包校验字段清零计算为 "
            f"0x{crc_file_zeroed:08X}）。包已损坏或校验值不正确，"
            "本次回刷包不予生成、不提供下载。",
            detail={
                "file": fname,
                "header_checksum": f"0x{image_checksum:08X}",
                "computed_logical_crc32": f"0x{crc_logical:08X}",
                "computed_file_zeroed_crc32": f"0x{crc_file_zeroed:08X}",
            },
        )

    return SparseScan(
        path=path, size=size, magic=magic, major=major, minor=minor,
        file_hdr_sz=file_hdr_sz, chunk_hdr_sz=chunk_hdr_sz,
        block_size=blk_sz, total_blocks=total_blocks,
        total_chunks=total_chunks, image_checksum=image_checksum,
        chunks=chunks, crc_logical=crc_logical,
        crc_file_zeroed=crc_file_zeroed, checksum_scheme=scheme, sha256=sha256,
    )


# ---------------------------------------------------------------------------
# 回刷包渲染（流式合并两份块序列）
# ---------------------------------------------------------------------------

@dataclass
class RestoreResult:
    output_path: Path
    output_size: int
    output_scan: SparseScan
    backup_scan: SparseScan
    trial_scan: SparseScan
    write_blocks: int                       # 试刷包 RAW/FILL 覆盖的块数
    trial_write_ranges: list[list[int]]     # 合并后的试写地址区间 [start,end)
    output_type_counts: dict[str, int]
    copied_raw_bytes: int                   # 从备份 RAW 原样拷贝的字节数
    fill_restored_blocks: int               # 由备份 FILL 还原的块数
    skipped_dc_blocks: int                 # 输出中 DONT_CARE 覆盖的块数
    output_crc32: int


def merged_write_ranges(scan: SparseScan) -> list[list[int]]:
    """把试刷包中相邻的 RAW/FILL 块合并成连续试写区间（DONT_CARE 断开）。"""
    ranges: list[list[int]] = []
    for ch in scan.chunks:
        if ch.ctype == sp.CHUNK_DONT_CARE:
            continue
        end = ch.block_start + ch.block_count
        if ranges and ranges[-1][1] == ch.block_start:
            ranges[-1][1] = end
        else:
            ranges.append([ch.block_start, end])
    return ranges


class ChunkStream:
    """按块顺序前向读取 sparse 文件的块描述符（驻留内存与块数无关）。

    结构/CRC 校验已由 :func:`scan_sparse_file` 完成；渲染阶段重新顺序读取
    12 字节块头与 FILL 的 4 字节模式。RAW 负载不经过本类缓存，由调用方
    在 ``payload_offset`` 处用 256 KiB 缓冲流式拷贝。
    """

    def __init__(self, path: str | Path, scan: "SparseScan"):
        self.path = Path(path)
        self._f = open(self.path, "rb")
        self.chunk_hdr_sz = scan.chunk_hdr_sz
        self.off = scan.file_hdr_sz
        self.size = scan.size
        self.cursor = 0          # 下一个块在逻辑镜像中的起始块号
        self.index = -1

    def close(self) -> None:
        try:
            self._f.close()
        except OSError:
            pass

    def __enter__(self) -> "ChunkStream":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    @property
    def fileobj(self):
        return self._f

    def next(self) -> Optional[ScanChunk]:
        if self.off + sp.CHUNK_HEADER_SIZE > self.size:
            return None
        self._f.seek(self.off)
        hdr = self._f.read(sp.CHUNK_HEADER_SIZE)
        if len(hdr) < sp.CHUNK_HEADER_SIZE:
            raise sp.SparseError(
                "truncated_chunk_header",
                f"读取 {self.path.name} 块头时文件意外结束，包已截断。",
            )
        ctype, reserved, chunk_blocks, total_sz = sp.CHUNK_STRUCT.unpack(hdr)
        block_start = self.cursor
        payload_off = self.off + self.chunk_hdr_sz
        fill = None
        if ctype == sp.CHUNK_FILL:
            self._f.seek(payload_off)
            fill = self._f.read(4)
            if len(fill) < 4:
                raise sp.SparseError(
                    "truncated_chunk",
                    f"读取 {self.path.name} 的 FILL 填充值时文件意外结束，包已截断。",
                )
        ch = ScanChunk(
            index=self.index + 1, ctype=ctype, reserved=reserved,
            block_start=block_start, block_count=chunk_blocks,
            header_offset=self.off, payload_offset=payload_off,
            total_sz=total_sz, fill=fill,
        )
        self.index += 1
        self.cursor += chunk_blocks
        self.off += total_sz
        return ch


def build_restore_package(backup_path: str | Path, trial_path: str | Path,
                          out_path: str | Path,
                          max_logical_bytes: int = sp.DEFAULT_MAX_LOGICAL_BYTES,
                          backup_label: str | None = None,
                          trial_label: str | None = None
                          ) -> RestoreResult:
    """校验两份输入并流式生成回刷 sparse 到 ``out_path``。

    全流程不保留逐块元数据列表、不展开逻辑镜像，内存占用与块数无关。
    成功后输出文件会再经 ``scan_sparse_file`` 独立自检（结构 + CRC）。
    任何失败都抛 ``sp.SparseError``；失败时不留最终输出文件。
    """
    backup_path = Path(backup_path)
    trial_path = Path(trial_path)
    out_path = Path(out_path)
    tmp_path = Path(str(out_path) + ".tmp")
    backup_disp = backup_label or backup_path.name
    trial_disp = trial_label or trial_path.name

    # 1) 完整结构 + CRC 校验；管线不需要块列表（渲染用 ChunkStream 重读）。
    backup = scan_sparse_file(backup_path, max_logical_bytes,
                              label=backup_disp, store_chunks=False)
    trial = scan_sparse_file(trial_path, max_logical_bytes,
                            label=trial_disp, store_chunks=False)

    if backup.block_size != trial.block_size:
        raise sp.SparseError(
            "layout_mismatch",
            f"两份包块大小不一致：刷前备份 {backup_disp} 为 "
            f"{backup.block_size} B，试刷包 {trial_disp} 为 "
            f"{trial.block_size} B。回刷包要求两份包块大小相同，请重新准备。",
            detail={
                "backup_block_size": backup.block_size,
                "trial_block_size": trial.block_size,
                "backup_file": backup_disp,
                "trial_file": trial_disp,
            },
        )

    if backup.total_blocks != trial.total_blocks or \
            backup.logical_size != trial.logical_size:
        raise sp.SparseError(
            "layout_mismatch",
            f"两份包逻辑长度不一致：刷前备份 {backup_disp} 为 "
            f"{backup.total_blocks} 块 × {backup.block_size} B = "
            f"{backup.logical_size} B（{sp.human_bytes(backup.logical_size)}）；"
            f"试刷包 {trial_disp} 为 {trial.total_blocks} 块 × "
            f"{trial.block_size} B = {trial.logical_size} B"
            f"（{sp.human_bytes(trial.logical_size)}）。回刷包要求逻辑长度相同。",
            detail={
                "backup_total_blocks": backup.total_blocks,
                "trial_total_blocks": trial.total_blocks,
                "backup_logical_size": backup.logical_size,
                "trial_logical_size": trial.logical_size,
                "backup_file": backup_disp,
                "trial_file": trial_disp,
            },
        )

    blk = backup.block_size
    total = backup.total_blocks

    type_counts = {"RAW": 0, "FILL": 0, "DONT_CARE": 0}
    ranges: list[list[int]] = []
    write_blocks = 0
    skipped_dc_blocks = 0
    copied_raw_bytes = 0
    fill_restored_blocks = 0
    out_chunks = 0
    crc = 0

    def note_trial_chunk(tc: ScanChunk) -> None:
        """累计试刷块统计，并把相邻试写块合并成展示用区间。"""
        nonlocal write_blocks, skipped_dc_blocks
        if tc.ctype == sp.CHUNK_DONT_CARE:
            skipped_dc_blocks += tc.block_count
            return
        write_blocks += tc.block_count
        end = tc.block_start + tc.block_count
        if ranges and ranges[-1][1] == tc.block_start:
            ranges[-1][1] = end
        else:
            ranges.append([tc.block_start, end])

    try:
        with ChunkStream(backup_path, backup) as bs, \
                ChunkStream(trial_path, trial) as ts, \
                open(tmp_path, "wb") as out:
            # 头部占位：total_chunks 与 image_crc32 最后回填（偏移 20 / 24）。
            out.write(sp.HEADER_STRUCT.pack(
                sp.SPARSE_MAGIC, 1, 0, sp.SPARSE_HEADER_SIZE,
                sp.CHUNK_HEADER_SIZE, blk, total, 0, 0,
            ))

            def emit_dc(count: int) -> None:
                nonlocal crc, out_chunks
                out.write(sp.CHUNK_STRUCT.pack(
                    sp.CHUNK_DONT_CARE, 0, count, sp.CHUNK_HEADER_SIZE))
                crc = sp._crc_zeros(count * blk, crc)
                out_chunks += 1
                type_counts["DONT_CARE"] += 1

            def emit_fill(count: int, pattern: bytes) -> None:
                nonlocal crc, out_chunks, fill_restored_blocks
                out.write(sp.CHUNK_STRUCT.pack(
                    sp.CHUNK_FILL, 0, count, sp.CHUNK_HEADER_SIZE + 4))
                out.write(pattern)
                crc = crc_fill(pattern, count * blk, crc)
                out_chunks += 1
                type_counts["FILL"] += 1
                fill_restored_blocks += count

            def emit_raw_from_backup(bc: ScanChunk, seg_start_block: int,
                                     count: int) -> None:
                """把备份 RAW 中块 [seg_start_block, +count) 的原字节原样写出。"""
                nonlocal crc, out_chunks, copied_raw_bytes
                length = count * blk
                src_off = bc.payload_offset + (seg_start_block - bc.block_start) * blk
                bf = bs.fileobj
                out.write(sp.CHUNK_STRUCT.pack(
                    sp.CHUNK_RAW, 0, count, sp.CHUNK_HEADER_SIZE + length))
                bf.seek(src_off)
                remaining = length
                while remaining > 0:
                    buf = bf.read(min(COPY_BUFFER, remaining))
                    if not buf:
                        raise sp.SparseError(
                            "truncated_chunk",
                            f"读取刷前备份 RAW 原字节时在偏移 {src_off} 附近提前结束，"
                            "备份包可能已截断，无法生成回刷包。",
                        )
                    out.write(buf)
                    crc = zlib.crc32(buf, crc)
                    remaining -= len(buf)
                    copied_raw_bytes += len(buf)
                out_chunks += 1
                type_counts["RAW"] += 1

            bc = bs.next()
            tc = ts.next()
            if bc is None or tc is None:
                raise sp.SparseError(
                    "block_count_mismatch",
                    "块序列在块 0 处提前结束，输入包结构异常。",
                )
            note_trial_chunk(tc)
            pos = 0

            while pos < total:
                b_end = bc.block_start + bc.block_count
                t_end = tc.block_start + tc.block_count
                end = min(b_end, t_end)
                count = end - pos
                if count <= 0:
                    raise sp.SparseError(
                        "bad_chunk",
                        f"合并块区间时在块 {pos} 得到非正长度 {count}，包结构异常。",
                    )

                if tc.ctype == sp.CHUNK_DONT_CARE:
                    # 试刷包此处不写 -> 回刷包一律跳过。
                    emit_dc(count)
                elif bc.ctype == sp.CHUNK_DONT_CARE:
                    # 试刷要写、备份却是 DONT_CARE：原值无记录。
                    raise sp.SparseError(
                        "backup_dont_care",
                        f"试刷包 {trial_disp} 要写到块号 {pos}（从 0 开始编号；对应工位第 "
                        f"{pos + 1} 块，从 1 开始编号），但刷前备份 {backup_disp} 在该地址是 "
                        f"DONT_CARE 块（备份第 {bc.index + 1} 个块，覆盖块 "
                        f"[{bc.block_start}, {b_end})），没有记录原始字节，无法恢复。"
                        f"第一个无法恢复的块号为 {pos}（0 基）/ 第 {pos + 1} 块"
                        "（1 基）；本次不生成回刷包、不提供下载。",
                        detail={
                            "code": "backup_dont_care",
                            "block_number": pos,
                            "block_number_1based": pos + 1,
                            "backup_file": backup_disp,
                            "trial_file": trial_disp,
                            "backup_chunk_index": bc.index,
                            "backup_chunk_type": "DONT_CARE",
                            "backup_range": [bc.block_start, b_end],
                            "trial_chunk_index": tc.index,
                            "trial_chunk_type": sp.chunk_type_name(tc.ctype),
                            "trial_range": [tc.block_start, t_end],
                        },
                    )
                elif bc.ctype == sp.CHUNK_RAW:
                    emit_raw_from_backup(bc, pos, count)
                else:  # 备份 FILL：用备份原 4 字节模式还原
                    emit_fill(count, bc.fill or b"\x00\x00\x00\x00")

                pos = end
                if pos == total:
                    break
                if end == b_end:
                    bc = bs.next()
                    if bc is None:
                        raise sp.SparseError(
                            "block_count_mismatch",
                            f"备份块序列在块 {pos} 处提前结束，包结构异常。",
                        )
                if end == t_end:
                    tc = ts.next()
                    if tc is None:
                        raise sp.SparseError(
                            "block_count_mismatch",
                            f"试刷块序列在块 {pos} 处提前结束，包结构异常。",
                        )
                    note_trial_chunk(tc)

            crc_final = crc & 0xFFFFFFFF
            out.seek(20)
            out.write(struct.pack("<I", out_chunks))
            out.seek(24)
            out.write(struct.pack("<I", crc_final))
            out.flush()
            os.fsync(out.fileno())

        # 成品必须能独立通过现有 sparse 校验（同一套结构 + CRC 规则）；
        # 自检只取头部/CRC 结论，不保留成品块列表。
        output_scan = scan_sparse_file(
            tmp_path, max_logical_bytes, label=out_path.name, store_chunks=False)
        if output_scan.block_size != blk or output_scan.total_blocks != total:
            raise sp.SparseError(
                "internal_error",
                "生成的回刷包块大小/逻辑长度与输入不一致（内部错误）。",
            )
        os.replace(tmp_path, out_path)
    except BaseException:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        raise

    return RestoreResult(
        output_path=out_path,
        output_size=out_path.stat().st_size,
        output_scan=output_scan,
        backup_scan=backup,
        trial_scan=trial,
        write_blocks=write_blocks,
        trial_write_ranges=ranges,
        output_type_counts=type_counts,
        copied_raw_bytes=copied_raw_bytes,
        fill_restored_blocks=fill_restored_blocks,
        skipped_dc_blocks=skipped_dc_blocks,
        output_crc32=output_scan.image_checksum,
    )


def restore_filename(backup_name: str, trial_name: str = "") -> str:
    """下载文件名：<备份名去扩展名>-restore.sparse（尽量 ASCII 安全）。"""
    stem = Path(backup_name or "backup").stem
    stem = sp_re_sub(stem) or "backup"
    return f"{stem}-restore.sparse"


def sp_re_sub(stem: str) -> str:
    import re
    return re.sub(r"[^A-Za-z0-9._-]+", "_", stem).strip("._-")


# ---------------------------------------------------------------------------
# 确定性示例对 / 测试夹具构造（不展开逻辑镜像，文件本身保持很小）
# ---------------------------------------------------------------------------

def build_sparse_file(block_size: int, total_blocks: int,
                      specs: list[tuple[int, int, Optional[bytes]]]) -> bytes:
    """按块规格构造一份带正确头部 CRC32 的 sparse v1.0 文件。

    ``specs`` 每项为 ``(chunk_type, block_count, payload)``：
      * RAW：payload 必须是 ``block_count * block_size`` 字节原始数据；
      * FILL：payload 为 4 字节填充模式；
      * DONT_CARE：payload 为 None。
    规格必须从块 0 连续覆盖到 ``total_blocks``。CRC 增量计算，不分配逻辑镜像。
    """
    out = bytearray()
    crc = 0
    covered = 0
    for ctype, count, payload in specs:
        if count <= 0:
            raise ValueError("chunk block count must be positive")
        if ctype == sp.CHUNK_RAW:
            if not isinstance(payload, (bytes, bytearray)) or \
                    len(payload) != count * block_size:
                raise ValueError("RAW payload length mismatch")
            out += sp.CHUNK_STRUCT.pack(
                ctype, 0, count, sp.CHUNK_HEADER_SIZE + len(payload))
            out += payload
            crc = zlib.crc32(bytes(payload), crc)
        elif ctype == sp.CHUNK_FILL:
            if not isinstance(payload, (bytes, bytearray)) or len(payload) != 4:
                raise ValueError("FILL payload must be 4 bytes")
            pat = bytes(payload)
            out += sp.CHUNK_STRUCT.pack(
                ctype, 0, count, sp.CHUNK_HEADER_SIZE + 4)
            out += pat
            crc = crc_fill(pat, count * block_size, crc)
        elif ctype == sp.CHUNK_DONT_CARE:
            out += sp.CHUNK_STRUCT.pack(
                ctype, 0, count, sp.CHUNK_HEADER_SIZE)
            crc = sp._crc_zeros(count * block_size, crc)
        else:
            raise ValueError(f"unsupported chunk type 0x{ctype:04X}")
        covered += count
    if covered != total_blocks:
        raise ValueError(f"specs cover {covered} blocks but total={total_blocks}")

    header = sp.HEADER_STRUCT.pack(
        sp.SPARSE_MAGIC, 1, 0, sp.SPARSE_HEADER_SIZE, sp.CHUNK_HEADER_SIZE,
        block_size, total_blocks, len(specs), crc & 0xFFFFFFFF,
    )
    return bytes(header + out)


def _marker_block(seed: int, size: int, tag: str) -> bytes:
    prefix = f"RESTORE-DEMO {tag} seed=0x{seed:02X} blk={size}\n".encode("ascii")
    buf = bytearray(size)
    buf[:len(prefix)] = prefix
    for i in range(len(prefix), size):
        buf[i] = (i * 31 + seed * 7 + (i >> 8)) & 0xFF
    return bytes(buf)


def build_demo_pair(conflict: bool = False) -> tuple[bytes, bytes]:
    """构造网页示例用的一对小包（blk=4096，16 块，约 12 KiB 量级）。

    成功对覆盖：备份全零 RAW 块、非零 RAW 块、两种 FILL（含全零 FILL）、
    DONT_CARE 区间；试刷包的写地址全部落在备份有原值的区间。

    冲突对把试刷包的一个 RAW 块放到备份 DONT_CARE 的块 5（0 基），
    用于演示 ``backup_dont_care`` 报错与第一个无法恢复块号。
    """
    blk = 4096
    n = 16
    zero_block = b"\x00" * blk
    marker_b1 = _marker_block(0xB1, blk, "backup-block-1")
    marker_b6 = _marker_block(0xB6, blk, "backup-block-6")
    fill_11 = struct.pack("<I", 0x11223344)
    fill_aa = struct.pack("<I", 0xAABBCCDD)
    fill_zero = b"\x00\x00\x00\x00"
    trial_raw_0 = _marker_block(0x70, blk, "trial-raw-0")
    trial_raw_6 = _marker_block(0x76, blk, "trial-raw-6")

    backup_specs = [
        (sp.CHUNK_RAW, 1, zero_block),       # 块 0：原值全零，必须显式写回
        (sp.CHUNK_RAW, 1, marker_b1),         # 块 1
        (sp.CHUNK_FILL, 2, fill_11),          # 块 2..3
        (sp.CHUNK_DONT_CARE, 2, None),        # 块 4..5：无原值
        (sp.CHUNK_RAW, 1, marker_b6),         # 块 6
        (sp.CHUNK_FILL, 2, fill_aa),          # 块 7..8
        (sp.CHUNK_FILL, 1, fill_zero),        # 块 9：FILL 全零，也要写
        (sp.CHUNK_DONT_CARE, 6, None),        # 块 10..15
    ]
    backup = build_sparse_file(blk, n, backup_specs)

    if not conflict:
        trial_specs = [
            (sp.CHUNK_RAW, 2, trial_raw_0 * 2),          # 块 0..1 试写
            (sp.CHUNK_FILL, 2, struct.pack("<I", 0xDEADBEEF)),  # 块 2..3
            (sp.CHUNK_DONT_CARE, 2, None),               # 块 4..5 跳过
            (sp.CHUNK_RAW, 1, trial_raw_6),              # 块 6
            (sp.CHUNK_RAW, 3, _marker_block(0x77, blk, "trial-raw-7") * 3),  # 7..9
            (sp.CHUNK_DONT_CARE, 6, None),               # 块 10..15
        ]
    else:
        # 块 5 是备份 DONT_CARE [4,6) 内的第一个试写块 -> 应报 block_number=5。
        trial_specs = [
            (sp.CHUNK_RAW, 4, _marker_block(0xC0, blk, "conflict-raw-0") * 4),  # 0..3
            (sp.CHUNK_DONT_CARE, 1, None),               # 块 4 跳过
            (sp.CHUNK_RAW, 1, _marker_block(0xC5, blk, "conflict-raw-5")),      # 块 5 冲突
            (sp.CHUNK_RAW, 4, _marker_block(0xC6, blk, "conflict-raw-6") * 4),  # 6..9
            (sp.CHUNK_DONT_CARE, 6, None),               # 块 10..15
        ]
    trial = build_sparse_file(blk, n, trial_specs)
    return backup, trial
