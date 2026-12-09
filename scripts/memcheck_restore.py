#!/usr/bin/env python3
"""内存约束核验：两份输入磁盘上均 < 1 MiB、逻辑长度均为 512 MiB 时，
从上传到下载，服务进程的峰值 RSS 较操作前基线最多增加 64 MiB。

做法：
  1. 用 app.restore 的增量 CRC 构造两份“小文件 + 超大逻辑长度”的 sparse 对
     （blk=4096, total_blocks=131072 => 512 MiB；文件各约 16 KiB）；
  2. 以子进程启动真实服务 `python3 -B -m app.server`（独立 DATA_DIR/端口）；
  3. 读 /proc/<pid>/status 的 VmRSS 作为操作前基线；
  4. 后台线程每 5 ms 采样 VmRSS，同时完成 multipart 上传 + 作业 JSON + 下载；
  5. 用现有 app.sparse.parse_sparse 校验下载成品；
  6. 比较采样峰值（并参考 VmHWM）与基线，断言增量 <= 64 MiB。

用法（仓库根目录）：python3 -B scripts/memcheck_restore.py
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import restore as rs  # noqa: E402
from app import sparse as sp  # noqa: E402

LIMIT_MIB = 64
BLK = 4096
TOTAL_BLOCKS = 131072  # 131072 * 4096 = 512 MiB


def marker(seed: int, size: int, tag: str) -> bytes:
    prefix = f"MEMCHECK {tag} seed={seed}\n".encode()
    buf = bytearray(size)
    buf[:len(prefix)] = prefix
    for i in range(len(prefix), size):
        buf[i] = (i * 31 + seed * 7 + (i >> 8)) & 0xFF
    return bytes(buf)


def build_pair() -> tuple[bytes, bytes]:
    zero = b"\x00" * BLK
    m1 = marker(0xA1, BLK, "backup-block-1")
    m2 = marker(0xB2, BLK, "backup-raw-64098")
    p1 = __import__("struct").pack("<I", 0x11223344)
    p2 = __import__("struct").pack("<I", 0xAABBCCDD)
    covered = 1 + 1 + 4096 + 60000 + 2  # 64100
    tail = TOTAL_BLOCKS - covered      # 66972
    backup = rs.build_sparse_file(BLK, TOTAL_BLOCKS, [
        (sp.CHUNK_RAW, 1, zero),
        (sp.CHUNK_RAW, 1, m1),
        (sp.CHUNK_FILL, 4096, p1),
        (sp.CHUNK_DONT_CARE, 60000, None),
        (sp.CHUNK_RAW, 2, m2 * 2),
        (sp.CHUNK_FILL, tail, p2),
    ])
    t1 = marker(0xC1, BLK, "trial-raw-0")
    t2 = marker(0xC2, BLK, "trial-raw-64098")
    trial = rs.build_sparse_file(BLK, TOTAL_BLOCKS, [
        (sp.CHUNK_RAW, 2, t1 * 2),
        (sp.CHUNK_FILL, 4096, __import__("struct").pack("<I", 0xDEADBEEF)),
        (sp.CHUNK_DONT_CARE, 60000, None),
        (sp.CHUNK_RAW, 2, t2 * 2),
        (sp.CHUNK_FILL, tail, __import__("struct").pack("<I", 0xCAFEBABE)),
    ])
    return backup, trial


def free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def read_vm_kb(pid: int, field: str) -> int | None:
    try:
        for line in Path(f"/proc/{pid}/status").read_text().splitlines():
            if line.startswith(field + ":"):
                return int(line.split()[1])  # kB
    except (FileNotFoundError, ProcessLookupError):
        return None
    return None


def multipart_body(backup: bytes, trial: bytes) -> tuple[bytes, str]:
    boundary = "----memcheckRestoreBoundary"
    parts = bytearray()
    for name, fn, data in (("backup", "mem-backup.sparse", backup),
                           ("trial", "mem-trial.sparse", trial)):
        parts += f"--{boundary}\r\n".encode()
        parts += (f'Content-Disposition: form-data; name="{name}"; '
                  f'filename="{fn}"\r\n').encode()
        parts += b"Content-Type: application/octet-stream\r\n\r\n"
        parts += data
        parts += b"\r\n"
    parts += f"--{boundary}--\r\n".encode()
    return bytes(parts), f"multipart/form-data; boundary={boundary}"


def wait_health(port: int, timeout: float = 20.0) -> None:
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health",
                                        timeout=2) as r:
                if r.status == 200:
                    return
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(0.2)
    raise RuntimeError(f"服务未就绪：{last}")


def main() -> int:
    backup, trial = build_pair()
    print(f"夹具：backup={len(backup)} B, trial={len(trial)} B "
          f"（均 < 1 MiB）；逻辑长度={TOTAL_BLOCKS * BLK} B = 512 MiB")
    assert len(backup) < 1024 * 1024 and len(trial) < 1024 * 1024

    workdir = Path(tempfile.mkdtemp(prefix="memcheck-restore-"))
    data_dir = workdir / "data"
    data_dir.mkdir()
    port = free_port()
    env = {**os.environ, "DATA_DIR": str(data_dir), "PORT": str(port),
           "HOST": "127.0.0.1", "PYTHONUNBUFFERED": "1"}
    log = open(workdir / "server.log", "wb")
    proc = subprocess.Popen(
        [sys.executable, "-B", "-m", "app.server"],
        cwd=str(ROOT), env=env, stdout=log, stderr=subprocess.STDOUT,
    )
    sampler_stop = threading.Event()
    sampled_max_kb = 0
    sample_count = 0

    def sample_loop() -> None:
        nonlocal sampled_max_kb, sample_count
        while not sampler_stop.is_set():
            rss = read_vm_kb(proc.pid, "VmRSS")
            if rss is not None:
                sample_count += 1
                sampled_max_kb = max(sampled_max_kb, rss)
            time.sleep(0.005)

    try:
        wait_health(port)
        time.sleep(0.5)  # 让启动期分配完全落定
        base_kb = read_vm_kb(proc.pid, "VmRSS") or 0
        hwm_before = read_vm_kb(proc.pid, "VmHWM") or 0
        print(f"服务 PID={proc.pid} 操作前基线 VmRSS={base_kb / 1024:.2f} MiB "
              f"（启动期 VmHWM={hwm_before / 1024:.2f} MiB）")

        sampler = threading.Thread(target=sample_loop, daemon=True)
        sampler.start()
        t0 = time.time()

        body, ct = multipart_body(backup, trial)
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/restore/jobs", data=body,
            headers={"Content-Type": ct, "Content-Length": str(len(body))},
            method="POST")
        with urllib.request.urlopen(req, timeout=120) as r:
            job = json.loads(r.read())
        jid = job["job_id"]
        print(f"上传+生成完成：job={jid} 耗时 {time.time() - t0:.2f}s，"
              f"回刷包 {job['restore']['size']} B，"
              f"write_blocks={job['restore']['write_blocks']}")

        with urllib.request.urlopen(
                f"http://127.0.0.1:{port}{job['download_url']}", timeout=60) as r:
            out = r.read()
            crc_hdr = r.headers.get("X-Restore-Crc32")
        dl_time = time.time() - t0
        print(f"下载完成：{len(out)} B，X-Restore-Crc32={crc_hdr}，"
              f"上传到下载总耗时 {dl_time:.2f}s")

        sampler_stop.set()
        sampler.join(timeout=2)
        time.sleep(0.1)
        hwm_after = read_vm_kb(proc.pid, "VmHWM") or 0
        rss_after = read_vm_kb(proc.pid, "VmRSS") or 0

        # 成品必须通过现有 sparse 校验
        img = sp.parse_sparse(out)
        assert img.block_size == BLK and img.total_blocks == TOTAL_BLOCKS
        assert img.checksum_scheme == "logical-image-crc32"
        print(f"成品通过现有 parse_sparse：blk={img.block_size} "
              f"blocks={img.total_blocks} chunks={img.total_chunks} "
              f"crc=0x{img.image_checksum:08X}")

        peak_kb = max(sampled_max_kb, rss_after)
        delta_kb = peak_kb - base_kb
        delta_hwm_kb = max(0, hwm_after - base_kb)
        print("-" * 64)
        print(f"采样次数={sample_count}；操作期采样峰值 VmRSS="
              f"{sampled_max_kb / 1024:.2f} MiB；操作后 VmRSS={rss_after / 1024:.2f} MiB")
        print(f"生命周期 VmHWM={hwm_after / 1024:.2f} MiB（操作前 HWM="
              f"{hwm_before / 1024:.2f}）")
        print(f"较操作前基线的峰值增量：{delta_kb / 1024:.2f} MiB "
              f"（HWM 口径 {delta_hwm_kb / 1024:.2f} MiB）；上限 {LIMIT_MIB} MiB")

        ok = delta_kb <= LIMIT_MIB * 1024 and delta_hwm_kb <= LIMIT_MIB * 1024
        print("MEMCHECK", "PASS ✅" if ok else "FAIL ❌（RSS 增量超过 64 MiB）")
        return 0 if ok else 1
    finally:
        sampler_stop.set()
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        log.close()


if __name__ == "__main__":
    raise SystemExit(main())
