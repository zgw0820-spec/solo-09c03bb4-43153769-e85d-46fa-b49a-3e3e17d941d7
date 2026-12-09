# Android sparse v1.0 返修工位（回刷包制备 + 单包分卷）

本仓库新增返修工位的**回刷包制备**主流程（站点根路径 `/` 即是该页面）：

- 网页同时上传**刷前备份**与**准备试刷的包**两份 Android sparse v1.0（块大小、逻辑长度
  必须相同，均带头部 CRC32）；
- 服务端逐块做现有 sparse 结构与 CRC32 校验，再按地址合并比对，生成**回刷包**：
  只写试刷包 `RAW/FILL` 覆盖的地址，写回备份里的原字节（原值全零也照常写），
  其他地址一律 `DONT_CARE` 跳过；
- 备份 `DONT_CARE` 区间没有原值；若试刷包要写到这类块，返回**第一个无法恢复的块号**
  （同时给出 0 基块号与 1 基工位编号），本次不登记、不提供下载；
- 任一输入截断、结构有误或 CRC32 失败都返回中文原因与结构化明细，且不给下载；
- 成品可被现有 `app.sparse.parse_sparse`（`tests/verify_split.py` 使用的同一套校验）
  独立通过，块大小与逻辑长度与输入相同；
- 全链路流式处理、不展开逻辑镜像：两份输入磁盘上均不足 1 MiB、逻辑长度均为 512 MiB 时，
  实测服务进程上传到下载的峰值 RSS 较操作前仅增约 2 MiB（上限 64 MiB，见
  `scripts/memcheck_restore.py`）。

原有的「单包分卷 / 逐卷补发」工具保留在 **`/split`**（页面、API 与 383 项校验不变）：
面向返修工位烧录器“单次传输大小受限、掉线后需补发单卷”的场景，网页上传
**带头部 CRC32 的 Android sparse v1.0 更新包**（块类型限 `RAW` / `FILL` /
`DONT_CARE`），填入单卷字节上限后列出每卷大小，支持逐卷下载与重复下载。
每一卷都是合法的 sparse v1.0 文件，逻辑长度与原包一致；原包每个块只归
一卷，块地址与字节保持不变，其余位置在该卷以 `DONT_CARE` 跳过。

技术栈：**Python 3.11 标准库零第三方依赖** + 原生 HTML/CSS/JS；提供
Dockerfile 与 `docker-compose.yml`，一条命令启动。

## 回刷包制备（双包比对）

### 启动与页面

```bash
docker compose up --build
# 浏览器打开 http://localhost:8000/   -> 回刷包制备（双上传位，本工位主流程）
#          http://localhost:8000/split -> 原单包分卷工具
```

本地直接运行：`python3 -m app.server`（默认 `0.0.0.0:8000`，数据目录 `./data`；
可用 `DATA_DIR` / `PORT` / `HOST` 覆盖）。

回刷页面两个上传位分别选择「刷前备份」与「准备试刷的包」，点“校验并生成回刷包”；
成功后展示两份输入与成品的布局/CRC 摘要、试写地址区间、回刷块构成，并提供
“下载回刷包 / 重新下载”。页面还提供一键载入的**成功示例对**与 **DONT_CARE 冲突
示例**（冲突对第一个无法恢复块为 0 基块 5 / 工位第 6 块）。

### 生成语义

两份包均通过现有校验且 `block_size`、`total_blocks` 相同后，按块号升序合并两份
块序列，对每个交集区间 `[pos, end)` 按下表处理：

| 试刷包该区间 | 备份该区间 | 回刷包输出 |
| --- | --- | --- |
| `DONT_CARE`（试刷跳过） | 任意 | 一个 `DONT_CARE` 块，跳过 |
| `RAW`/`FILL`（试刷会写） | `RAW` | 发射 `RAW`，从备份负载按地址偏移**流式原样拷贝**对应块字节 |
| `RAW`/`FILL` | `FILL` | 发射 `FILL`，使用备份自带的 4 字节模式（展开即原字节） |
| `RAW`/`FILL` | `DONT_CARE` | 作业失败 `backup_dont_care`，报告首个块号 |

- 输出块序列从块 0 连续铺到 `total_blocks`，头部 `magic/版本/block_size/total_blocks`
  与输入一致；`image_checksum` 按回刷包自身逻辑镜像（RAW 原字节、FILL 展开、
  DONT_CARE 按 0）增量计算并回填，成品直接通过现有 `parse_sparse` 的结构 + CRC32
  校验（`logical-image-crc32` 方案）。
- **原值全零也写**：备份全零 RAW 以 RAW 零负载写出；备份 `FILL=0x00000000` 以零模式
  FILL 写出；都不会被合并或降级为 DONT_CARE（测试 `tests/verify_restore.py` 逐块核对）。
- 冲突在升序合并中遇到的第一个备份 DONT_CARE 试写块即停止；`detail` 给出
  `block_number`（0 基）、`block_number_1based`（1 基工位编号）及双方块区间。
- 任何校验/比对失败都会删除该作业目录、不登记注册表，下载路由返回 404——即这些情况
  都不给本次下载。

### 回刷 HTTP API

| 方法/路径 | 说明 |
| --- | --- |
| `GET /`、`/restore`、`/restore.html` | 回刷工位网页 |
| `GET /split`、`/split.html`、`/index.html` | 原分卷网页 |
| `POST /api/restore/jobs` | `multipart/form-data`，文件字段 `backup`（刷前备份）+ `trial`（试刷包）；成功返回作业 JSON（含 `download_url` 与全部元数据/统计） |
| `POST /api/restore/build`、`/api/restore/create` | 同 `/api/restore/jobs` 的 JSON 别名 |
| `POST /api/restore`、`/api/restore/package` | 一次性接口：成功直接回下发回刷包二进制（附件）；失败回 JSON 错误 |
| `GET /api/restore/jobs` | 作业列表（进程内存态） |
| `GET /api/restore/jobs/<id>` | 作业 JSON 详情 |
| `GET /api/restore/jobs/<id>/download` | 流式下载 `restore.sparse`（可重复、字节一致）；响应头带 `X-Restore-Block-Size/Total-Blocks/Logical-Size/Crc32/Write-Blocks` |
| `GET /api/restore/sample/backup\|trial?case=ok\|conflict` | 下载内置示例对的某一份 |
| `GET /api/restore/sample/meta` | 示例对元数据 |

字段名识别：优先按字段名/文件名关键词归类（`backup/bak/before/备份/刷前/原始` 等 →
备份；`trial/flash/update/package/试刷/待刷/新包` 等 → 试刷）；无法识别时按
multipart 中文件出现顺序兜底（先备份、后试刷）。非 ASCII 文件名按 UTF-8 解析。

```bash
# 标准作业流（网页同款）
curl -X POST http://localhost:8000/api/restore/jobs \
  -F "backup=@刷前备份.sparse" -F "trial=@试刷包.sparse"
# -> {"job_id":"rst-xxxxxxxx","download_url":"/api/restore/jobs/rst-xxxxxxxx/download", ...}
curl -OJ http://localhost:8000/api/restore/jobs/rst-xxxxxxxx/download

# 一步直接拿回刷包
curl -X POST http://localhost:8000/api/restore \
  -F "backup=@刷前备份.sparse" -F "trial=@试刷包.sparse" -o 回刷包.sparse
```

错误响应统一为 `{"error":{"code","message","detail"}}`。回刷新增码：
`missing_files`、`empty_file`、`unsupported_content_type`、`layout_mismatch`
（块大小/逻辑长度不同）、`backup_dont_care`（`detail.block_number` 为第一个无法
恢复的 0 基块号）、`restore_job_not_found`；输入侧错误码与分卷校验一致
（`truncated_header`/`truncated_chunk_header`/`truncated_chunk`、`bad_magic`、
`unsupported_version`、`bad_header_size`、`bad_chunk_header_size`、`bad_block_size`、
`checksum_missing`、`crc_mismatch`、`unsupported_chunk_type`、`bad_chunk`、
`bad_chunk_size`、`block_overflow`、`block_count_mismatch`、`trailing_bytes`、
`image_too_large`）。

### 内存与落盘约束

- `app/restore.py` 的 `scan_sparse_file` / `build_restore_package` 均为磁盘流式 +
  增量 CRC（复制缓冲 256 KiB、哈希缓冲 1 MiB），任何时刻都不分配
  `total_blocks * block_size` 的逻辑镜像。
- 作业目录 `<DATA_DIR>/restore-jobs/<jid>/` 保存 `backup.sparse`、`trial.sparse`
  （上传包本身）与 `restore.sparse`（流式渲染写 `.tmp` → 自检通过 → 原子改名；
  失败整目录删除）。
- `python3 -B scripts/memcheck_restore.py` 构造两份约 16 KiB、逻辑 512 MiB 的夹具，
  启动真实服务子进程并以 5 ms 采样 `/proc/<pid>/status` 的 VmRSS，断言上传到下载的
  峰值 RSS 增量 ≤ 64 MiB（本机实测基线 24.0 MiB、峰值 25.8 MiB，增量约 1.8 MiB）。

### 回刷功能自测

```bash
python3 -B tests/verify_restore.py   # 95 项：语义/零值块/冲突块号/错误路径/
                                    # 扫描器等价性/512MiB 大夹具/HTTP 端到端
python3 -B scripts/memcheck_restore.py  # RSS 64 MiB 约束
python3 -B -m app._buildcheck       # 镜像构建自检（Dockerfile 构建时自动执行）
```

---

## 原单包分卷工具（/split）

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
# 原分卷工具：383 项不变量/错误路径检查（解析、CRC、分卷归属、地址、字节、重下一致性等）
python3 -B tests/verify_split.py

# 回刷包制备：95 项检查（双包语义、零值块、首个不可恢复块号、错误路径、
# 扫描器等价性、512 MiB 大夹具、线程内真实 HTTP 端到端）
python3 -B tests/verify_restore.py

# RSS 64 MiB 约束核验（启动真实服务子进程 + /proc 采样）
python3 -B scripts/memcheck_restore.py

# 构建自检（Dockerfile 构建时自动执行同一模块）
python3 -B -m app._buildcheck

# 重新生成仓库样包（与 /api/sample 同字节）
python3 -B scripts/dump_sample.py
```

手动 HTTP 端到端可先 `python3 -m app.server`，再按上文 curl 示例操作；
`tests/verify_restore.py` 已在线程内起真实 `ThreadingHTTPServer` 完成全链路核对。

## 目录结构

```
app/
  __init__.py
  sparse.py          # 现有 sparse v1.0 解析/CRC 校验/样包生成/分卷规划/卷渲染
  restore.py         # 回刷包：流式扫描校验、双包地址合并、回刷包流式渲染、示例对/夹具
  _buildcheck.py     # Docker 构建期自检（分卷 + 回刷成功/冲突链路）
  server.py          # 标准库 HTTP 服务、multipart 解析、分卷批次与回刷作业路由
  static/
    restore.html     # 回刷工位页面（根路径 /）
    restore.js       # 双上传、作业提交、结果/区间/下载/重下、示例对
    restore.css      # 回刷页面样式
    index.html       # 原分卷单页界面（/split，中文）
    app.js           # 分卷上传、卷列表、下载/重下、样包试分卷
    styles.css       # 共享设计令牌与分卷页面样式
samples/
  sample-android-sparse-v1.sparse   # 随仓库附带的可试分卷样包（8300 B）
scripts/
  dump_sample.py     # 生成分卷样包
  memcheck_restore.py# 512 MiB 逻辑场景的服务进程 RSS 增量核验（≤64 MiB）
tests/
  verify_split.py    # 现有 sparse 校验与分卷不变量（383 项）
  verify_restore.py  # 回刷功能不变量/错误路径/HTTP 端到端（95 项）
Dockerfile           # python:3.11-slim，构建时跑 app._buildcheck
docker-compose.yml   # 一条命令启动，命名卷 sparse-splitter-data 挂 /data
requirements.txt     # 无第三方依赖（仅注释说明）
```
