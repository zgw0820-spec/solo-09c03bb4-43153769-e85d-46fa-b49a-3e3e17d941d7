"""Docker 构建期自检：样包分卷链路 + 回刷包制备链路。

镜像构建时由 Dockerfile 执行 ``python -m app._buildcheck``；
也可在仓库根目录手动运行：``python3 -B -m app._buildcheck``。
不启动 HTTP 服务、不依赖任何第三方包。
"""
from __future__ import annotations

import tempfile
from pathlib import Path

from . import restore as rs
from . import sparse as sp


def main() -> int:
    sample = sp.build_sample()
    img = sp.parse_sparse(sample)
    plans = sp.plan_volumes(img, sp.SAMPLE_LIMIT)
    assert sum(p.size for p in plans) > len(sample)
    print(f"splitter build self-check ok: {len(sample)} B sample, "
          f"{len(plans)} volumes at limit {sp.SAMPLE_LIMIT}")

    with tempfile.TemporaryDirectory(prefix="buildcheck-") as td:
        d = Path(td)

        # 成功对：生成回刷包并被现有 sparse 校验独立通过
        backup, trial = rs.build_demo_pair(conflict=False)
        (d / "backup.sparse").write_bytes(backup)
        (d / "trial.sparse").write_bytes(trial)
        res = rs.build_restore_package(
            d / "backup.sparse", d / "trial.sparse", d / "restore.sparse")
        out = sp.parse_sparse((d / "restore.sparse").read_bytes())
        assert out.block_size == 4096 and out.total_blocks == 16
        assert out.checksum_scheme == "logical-image-crc32"
        print(f"restore build self-check ok: {res.output_size} B restore, "
              f"crc=0x{res.output_crc32:08X}, chunks={out.total_chunks}")

        # 冲突对：必须报第一个无法恢复块号 5 且不产出成品
        cb, ct = rs.build_demo_pair(conflict=True)
        (d / "cb.sparse").write_bytes(cb)
        (d / "ct.sparse").write_bytes(ct)
        try:
            rs.build_restore_package(d / "cb.sparse", d / "ct.sparse",
                                     d / "conflict.sparse")
        except sp.SparseError as e:
            assert e.code == "backup_dont_care", e.code
            assert e.detail["block_number"] == 5, e.detail
            assert not (d / "conflict.sparse").exists()
            print("restore conflict build self-check ok: "
                  "first unrecoverable block=5 (0-based)")
        else:
            raise AssertionError("conflict pair must be rejected")

    print("build self-check all passed ✅")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
