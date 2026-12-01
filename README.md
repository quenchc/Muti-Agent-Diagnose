# CXO 企业 AI 诊断智能体

Windows 使用 Docker Desktop 的 WSL2 Linux 引擎。以下启动和维护命令在 WSL2 发行版的 Bash 中执行。

| 目录 | 用途 |
| --- | --- |
| `backend/app/modules/` | FastAPI 业务模块，含运维健康检查、本地模型服务、身份授权与版本化资源存储 |
| `backend/app/worker.py` | Celery 后台进程入口 |
| `frontend/` | React、TypeScript、Vite 和 Ant Design 工作台入口 |
| `backend/migrations/` | Alembic 版本历史和审阅后的迁移 |
| `deploy/` | Compose 配置和 M01 旧库复验脚本 |
| `tools/maint/` | Compose 启动入口和隔离验收脚本 |

## 运行环境

- Windows 启动 Docker Desktop，启用 WSL2 后端与目标发行版的 WSL Integration。默认部署需要 NVIDIA GPU 和支持 WSL2 GPU 透传的 Windows 驱动。在发行版内用 `docker version` 和 `docker compose version` 检查 Linux 引擎与 Compose，使用 `wsl -l -v` 可从 Windows 检查发行版版本。[Docker WSL2 说明](https://docs.docker.com/desktop/features/wsl/) · [Docker GPU 要求](https://docs.docker.com/desktop/features/gpu/)
- T-42 已于 2026-12-01 经用户确认定版：基础运行栈锁定为 Python 3.12 容器（Windows 复验为 3.13）、uv 0.11.7、Node.js 24、PostgreSQL 17 与 pgvector 0.8.7、Redis 7.4。依赖以 `backend/uv.lock`、`backend/model-runtime/uv.lock` 和 `frontend/package-lock.json` 为准。
- WSL2 命令依赖 Bash、GNU coreutils 和 OpenSSL。Windows 上先确认 Docker Desktop 的 Disk image location 指向 D 盘，再从 WSL 的 `/mnt/d/ai诊断智能体` 执行。

## 启动

在项目根目录执行。首次部署先准备数据目录、构建镜像并显式初始化数据库。仅用 CPU 时，先在当前 Bash 执行 `export CXO_GPU=0`，再运行整段命令。

```bash
export CXO_DATA_DIR="$PWD/.runtime/data"
export CXO_BACKUP_DIR="$PWD/.runtime/backups"
install -d -m 0700 "$CXO_DATA_DIR" "$CXO_BACKUP_DIR"
test -e deploy/.env || (umask 077; printf 'POSTGRES_PASSWORD=%s\n' "$(openssl rand -hex 24)" > deploy/.env)

bash tools/maint/compose.sh build api
bash tools/maint/compose.sh up -d --wait postgres
bash tools/maint/compose.sh run --no-deps api python -m app.modules.operations.db upgrade
bash tools/maint/compose.sh up --wait --wait-timeout 120
bash tools/maint/compose.sh ps
curl -fsS http://127.0.0.1:8000/health/ready
```

API 绑定到 `127.0.0.1:8000`，可在 `deploy/.env` 中设置 `CXO_API_PORT`。`/health/live` 检查进程，`/health/ready` 核对数据库版本、pgvector、Redis 和运行目录。Compose 还检查 Worker 的 Celery ping 和模型服务的 CUDA 设备枚举。

默认只给 `model-svc` 分配一个 NVIDIA GPU。

PostgreSQL 和 Redis 使用 Compose 命名卷，Redis 开启 AOF。API 和 Worker 以当前 WSL 用户的 UID/GID 运行，共享 `CXO_DATA_DIR` 文件挂载。启动入口会解析符号链接并拒绝相同或嵌套的数据与备份目录。

用 `bash tools/maint/compose.sh down` 停止服务并保留数据。换终端后，启动和维护前重新导出首次部署使用的 `CXO_DATA_DIR` 和 `CXO_BACKUP_DIR`，并使用建库时设置的数据库密码。CPU 部署同时重新导出 `CXO_GPU=0`。

### 数据库维护

普通启动只检查版本。版本未就绪时，API 返回 HTTP 503 并显示当前版本、目标版本和维护入口，Worker 在启动消费者前退出。数据卷中的 M01 台账和单价表通过结构校验后纳入 Alembic 历史，原有数据和编号保留。M01-B1 仅启用 pgvector 的库也可以应用基线。

升级已有库前安排停机和备份，在当前 Bash 导出实际部署使用的数据与备份路径，然后在同一 Compose 项目中执行以下命令。

```bash
bash tools/maint/compose.sh stop api worker
bash tools/maint/compose.sh build api
bash tools/maint/compose.sh up -d --wait postgres
bash tools/maint/compose.sh run --rm --no-deps api python -m app.modules.operations.db status
bash tools/maint/compose.sh run --no-deps api python -m app.modules.operations.db upgrade
bash tools/maint/compose.sh run --rm --no-deps api python -m app.modules.operations.db status
bash tools/maint/compose.sh up --wait --wait-timeout 120
```

`status` 在待升级时返回 1。只有 `upgrade` 和随后一次 `status` 均返回 0 才继续启动业务。升级失败会回滚事务，诊断会输出到终端。升级命令保留一次性容器，可用 `bash tools/maint/compose.sh ps -a` 查找容器名，再用 `docker logs <容器名>` 查看失败原因。再次运行 `upgrade` 会先核对版本，同版本检查不写入。

新增结构和回填通过独立的 Alembic 修订交付。在 `backend/` 执行 `uv run --locked alembic revision -m "修订说明"` 建立脚本，逐次审阅 DDL、数据回填及旧库验证。常规服务读写使用 `app.database.session_scope()` 包住一项业务操作，正常退出提交，异常回滚。复杂检索或统计使用单独审阅的绑定参数 SQL，在同一事务内施加服务层权限过滤。

## 账号和项目管理

完成数据库升级并启动 Compose 后，从本机终端初始化两名管理员。命令会分别提示输入并确认初始口令。默认账号为 `admin_a` 和 `admin_b`，初始化后即可在工作台分别登录和修改口令。

```bash
bash tools/maint/compose.sh exec api python -m app.modules.identity.maintenance init-admins
```

启动前端后打开工作台地址，使用管理员身份进入账号和项目管理。项目内容读取、管理子权限和受限字段访问均需由另一名管理员授权。项目授权可设置为只读或可参与，普通字段随项目授权可读。每次授权变更和账号停用会留下审计记录。

后台创建的账号先处于待开通状态。由本机维护者签发初始口令并直接交给账号本人，首次登录时再由本人修改。以下命令以已建账号 `new_user` 为例。

```bash
bash tools/maint/compose.sh exec api python -m app.modules.identity.maintenance \
  issue-account new_user --reason "已核对账号领取人"
```

演示环境使用默认管理员账号。以下命令一次性创建三个模拟项目和九个演示账号，在终端显示随机生成的各账号初始口令。各账号首次登录需要修改口令。

```bash
bash tools/maint/compose.sh exec api python -m app.modules.identity.maintenance seed-demo
```

全部管理员无法登录时，本机维护者可以恢复一个已有管理员。命令会询问新的临时口令，清除该账号的登录锁定及旧会话，并保留原身份、角色和授权。

```bash
bash tools/maint/compose.sh exec api python -m app.modules.identity.maintenance \
  recover-admin admin_a --reason "两位管理员均无法登录"
```

## 开发和验收

```bash
(cd backend && uv sync --locked --python 3.12 && uv run --locked ruff check . \
  && uv run --locked ruff format --check . && uv run --locked pytest)
(cd frontend && npm ci && npm run lint && npm run build)
(cd frontend && npm run dev)
```

工作台开发地址通常为 `http://127.0.0.1:5173`。Vite 代理默认访问 `http://127.0.0.1:8000`，可在启动 Vite 的 Bash 中通过 `CXO_API_URL` 覆盖。

```bash
bash tools/maint/smoke-compose.sh
```

验收脚本创建独立 Compose 项目、临时目录和数据库密码。脚本验证旧库启动门禁、显式升级、五个容器健康、CUDA 设备和 pgvector 运算，并在重建容器后核对数据库记录、Worker 写入的共享文件以及受保护文档的 SHA-256 下载。退出时清理本次验收创建的资源。Windows 的 WSL 验收将 `TMPDIR` 指向 `/mnt/d/ai诊断智能体/.runtime/results`。CI 用 `CXO_GPU=0` 运行；GPU 验收在支持 GPU 的本机执行。 [Compose GPU 配置](https://docs.docker.com/compose/how-tos/gpu-support/)

## M01-B2 DeepSeek 接入验证

调用台账和单价表由 Alembic 基线创建。先按数据库维护流程核对版本。

模型网关使用 DeepSeek Responses API 的 `deepseek-flash`。交互执行下列命令会在终端静默提示输入密钥，也可由进程环境传入 `DEEPSEEK_API_KEY`。首条命令只核对认证后的模型清单。第二条命令发送四个短合成推理请求，可能产生费用和重试。

```bash
bash tools/maint/compose.sh exec api python -m app.modules.models.verify_deepseek
bash tools/maint/compose.sh exec api python -m app.modules.models.verify_deepseek --live
```

计费请求要求 `model_price` 中存在 `deepseek-flash` 的有效人民币费率。由具有预算管理权限的操作人核实实际生效日期，录入官方来源和两档缓存命中、未命中、输出价格，单位为元／百万 token。初始化迁移创建空表。以下是录入语句形式，须替换确认后的时间值和费率。[DeepSeek 官方人民币价格](https://api-docs.deepseek.com/zh-cn/quick_start/pricing/)

```sql
INSERT INTO model_price (
    model, source_url, effective_from, peak_cached, peak_uncached, peak_output,
    off_peak_cached, off_peak_uncached, off_peak_output
) VALUES (
    'deepseek-flash', 'https://api-docs.deepseek.com/zh-cn/quick_start/pricing/',
    '填入已确认的带时区生效时间'::timestamptz, 0.04, 2, 8, 0.02, 1, 4
);
```

网关按请求的 UTF-8 字节数加预留开销和输出上限估算数量，以高峰未命中费率预留。回执记录输入、缓存命中和输出计数，暂按预留额占用预算。核销接口接收有证据的实际金额，按原派发月份入账。流式回调携带尝试编号，调用方应将增量暂存到该尝试并以最终响应确认结果。

设置 `CXO_TEST_DATABASE_URL` 可运行真实 PostgreSQL 台账和迁移测试。使用已安装 pgvector 的测试实例。测试在该数据库创建带随机名称的 schema 并在结束时删除。

## M01-B3 本地模型与组件基准

在 WSL2 中先确认 Docker Desktop 的磁盘映像位于 D 盘，并按启动说明设置 `deploy/.env`，再从 `/mnt/d/ai诊断智能体` 运行以下命令。首次构建会下载锁定的 PyTorch CUDA 依赖，首次推理会将公开模型权重下载到项目的 D 盘缓存目录。

```bash
export CXO_MODEL_CACHE="$PWD/.runtime/cache/models"
export CXO_DATA_DIR="$PWD/.runtime/data"
export CXO_BACKUP_DIR="$PWD/.runtime/backups"
mkdir -p "$CXO_MODEL_CACHE" "$CXO_DATA_DIR" "$CXO_BACKUP_DIR"
export CXO_MODELS=1
bash tools/maint/compose.sh up --build --wait model-svc
bash tools/maint/compose.sh exec -T model-svc python -m app.modules.models.benchmark \
  /var/lib/cxo-models/benchmark
```

模型服务使用一个 Uvicorn 进程，分别为 CPU 向量化、CUDA 重排和 CPU PDF 解析执行单并发。内部接口包括 `POST /v1/embeddings`、`POST /v1/rerank`、`POST /v1/parse`、`POST /v1/review` 和 `GET /v1/queues`。前两项默认接受到 512 token，可为请求明确指定上限。超出请求上限时返回错误。`CXO_GPU=0` 可运行 CPU 向量化和解析，CUDA 重排会返回不可用。

基准写入 `metrics.json`、OCR 与解析样例及中文 PDF。采样包括模型冷加载、作业执行、排队、Linux 容器内存和 GPU 占用。三条合成诊断交叉执行向量化和重排，并与解析并发。首次下载的耗时需要和热缓存实验分开解释。

解析结果以原件 SHA-256 和区域 ID 引用原始文本、位置和 OCR 置信度。人工对照源文件后另存 JSON，例如 `{"corrections":{"区域ID":"核对后的原文"},"dependencies":{"条款区域ID":["区域ID"]}}`。调用下列命令从样例生成独立校正结果。

```bash
bash tools/maint/compose.sh exec -T model-svc python -m app.modules.models.benchmark \
  /var/lib/cxo-models/benchmark --review /var/lib/cxo-models/benchmark/corrections.json
```

模型包和 CUDA 依赖由 `backend/model-runtime/uv.lock` 锁定，BGE-M3 和 reranker 使用代码中固定的 BAAI 模型修订。上述 T-42 版本组合已于 2026-12-01 经用户确认定版，版本明细与实测数据见 `design-docs/batch-reports/m01-b3.md`。

### Windows 本机复验

Windows x64 可以在项目 D 盘目录中按同一候选依赖锁安装。先将 [WeasyPrint 70.0 官方免安装版](https://github.com/Kozea/WeasyPrint/releases/tag/v70.0)解压到 `.runtime/tools/weasyprint-70`。在项目根目录使用 PowerShell 执行以下命令。`--local` 在临时回环端口启动同一个模型服务。

```powershell
. ./tools/maint/use-d-workspace.ps1
$env:UV_PROJECT_ENVIRONMENT = Join-Path $env:CXO_RUN_DIR 'envs/m01-models'
uv sync --project backend/model-runtime --locked --python 3.13
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
$env:CXO_WEASYPRINT_EXE = Get-ChildItem -LiteralPath (Join-Path $env:CXO_RUN_DIR 'tools/weasyprint-70') `
  -Recurse -File -Filter 'weasyprint.exe' | Select-Object -First 1 -ExpandProperty FullName
$env:CXO_BENCH_FONT = 'C:/Windows/Fonts/NotoSansSC-VF.ttf'
$env:OMP_NUM_THREADS = '2'
$env:MKL_NUM_THREADS = '2'
$python = Join-Path $env:UV_PROJECT_ENVIRONMENT 'Scripts/python.exe'
Push-Location backend
try {
  & $python -m app.modules.models.benchmark (Join-Path $env:CXO_RUN_DIR 'results/m01-windows') --local
} finally { Pop-Location }
```

安装和运行信息直接输出到终端。验收样例和测量数据保存在 D 盘结果目录。
