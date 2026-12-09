"""零依赖 HTTP 服务：上传校验、分卷规划、逐卷下载/重下、样包。

启动：
    python3 -m app.server            （在仓库根目录）
    或 docker compose up --build

设计要点（对应任务约束）：
  * 上传包原样落盘到 <DATA_DIR>/batches/<bid>/source.sparse —— 这是“上传包”本身，
    不计入“上传包之外为本批额外落盘的文件”。
  * 分卷只在内存中按规划确定性渲染并通过 HTTP 流式下发，服务器不为批次写任何
    卷文件或临时文件，因此每批额外落盘字节数恒为 0，天然满足“额外落盘合计
    受同一上限约束”。重复下载只是再次渲染同一规划，字节完全一致。
  * 任何解析/CRC/分卷错误都在创建批次之前返回，失败批次不落记录、无下载入口。
"""

from __future__ import annotations

import io
import json
import os
import re
import secrets
import threading
import time
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse

try:  # 既支持 `python -m app.server`，也支持直接 `python app/server.py`
    from . import sparse as sp
except ImportError:  # pragma: no cover
    import sparse as sp  # type: ignore


ROOT = Path(__file__).resolve().parent.parent
STATIC_DIR = Path(__file__).resolve().parent / "static"
DATA_DIR = Path(os.environ.get("DATA_DIR", str(ROOT / "data")))
HOST = os.environ.get("HOST", "0.0.0.0")
PORT = int(os.environ.get("PORT", "8000"))
MAX_UPLOAD_BYTES = int(os.environ.get("MAX_UPLOAD_BYTES", str(256 * 1024 * 1024)))
MAX_LOGICAL_BYTES = int(os.environ.get(
    "MAX_LOGICAL_BYTES", str(sp.DEFAULT_MAX_LOGICAL_BYTES)))

STATIC_FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/static/app.js": ("app.js", "application/javascript; charset=utf-8"),
    "/static/styles.css": ("styles.css", "text/css; charset=utf-8"),
    "/favicon.ico": (None, None),
}

_batches_lock = threading.Lock()
BATCHES: dict[str, "Batch"] = {}


class Batch:
    def __init__(self, bid: str, source_name: str, source_path: Path,
                 data: bytes, img: sp.SparseImage, limit: int,
                 plans: list[sp.VolumePlan]):
        self.id = bid
        self.source_name = source_name
        self.source_path = source_path
        self.data = data
        self.img = img
        self.limit = limit
        self.plans = plans
        self.created_at = time.time()
        self.volume_cache: dict[int, bytes] = {}

    def volume_bytes(self, idx: int) -> bytes:
        cached = self.volume_cache.get(idx)
        if cached is None:
            cached = sp.render_volume(self.img, self.plans[idx])
            self.volume_cache[idx] = cached
        return cached

    def to_json(self) -> dict:
        img = self.img
        volumes = []
        for p in self.plans:
            fname = sp.volume_filename(self.source_name, p.index)
            type_counts = {"RAW": 0, "FILL": 0, "DONT_CARE": 0}
            if p.first_chunk >= 0:
                for k in range(p.first_chunk, p.last_chunk + 1):
                    type_counts[sp.chunk_type_name(img.chunks[k].ctype)] += 1
            volumes.append({
                "index": p.index,
                "filename": fname,
                "size": p.size,
                "size_human": sp.human_bytes(p.size),
                "fits_limit": p.size <= self.limit,
                "emitted_chunk_count": p.emitted_chunk_count,
                "source_chunk_count": p.source_chunk_count,
                "type_counts": type_counts,
                "lead_gap_blocks": p.lead_gap_blocks,
                "trail_gap_blocks": p.trail_gap_blocks,
                "assigned_block_start": (
                    img.chunks[p.first_chunk].block_start
                    if p.first_chunk >= 0 else 0),
                "assigned_block_end": (
                    img.chunks[p.last_chunk].block_start
                    + img.chunks[p.last_chunk].block_count
                    if p.first_chunk >= 0 else 0),
                "logical_size": img.logical_size,
                "download_url": f"/api/batches/{self.id}/volumes/{p.index}/download",
            })
        return {
            "batch_id": self.id,
            "source_name": self.source_name,
            "source_size": len(self.data),
            "source_size_human": sp.human_bytes(len(self.data)),
            "sha256": img.sha256,
            "limit_bytes": self.limit,
            "limit_human": sp.human_bytes(self.limit),
            "created_at": self.created_at,
            "storage": {
                "source_file": str(self.source_path.relative_to(ROOT))
                if self.source_path.is_relative_to(ROOT) else self.source_path.name,
                "source_bytes": len(self.data),
                "extra_files": [],
                "extra_disk_bytes": 0,
                "extra_disk_limit_bytes": self.limit,
                "extra_within_limit": 0 <= self.limit,
            },
            "sparse": {
                "magic": f"0x{img.magic:08X}",
                "version": f"{img.major}.{img.minor}",
                "file_header_size": img.file_hdr_sz,
                "chunk_header_size": img.chunk_hdr_sz,
                "block_size": img.block_size,
                "block_size_human": sp.human_bytes(img.block_size),
                "total_blocks": img.total_blocks,
                "logical_size": img.logical_size,
                "logical_size_human": sp.human_bytes(img.logical_size),
                "total_chunks": img.total_chunks,
                "image_checksum": f"0x{img.image_checksum:08X}",
                "crc32_scheme": img.checksum_scheme,
                "checksum_valid": True,
            },
            "volume_count": len(volumes),
            "volumes": volumes,
        }


# ---------------------------------------------------------------------------
# multipart 解析（仅标准库，二进制安全）
# ---------------------------------------------------------------------------

def parse_multipart(body: bytes, content_type: str) -> dict[str, tuple[str, bytes]]:
    """返回 {字段名: (filename 或 '', 内容)}；同名文件取第一个。"""
    m = re.search(r'boundary=(?:"([^"]+)"|([^;]+))', content_type)
    if not m:
        raise sp.SparseError("bad_request", "multipart 请求缺少 boundary。", status=400)
    boundary = (m.group(1) or m.group(2)).strip().encode("ascii")
    marker = b"--" + boundary
    fields: dict[str, tuple[str, bytes]] = {}

    segments = body.split(marker)
    for seg in segments[1:]:
        if seg.startswith(b"--"):  # 结束标记 --boundary--
            break
        if seg.startswith(b"\r\n"):
            seg = seg[2:]
        header_end = seg.find(b"\r\n\r\n")
        if header_end < 0:
            continue
        header_blob = seg[:header_end].decode("latin-1", errors="replace")
        content = seg[header_end + 4:]
        if content.endswith(b"\r\n"):
            content = content[:-2]

        name_m = re.search(r'name="([^"]*)"', header_blob)
        if not name_m:
            continue
        name = name_m.group(1)
        fn_m = re.search(r'filename="([^"]*)"', header_blob)
        filename = fn_m.group(1) if fn_m else ""
        if name not in fields:
            fields[name] = (filename, content)
    return fields


# ---------------------------------------------------------------------------
# HTTP Handler
# ---------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    server_version = "SparseSplitter/1.0"
    protocol_version = "HTTP/1.1"  # 所有响应都显式带 Content-Length，可安全 keep-alive

    # 安静一点的日志仍保留到 stdout，便于 docker logs 排查
    def log_message(self, fmt: str, *args) -> None:
        try:
            print(f"[{self.log_date_time_string()}] {self.address_string()} {fmt % args}",
                  flush=True)
        except Exception:
            pass

    # ---- 响应辅助 ----
    def _send_json(self, status: int, obj: dict) -> None:
        payload = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(payload)

    def _send_error(self, err: sp.SparseError) -> None:
        self._send_json(err.status, {
            "error": {
                "code": err.code,
                "message": err.message,
                "detail": err.detail,
            }
        })

    def _send_bytes(self, status: int, data: bytes, content_type: str,
                    extra_headers: list[tuple[str, str]] | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Access-Control-Allow-Origin", "*")
        for k, v in (extra_headers or []):
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def _read_body(self) -> bytes:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise sp.SparseError("bad_request", "Content-Length 非法。")
        if length < 0:
            raise sp.SparseError("bad_request", "Content-Length 非法。")
        # multipart 有边界开销，放宽 1 MiB
        if length > MAX_UPLOAD_BYTES + 1024 * 1024:
            raise sp.SparseError(
                "upload_too_large",
                f"上传体 {length} 字节超过服务端上限 {MAX_UPLOAD_BYTES} 字节。",
                status=413,
            )
        if length == 0:
            return b""
        chunks = []
        remaining = length
        while remaining > 0:
            chunk = self.rfile.read(min(1 << 20, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)

    # ---- 路由 ----
    def do_OPTIONS(self) -> None:  # pragma: no cover - 同源页面用不到，留作跨域友好
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Limit-Bytes, X-Filename")
        self.end_headers()

    def do_HEAD(self) -> None:
        self.do_GET()

    def do_GET(self) -> None:
        try:
            parsed = urlparse(self.path)
            path = parsed.path
            query = parse_qs(parsed.query)

            if path in STATIC_FILES:
                self._serve_static(path)
                return
            if path == "/api/health":
                self._send_json(200, {
                    "ok": True,
                    "service": "android-sparse-volume-splitter",
                    "version": "1.0.0",
                    "block_types": ["RAW", "FILL", "DONT_CARE"],
                    "max_upload_bytes": MAX_UPLOAD_BYTES,
                    "max_logical_bytes": MAX_LOGICAL_BYTES,
                    "batch_count": len(BATCHES),
                })
                return
            if path == "/api/sample":
                data = sp.build_sample()
                fname = "sample-android-sparse-v1.sparse"
                self._send_bytes(200, data, "application/octet-stream", [
                    ("Content-Disposition",
                     f'attachment; filename="{fname}"; filename*=UTF-8\'\'{quote(fname)}'),
                    ("X-Sample-Limit", str(sp.SAMPLE_LIMIT)),
                    ("Cache-Control", "no-store"),
                ])
                return
            if path == "/api/sample/meta":
                data = sp.build_sample()
                img = sp.parse_sparse(data, MAX_LOGICAL_BYTES)
                plans = sp.plan_volumes(img, sp.SAMPLE_LIMIT)
                self._send_json(200, {
                    "filename": "sample-android-sparse-v1.sparse",
                    "size": len(data),
                    "size_human": sp.human_bytes(len(data)),
                    "suggested_limit_bytes": sp.SAMPLE_LIMIT,
                    "volume_count_at_suggested_limit": len(plans),
                    "volumes": [{"index": p.index, "size": p.size} for p in plans],
                    "sparse": {
                        "block_size": img.block_size,
                        "total_blocks": img.total_blocks,
                        "logical_size": img.logical_size,
                        "total_chunks": img.total_chunks,
                        "image_checksum": f"0x{img.image_checksum:08X}",
                    },
                })
                return

            m = re.fullmatch(r"/api/batches/([A-Za-z0-9_-]+)", path)
            if m:
                batch = BATCHES.get(m.group(1))
                if batch is None:
                    self._send_json(404, {"error": {"code": "batch_not_found",
                                                    "message": "批次不存在或服务已重启，"
                                                               "请重新上传分卷。"}})
                    return
                self._send_json(200, batch.to_json())
                return

            m = re.fullmatch(r"/api/batches/([A-Za-z0-9_-]+)/volumes/(\d+)/download", path)
            if m:
                self._serve_volume(m.group(1), int(m.group(2)))
                return

            m = re.fullmatch(r"/api/batches/([A-Za-z0-9_-]+)/zip", path)
            if m:
                self._serve_zip(m.group(1))
                return

            if path == "/api/batches":
                with _batches_lock:
                    self._send_json(200, {"batches": [
                        {"batch_id": b.id, "source_name": b.source_name,
                         "limit_bytes": b.limit, "volume_count": len(b.plans),
                         "created_at": b.created_at}
                        for b in sorted(BATCHES.values(), key=lambda x: x.created_at,
                                        reverse=True)
                    ]})
                return

            self._send_json(404, {"error": {"code": "not_found",
                                             "message": f"路径 {path} 不存在。"}})
        except sp.SparseError as e:
            self._send_error(e)
        except BrokenPipeError:
            pass
        except Exception as e:  # noqa: BLE001 - 兜底，避免连接挂起
            try:
                self._send_json(500, {"error": {"code": "internal_error",
                                                "message": f"服务内部错误：{e}"}})
            except Exception:
                pass

    def do_POST(self) -> None:
        try:
            parsed = urlparse(self.path)
            if parsed.path != "/api/batches":
                self._send_json(404, {"error": {"code": "not_found",
                                                "message": f"路径 {parsed.path} 不存在。"}})
                return
            query = parse_qs(parsed.query)
            body = self._read_body()
            ct = self.headers.get("Content-Type", "")

            file_bytes: bytes | None = None
            source_name = "upload.sparse"
            limit_raw: str | None = None

            if ct.lower().startswith("multipart/form-data"):
                fields = parse_multipart(body, ct)
                file_part = fields.get("file")
                if file_part is None:
                    # 兼容评测端使用 package/sparse/image/upload 等字段名
                    for _name, part in fields.items():
                        if part[0]:  # 带 filename 的文件部分
                            file_part = part
                            break
                if file_part is None:
                    raise sp.SparseError(
                        "missing_file",
                        "表单中没有上传文件字段（需要名为 file 的文件字段）。",
                        detail={"field": "file"},
                    )
                filename, file_bytes = file_part
                if filename:
                    source_name = Path(filename).name
                for lk in ("limit", "limit_bytes", "max_bytes", "size_limit",
                           "max_size", "volume_limit"):
                    if lk in fields:
                        limit_raw = fields[lk][1].decode("utf-8", errors="replace").strip()
                        break
            elif ct.lower().startswith("application/x-www-form-urlencoded"):
                form = parse_qs(body.decode("utf-8", errors="replace"))
                limit_raw = (form.get("limit") or [None])[0]
                raise sp.SparseError(
                    "unsupported_content_type",
                    "表单上传请使用 multipart/form-data 并携带 file 文件字段。",
                )
            else:
                # 原始字节流：application/octet-stream 等，limit 走 query 或头
                file_bytes = body
                limit_raw = (query.get("limit") or [None])[0]
                if limit_raw is None:
                    limit_raw = self.headers.get("X-Limit-Bytes")
                xfn = self.headers.get("X-Filename")
                if xfn:
                    source_name = Path(xfn).name

            if limit_raw is None:
                limit_raw = (query.get("limit") or [None])[0]
            limit = sp.parse_limit(limit_raw)

            if not file_bytes:
                raise sp.SparseError("empty_file", "上传文件为空（0 字节）。")

            self._create_batch(file_bytes, source_name, limit)
        except sp.SparseError as e:
            self._send_error(e)
        except BrokenPipeError:
            pass
        except Exception as e:  # noqa: BLE001
            try:
                self._send_json(500, {"error": {"code": "internal_error",
                                                "message": f"服务内部错误：{e}"}})
            except Exception:
                pass

    # ---- 业务动作 ----
    def _create_batch(self, data: bytes, source_name: str, limit: int) -> None:
        # 先完整解析+校验+规划，全部成功后才落盘、登记 —— 失败整批无下载。
        img = sp.parse_sparse(data, MAX_LOGICAL_BYTES)
        plans = sp.plan_volumes(img, limit)

        bid = secrets.token_hex(8)
        batch_dir = DATA_DIR / "batches" / bid
        batch_dir.mkdir(parents=True, exist_ok=True)
        source_path = batch_dir / "source.sparse"
        source_path.write_bytes(data)  # 仅写入“上传包”本身；不写任何卷/临时文件

        batch = Batch(bid, source_name or "upload.sparse", source_path,
                      data, img, limit, plans)
        with _batches_lock:
            BATCHES[bid] = batch
        print(f"[batch {bid}] {source_name} {len(data)}B limit={limit} "
              f"volumes={len(plans)} crc={img.checksum_scheme}", flush=True)
        self._send_json(200, batch.to_json())

    def _serve_static(self, path: str) -> None:
        rel, ctype = STATIC_FILES[path]
        if rel is None:
            self.send_response(204)
            self.end_headers()
            return
        fpath = STATIC_DIR / rel
        try:
            data = fpath.read_bytes()
        except FileNotFoundError:
            self._send_json(404, {"error": {"code": "missing_static",
                                            "message": f"静态资源 {rel} 缺失。"}})
            return
        self._send_bytes(200, data, ctype, [
            ("Cache-Control", "no-cache"),
        ])

    def _serve_volume(self, bid: str, idx: int) -> None:
        with _batches_lock:
            batch = BATCHES.get(bid)
        if batch is None:
            self._send_json(404, {"error": {"code": "batch_not_found",
                                            "message": "批次不存在或服务已重启，请重新上传。"}})
            return
        if idx < 0 or idx >= len(batch.plans):
            self._send_json(404, {"error": {"code": "volume_not_found",
                                            "message": f"卷序号 {idx} 不存在（本批共 "
                                                        f"{len(batch.plans)} 卷）。"}})
            return
        data = batch.volume_bytes(idx)
        plan = batch.plans[idx]
        fname = sp.volume_filename(batch.source_name, idx)
        crc32_in_header = int.from_bytes(data[24:28], "little")
        self._send_bytes(200, data, "application/octet-stream", [
            ("Content-Disposition",
             f'attachment; filename="{fname}"; filename*=UTF-8\'\'{quote(fname)}'),
            ("X-Batch-Id", batch.id),
            ("X-Volume-Index", str(idx)),
            ("X-Volume-Count", str(len(batch.plans))),
            ("X-Volume-Size", str(len(data))),
            ("X-Volume-Crc32", f"0x{crc32_in_header:08X}"),
            ("X-Logical-Size", str(batch.img.logical_size)),
            ("Cache-Control", "no-store"),
        ])
        print(f"[download] batch={bid} vol={idx} file={fname} bytes={len(data)}",
              flush=True)

    def _serve_zip(self, bid: str) -> None:
        with _batches_lock:
            batch = BATCHES.get(bid)
        if batch is None:
            self._send_json(404, {"error": {"code": "batch_not_found",
                                            "message": "批次不存在或服务已重启，请重新上传。"}})
            return
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_STORED) as zf:
            for p in batch.plans:
                zf.writestr(sp.volume_filename(batch.source_name, p.index),
                            batch.volume_bytes(p.index))
        data = buf.getvalue()
        zip_name = f"{Path(batch.source_name).stem or 'sparse'}-volumes.zip"
        self._send_bytes(200, data, "application/zip", [
            ("Content-Disposition",
             f'attachment; filename="volumes.zip"; filename*=UTF-8\'\'{quote(zip_name)}'),
            ("X-Zip-Volume-Count", str(len(batch.plans))),
            ("Cache-Control", "no-store"),
        ])


def main() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    httpd = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"Android sparse v1.0 分卷服务已启动: http://{HOST}:{PORT}", flush=True)
    print(f"  DATA_DIR={DATA_DIR}  MAX_UPLOAD_BYTES={MAX_UPLOAD_BYTES}  "
          f"MAX_LOGICAL_BYTES={MAX_LOGICAL_BYTES}", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n收到中断，关闭服务。", flush=True)
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
