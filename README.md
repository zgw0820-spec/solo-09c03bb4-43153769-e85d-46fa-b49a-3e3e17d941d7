# Android sparse v1.0 分卷返修工具

面向返修工位烧录器“单次传输大小受限、掉线后需补发单卷”的场景：网页上传
**带头部 CRC32 的 Android sparse v1.0 更新包**（块类型限 `RAW` / `FILL` /
`DONT_CARE`），填入单卷字节上限后列出每卷大小，支持逐卷下载与重复下载。
每一卷都是合法的 sparse v1.0 文件，逻辑长度与原包一致；原包每个块只归
一卷，块地址与字节保持不变，其余位置在该卷以 `DONT_CARE` 跳过。

技术栈：**Python 3.11 标准库零第三方依赖** + 原生 HTML/CSS/JS；提供
Dockerfile 与 `docker-compose.yml`，一条命令启动。

## 快速开始（Docker Compose）

```bash
docker compose up --build
# 浏览器打开 http://localhost:8000
```

- 宿主机端口可用 `HOST_PORT` 覆盖：`HOST_PORT=9000 docker compose up --build`
- 上传包保存在命名卷 `sparse-splitter-data` 的 `/data/batches/<batch_id>/source.sparse`
  （即“上传包本身”）。
- 容器内置健康检查 `GET /api/health`。

## 本地直接运行（无需安装依赖）

```bash
python3 -m app.server          # 默认 0.0.0.0:8000，数据目录 ./data
# 或
DATA_DIR=/tmp/sparse-data PORT=8123 python3 -m app.server
```

环境变量：

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `HOST` | `0.0.0.0` | 监听地址 |
| `PORT` | `8000` | 监听端口 |
| `DATA_DIR` | 仓库下 `data/` | 上传包落盘目录（每批仅 `source.sparse`） |
| `MAX_UPLOAD_BYTES` | `268435456`（256 MiB） | 上传请求体上限 |
| `MAX_LOGICAL_BYTES` | `536870912`（512 MiB） | 解稀疏后逻辑镜像长度上限 |

## 页面功能

1. 拖拽/选择 sparse 包；填写单卷字节上限（纯字节数，也接受 `64K`/`1M` 等写法，
   并有 4 KiB–4 MiB 快捷预设）。
2. 点击“上传并分卷”：服务端先做完整结构与 CRC32 校验，再规划分卷。
3. 结果区展示原包信息（魔数、版本、块大小、逻辑长度、块数、头部 CRC32、
   SHA-256）与卷列表：文件名、精确字节数、占上限比例、保留的原始块地址区间、
   块类型统计、补齐块数。
4. 每卷有“下载”与“重新下载”；另有“下载全部（ZIP）”。重复下载字节完全一致。
5. 页面附带样包：可直接“下载样包”，或点“⚡ 用样包试分卷（上限 5000 B）”
   一键完成上传分卷（样包 8300 B，在 5000 B 上限下分为 2 卷，每卷 4176 B）。
   仓库内也有同一份样包：[`samples/sample-android-sparse-v1.sparse`](samples/sample-android-sparse-v1.sparse)。

## 格式与分卷语义

### 校验（任一不通过即整批拒绝、不产生可下载批次）

- 长度 ≥ 28；魔数 `0xED26FF3A`；`major_version == 1`；
  `file_header_size ≥ 28`、`chunk_header_size ≥ 12`；
  `block_size` 为 ≥4 且是 4 的倍数。
- 逐块解析 12 字节块头：类型必须是 `0xCAC1 RAW` / `0xCAC2 FILL` /
  `0xCAC3 DONT_CARE`；`chunk_sz > 0`；`total_sz` 与类型/块数严格一致；
  不越界、不截断；块地址连续且合计等于 `total_blocks`；文件无多余尾字节。
- 头部 `image_checksum`（偏移 24 的 u32）必须等于**解稀疏逻辑镜像的标准
  CRC32（zlib/IEEE 802.3）**：RAW 取原字节，FILL 按 4 字节模式展开，
  DONT_CARE 按 0 计。另兼容一种自制约定：校验字段清零后对整个 sparse 文件
  求 CRC32（命中时响应中标注 `sparse-file-crc32-field-zeroed`）。
- `image_checksum == 0` 视为“未携带头部 CRC32”，拒绝。

错误返回统一为：

```json
{ "error": { "code": "crc_mismatch", "message": "中文原因…", "detail": { ... } } }
```

常见 `code`：`bad_magic`、`unsupported_version`、`bad_header_size`、
`bad_block_size`、`checksum_missing`、`crc_mismatch`、
`unsupported_chunk_type`、`bad_chunk`、`bad_chunk_size`、
`truncated_chunk_header`、`truncated_chunk`、`block_overflow`、
`block_count_mismatch`、`trailing_bytes`、`bad_limit`、
`limit_too_small`（HTTP 400，`detail.minimum_limit_bytes` 给出本包最小可行
上限）、`upload_too_large`（413）、`batch_not_found`（404）。

### 保地址分卷算法

sparse 块头没有绝对地址字段，块按顺序拼接隐含地址。因此：

- 原始块按顺序切成**连续组**，每组对应一卷；贪心取“不超过上限的最长组”。
- 一卷的精确字节数为：

  ```
  28（卷头）
  + Σ 本组原始块 (12 块头 + 负载)      # RAW 负载=块数×blk_sz；FILL=4；DC=0
  + 12（若组首块不在块 0，补一个卷首 DONT_CARE 头）
  + 12（若组尾块未到 total_blocks，补一个卷尾 DONT_CARE 头）
  ```

- 组前/组后属于其他卷的地址区间各用**一个** DONT_CARE 块补齐（块数等于跳过
  的块数，块头仍为 12 字节），使卷内块序列从块 0 连续铺到 `total_blocks`。
- 每卷头部 `total_blocks`、`block_size`、版本、魔数与原包一致；
  `total_chunks` 为“原始块数 + 补齐块数”；卷的 `image_checksum` 按该卷自己
  的逻辑镜像（本卷块保留原字节、其余为 DONT_CARE/零）重新计算并回填，
  所以每卷都能独立通过同样的 CRC 校验。
- 若某个原始块单独成卷（含两侧对齐头）都超过上限，则任何划分都无法容纳它，
  返回 `limit_too_small` 并说明是哪个块、至少需要多少字节、整包最小可行上限。

### 服务端落盘约束

服务端只为每个成功批次写入**上传包本身** `source.sparse`；卷文件在下载时
由同一份规划确定性渲染、直接经 HTTP 下发（内存缓存可选），**不写任何卷文件、
临时文件或解压镜像**。因此“上传包之外为本批额外落盘的文件字节数合计”恒为 0，
天然满足“受同一上限约束”；批次 JSON 的 `storage.extra_disk_bytes` 字段
明示这一点。重复下载走同一渲染路径，字节逐次一致。

## HTTP API

| 方法/路径 | 说明 |
| --- | --- |
| `GET /` | 网页 |
| `GET /static/app.js`、`/static/styles.css` | 前端资源 |
| `GET /api/health` | 健康检查 |
| `GET /api/sample` | 下载内置样包（`sample-android-sparse-v1.sparse`，8300 B） |
| `GET /api/sample/meta` | 样包元数据与建议上限下的卷尺寸 |
| `POST /api/batches` | 上传分卷：`multipart/form-data`，字段 `file` + `limit`；也接受 `application/octet-stream` 原始体，上限放 `?limit=` 或 `X-Limit-Bytes` |
| `GET /api/batches` | 批次列表（内存态） |
| `GET /api/batches/<id>` | 批次与卷规划 JSON |
| `GET /api/batches/<id>/volumes/<i>/download` | 下载第 `i` 卷（0 基），可重复请求 |
| `GET /api/batches/<id>/zip` | 打包下载全部卷（ZIP_STORED） |

curl 示例：

```bash
# 试分卷内置样包
curl -O http://localhost:8000/api/sample
curl -X POST http://localhost:8000/api/batches \
  -F "file=@sample-android-sparse-v1.sparse" -F "limit=5000"
# 假设返回 batch_id=abcd1234、共 2 卷
curl -o vol01.sparse http://localhost:8000/api/batches/abcd1234/volumes/0/download
curl -o vol02.sparse http://localhost:8000/api/batches/abcd1234/volumes/1/download
```

> 批次保存在进程内存中并保留上传包文件；容器/进程重启后需重新上传
> （任务只要求单次作业周期内的逐卷下载与掉线补发）。

## 自测

```bash
# 383 项不变量/错误路径检查（解析、CRC、分卷归属、地址、字节、重下一致性等）
python3 -B tests/verify_split.py

# 重新生成仓库样包（与 /api/sample 同字节）
python3 -B scripts/dump_sample.py
```

`tests/verify_split.py` 还会起用真实 HTTP 服务做端到端核对（手动执行时
配合 `python3 -m app.server` 与 curl 即可）。

## 目录结构

```
app/
  __init__.py
  sparse.py          # sparse v1.0 解析/CRC 校验/样包生成/分卷规划/卷渲染
  server.py          # 标准库 HTTP 服务、multipart 解析、批次与下载路由
  static/
    index.html       # 单页界面（中文）
    app.js           # 上传、分卷、卷列表、下载/重下、样包试分卷
    styles.css
samples/
  sample-android-sparse-v1.sparse   # 随仓库附带的可试分卷样包
scripts/
  dump_sample.py     # 生成样包
tests/
  verify_split.py    # 离线不变量与错误路径验证
Dockerfile
docker-compose.yml
requirements.txt     # 无第三方依赖
```
