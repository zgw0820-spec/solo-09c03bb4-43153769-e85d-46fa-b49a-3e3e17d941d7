#!/usr/bin/env python3
"""生成随仓库附带的样包 samples/sample-android-sparse-v1.sparse。

网页端的 /api/sample 与本脚本调用同一个 app.sparse.build_sample()，
因此仓库里的样包与网页“用样包试分卷”拿到的字节完全一致。

用法（仓库根目录）：python3 scripts/dump_sample.py [输出路径]
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import sparse as sp  # noqa: E402


def main() -> int:
    out_path = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "samples" / "sample-android-sparse-v1.sparse"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    data = sp.build_sample()
    img = sp.parse_sparse(data)
    plans = sp.plan_volumes(img, sp.SAMPLE_LIMIT)
    out_path.write_bytes(data)
    print(f"wrote {out_path} ({len(data)} bytes)")
    print(f"block_size={img.block_size} total_blocks={img.total_blocks} "
          f"logical={img.logical_size} chunks={img.total_chunks} "
          f"crc=0x{img.image_checksum:08X} scheme={img.checksum_scheme}")
    print(f"at suggested limit {sp.SAMPLE_LIMIT}: {len(plans)} volumes -> "
          + ", ".join(f"vol{i}:{p.size}B" for i, p in enumerate(plans)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
