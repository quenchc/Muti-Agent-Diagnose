# 部署与运维指南

命令从仓库根目录运行。Windows 使用 Docker Desktop 的 WSL2 Linux 引擎。Bash 示例在 WSL2 发行版执行，PowerShell 示例在 Windows 执行。

## 运行环境

- Windows 启动 Docker Desktop，启用 WSL2 后端与目标发行版的 WSL Integration。默认部署需要 NVIDIA GPU 和支持 WSL2 GPU 透传的 Windows 驱动。在发行版内用 `docker version` 和 `docker compose version` 检查 Linux 引擎与 Compose，使用 `wsl -l -v` 可从 Windows 检查发行版版本。[Docker WSL2 说明](https://docs.docker.com/desktop/features/wsl/) · [Docker GPU 要求](https://docs.docker.com/desktop/features/gpu/)
- 基础运行栈采用 Python 3.12 容器（Windows 复验为 3.13）、uv 0.11.7、Node.js 24、PostgreSQL 17 与 pgvector 0.8.7、Redis 7.4。依赖以 `backend/uv.lock`、`backend/model-runtime/uv.lock` 和 `frontend/package-lock.json` 为准。
- WSL2 命令依赖 Bash、GNU coreutils 和 OpenSSL。Windows 上先确认 Docker Desktop 的 Disk image location 指向 D 盘，再从 WSL 的 `/mnt/d/ai诊断智能体` 执行。

## 启动

如需启用真实问答和诊断，在启动前使用下方命令向当前 Bash 会话注入密钥。API 和 Worker 都会使用该密钥。更新密钥后重新创建这两个服务。首次付费调用前，按 [DeepSeek 接入验证](#deepseek-接入验证) 配置单价，并在工作台核对预算。请勿提交密钥或分享含密钥的 Compose 配置输出。

```bash
read -rsp "DeepSeek API key: " DEEPSEEK_API_KEY
printf "\n"
export DEEPSEEK_API_KEY
```

在项目根目录执行。首次部署先准备数据目录、构建镜像并显式初始化数据库。仅用 CPU 时，先在当前 Bash 执行 `export CXO_GPU=0`，再运行整段命令。

```bash
export CXO_DATA_DIR="$PWD/.runtime/data"
export CXO_BACKUP_DIR="$PWD/.runtime/backups"
export CXO_TECH_LOG_DIR="$PWD/.runtime/logs/technical"
export CXO_MODEL_CACHE="$PWD/.runtime/cache/models"
export CXO_MODELS=1
install -d -m 0700 "$CXO_DATA_DIR" "$CXO_BACKUP_DIR" "$CXO_TECH_LOG_DIR" "$CXO_MODEL_CACHE"
test -e deploy/.env || (umask 077; printf 'POSTGRES_PASSWORD=%s\n' "$(openssl rand -hex 24)" > deploy/.env)

bash tools/maint/compose.sh build api model-svc
bash tools/maint/compose.sh up -d --wait postgres
bash tools/maint/compose.sh run --no-deps api python -m app.modules.operations.db upgrade
bash tools/maint/compose.sh up --wait --wait-timeout 120
bash tools/maint/compose.sh ps
curl -fsS http://127.0.0.1:8000/health/ready
```

API 绑定到 `127.0.0.1:8000`，可在 `deploy/.env` 中设置 `CXO_API_PORT`。`/health/live` 检查进程，`/health/ready` 核对数据库版本、pgvector、Redis 和运行目录。Compose 还检查 Worker 的 Celery ping 和模型服务的 CUDA 设备枚举。

默认只给 `model-svc` 分配一个 NVIDIA GPU。Docling 和 RapidOCR 固定使用 CPU 解析知识资料。

PostgreSQL 和 Redis 使用 Compose 命名卷，Redis 开启 AOF。API 和 Worker 以当前 WSL 用户的 UID/GID 运行，共享 `CXO_DATA_DIR` 文件挂载。启动入口会解析符号链接并拒绝相同或嵌套的数据与备份目录。

用 `bash tools/maint/compose.sh down` 停止服务并保留数据。换终端后，启动和维护前恢复首次部署的 `CXO_DATA_DIR`、`CXO_BACKUP_DIR`、`CXO_TECH_LOG_DIR`、`CXO_MODEL_CACHE` 和 `CXO_MODELS`，并使用建库时设置的数据库密码。CPU 部署同时重新导出 `CXO_GPU=0`。

### 存储与清理

管理员在工作台「存储与清理」查看记录数量、存储占用和关联影响。对需求版本、资料版本、报告版本或已结束诊断先预览并标记，记录随即在普通业务入口隐藏。七天内可以撤销，七天后须再次预览并确认物理删除。仍被报告、审核、评测等记录引用的版本受保护。标记、撤销与确认均写入审计。

开发评测明细默认长期保留。管理员可以查看逐例历史明细，并在批次结束且无待复核或待对账时预览并手动清理正文。历史分数、有效性、案例版本和分组汇总继续保留。正式独立验收的明细继续随验收记录保存。

技术运行日志独立存放在 `CXO_TECH_LOG_DIR`，与数据、备份、恢复和模型目录互相隔离。请先创建可写目录。日志只记录执行元数据，Worker 每小时清理到期记录，默认保留 30 天。可在启动前导出 `CXO_TECH_LOG_RETENTION_DAYS` 调整期限，也可运行 `bash tools/maint/cxo-maint prune-logs` 立即按当前期限清理。技术日志清理只访问日志库。未访问七天的 PDF 缓存由后台清理，仍有引用的文件继续保留。

### 本机加密备份

API 与 Worker 都升级到支持维护门禁的版本后，在同一 WSL2 部署目录使用以下命令。

```bash
bash tools/maint/compose.sh build maintenance
bash tools/maint/cxo-maint status
bash tools/maint/cxo-maint backup --hint '维护者密码管理器条目名'
bash tools/maint/cxo-maint list
bash tools/maint/cxo-maint verify <列表中的文件名>
bash tools/maint/cxo-maint clean <待清理的文件名>
```

- 备份前核对终端显示的数据库、数据目录和备份目录。备份目录默认是 `/srv/cxo-diag/backups`。它须与数据目录分开且互不嵌套，可用空间须达到预计归档大小的 1.5 倍。
- `backup` 与 `verify` 在终端无回显地读取独立备份口令。口令由维护者保存在个人密码管理器或离线介质。`--hint` 填提示名，它随受保护的清单保存。
- `backup` 等待在途业务写入结束，并在诊断轮次之间暂停调度。默认等待时限为 **600 秒**，单次可用 `--wait-seconds` 调整，或设置 `CXO_MAINT_WAIT_SECONDS`。超时时终端列出阻塞工作，业务入口随即开放。等待补充、费用超限等状态继续按原规则处理。
- `list` 显示创建时间、大小与归档校验状态。`verify` 解密并逐项校验数据库导出和业务文件的 SHA-256。恢复切换还需要在独立数据库和文件目录中验证数据、版本关联与权限。
- 加密的 `.tar.age` 文件可以手动复制到外部存储，也可以复制回本机备份目录后重新运行 `verify`。默认保留所有副本。`clean` 先展示所选文件，仅在终端输入 `DELETE` 后删除。

### 独立恢复与切换

先安装已包含 B2 门禁的 API、Worker 和维护镜像。沿用当前部署的 Compose 项目名与 D 盘目录配置，在 WSL Bash 中执行。为还原数据预备一个与当前数据和备份目录互不嵌套的空目录。

```bash
bash tools/maint/compose.sh build api maintenance
bash tools/maint/compose.sh up -d --wait api worker
install -d -m 0700 "$PWD/.runtime/data-recovered"
bash tools/maint/cxo-maint restore <归档文件名> cxo_recovered "$PWD/.runtime/data-recovered"
bash tools/maint/cxo-maint validate-restore cxo_recovered "$PWD/.runtime/data-recovered"
bash tools/maint/cxo-maint switch cxo_recovered "$PWD/.runtime/data-recovered"
bash tools/maint/cxo-maint status
```

`restore` 在独立数据库和私有暂存目录中校验归档、全量文件、版本关联、向量索引和抽样报告访问。操作结束后，`switch` 再次核对文件与数据库，要求输入 `SWITCH`，然后等待当前事务结束、变更部署指向并重启 API 与 Worker。旧库和旧目录标记为退役并保留。

切换完成后，先按现行依据核对访问。复核者使用退役前有效的管理员账号和密码，确认指定账号 ID。每次仅开放这些账号仍有证据支持的项目、字段及报告共享，复核者须由另一管理员复核本人。浏览器旧会话已失效。

```bash
bash tools/maint/cxo-maint review-access --reviewer <管理员账号> \
  --account <待复核账号ID> --reason '现行授权依据编号'
bash tools/maint/cxo-maint reconcile /mnt/d/<费用核对记录路径>.json
bash tools/maint/cxo-maint models
```

费用核对的 JSON 使用 `reference` 标明平台账单或用量依据。`months` 按上海时区的 `YYYY-MM` 提供每个受影响月的 `billed`（实际已计入金额）、`available`（已验证的平台余额）和 `reserved`（仍待核对的本机预留），金额使用十进制字符串。可选的 `settlements` 通过 `call_id`、`attempt`、`actual`、`provider_response_id` 登记有据的迟到回执。范围包括快照月到当前月，以及有变更或未结预留的更早月份。输入 `RECONCILE` 后写入核对结果。外部模型密钥由维护者从独立保管处重新配置，计费入口仍由对账状态和已核对余额控制。

如以下示例，平台账单的标记和金额须替换为实际证据。

```json
{
  "reference": "provider-statement-example",
  "months": {
    "2026-12": {"billed": "4.23", "available": "195.77", "reserved": "0.25"}
  },
  "settlements": []
}
```

`models` 核对本机缓存的固定版本和 SHA-256，显示向量索引、重排、证据计数及 PDF/OCR 中尚待补齐或重新校验的功能。恢复前已经等待澄清或因额度暂停的诊断保留原状态。先前在执行或排队的任务进入待人工确认，继续前核对输入、已有结果和请求回执。

切换后的 24 小时内可运行 `bash tools/maint/cxo-maint rollback`，核对目录与库名后输入 `ROLLBACK`。如果恢复环境已经开放访问或计费，回退会对相应授权与费用重新施加复核保护。切换被中断时，`bash tools/maint/cxo-maint recover-switch` 可按未完成记录返回此前部署。退役数据保留，后续清理由维护者确认。

### 数据库维护

普通启动只检查版本。版本未就绪时，API 返回 HTTP 503 并显示当前版本、目标版本和维护入口，Worker 在启动消费者前退出。数据卷中的 历史台账和单价表通过结构校验后纳入 Alembic 历史，原有数据和编号保留。仅启用 pgvector 的库也可以应用基线。

升级已有库前安排停机和备份，在当前 Bash 导出实际部署使用的数据与备份路径，然后在同一 Compose 项目中执行以下命令。

```bash
bash tools/maint/compose.sh stop api worker
bash tools/maint/compose.sh build api model-svc
bash tools/maint/compose.sh up -d --wait postgres
bash tools/maint/compose.sh run --rm --no-deps api python -m app.modules.operations.db status
bash tools/maint/compose.sh run --no-deps api python -m app.modules.operations.db upgrade
bash tools/maint/compose.sh run --rm --no-deps api python -m app.modules.operations.db status
bash tools/maint/compose.sh up --wait --wait-timeout 120
```

`status` 在待升级时返回 1。只有 `upgrade` 和随后一次 `status` 均返回 0 才继续启动业务。升级失败会回滚事务，并在当前终端显示失败原因。再次运行 `upgrade` 会先核对版本，同版本检查不写入。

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

只在独立测试环境设置 `CXO_TEST_DATABASE_URL` 和 `CXO_TEST_REDIS_URL`。避免对同一测试库并行执行多次迁移。

恢复权限和费用对账测试会从 PostgreSQL 模板新建临时数据库，测试账号需要建库权限。建议使用 UTF-8 初始化的测试集群。如果已有集群的 `template0` 或 `template1` 使用 `SQL_ASCII`，请在运行测试的终端设置 `PGCLIENTENCODING=UTF8`（PowerShell 用 `$env:PGCLIENTENCODING='UTF8'`，Bash 用 `export PGCLIENTENCODING=UTF8`），以便驱动按文本读取版本信息。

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

## DeepSeek 接入验证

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

## 本地模型与组件基准

在 WSL2 中先确认 Docker Desktop 的磁盘映像位于 D 盘，并按启动说明设置 `deploy/.env`，再从 `/mnt/d/ai诊断智能体` 运行以下命令。首次构建会下载锁定的 PyTorch CUDA 依赖，首次推理会将公开模型权重下载到项目的 D 盘缓存目录。

```bash
export CXO_MODEL_CACHE="$PWD/.runtime/cache/models"
export CXO_DATA_DIR="$PWD/.runtime/data"
export CXO_BACKUP_DIR="$PWD/.runtime/backups"
export CXO_TECH_LOG_DIR="$PWD/.runtime/logs/technical"
mkdir -p "$CXO_MODEL_CACHE" "$CXO_DATA_DIR" "$CXO_BACKUP_DIR" "$CXO_TECH_LOG_DIR"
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

模型包和 CUDA 依赖由 `backend/model-runtime/uv.lock` 锁定，BGE-M3 和 reranker 使用代码中固定的 BAAI 模型修订。

### Windows 本机复验

Windows x64 可以在项目 D 盘目录中按依赖锁文件安装。先将 [WeasyPrint 70.0 官方免安装版](https://github.com/Kozea/WeasyPrint/releases/tag/v70.0)解压到 `.runtime/tools/weasyprint-70`。在项目根目录使用 PowerShell 执行以下命令。`--local` 在临时回环端口启动同一个模型服务。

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

## 模拟资产和知识资料

在 Windows 项目根目录执行。输出目录须为新建路径。重复生成时指定另一个目录即可用清单中的 SHA-256 核对内容。

```powershell
. ./tools/maint/use-d-workspace.ps1
$env:UV_PROJECT_ENVIRONMENT = Join-Path $env:CXO_RUN_DIR 'envs/m03-b1'
uv run --directory backend --locked python -m tools.m03_b1 (Join-Path $env:CXO_RUN_DIR 'results/m03-b1')
```

- `baseline/manifest.json` 记录种子、业务快照日、计数和摘要。目录包含项目、源编号映射、四类业务明细、交付变更历史、资产目录及 180 份 Markdown 知识文档。
- `cases/` 内的命名批次清单指明所用基线版本及替换表。其余表继承该基线。该目录也包含源编号映射及证据输入样例。
- `acceptance/` 内保存变动清单和预期结果。该目录供验收使用，放在应用数据挂载和镜像构建所复制的目录之外。

资产表由 Alembic 修订 `0004_assets` 创建，使用数据库维护命令应用迁移。模拟资料生成与数据库迁移可独立执行。

## 准时交付率

应用迁移 `0005_delivery_stats` 后，由本机维护者登记里程碑数据版本及覆盖说明。登记 JSON 包含 `batch_id`、`asset_version`、`snapshot_date`、按项目保存的 `records_by_project` 和 `scope`。每个项目的 `coverage` 记录完整期间、来源截止日、出处、核实人及核实状态。已知漏导使用 `disputed` 标记受影响的日期。`source_metrics` 可登记有来源的外部统计及其口径。项目编号须已存在于目标库。重复登记相同内容可安全重试，内容变化时使用新的版本或批次编号。

在 Windows 项目根目录执行，使用已配置的目标数据库连接。

```powershell
. ./tools/maint/use-d-workspace.ps1
$env:UV_PROJECT_ENVIRONMENT = Join-Path $env:CXO_RUN_DIR 'envs/m03-b1'
$publication = Join-Path $env:CXO_RUN_DIR 'results/m03-b2/delivery-publication.json'
uv run --directory backend --locked python -m app.modules.assets.delivery_maintenance $publication
```

登录后调用 `POST /api/v1/assets/milestone/stats/on_time_delivery`。例如查询验收批次的 2026 年 11 月。

```json
{
  "batch_id": "sim-november-delivery-v1",
  "project_codes": ["sim-p001"],
  "period": {"kind": "month", "year": 2026, "month": 11},
  "group_by": "project"
}
```

`period` 也接受 `{"kind":"quarter","year":2026,"quarter":4}` 或 `{"kind":"custom","start":"2026-11-01","end":"2026-11-30"}`。结果保留项目与共同覆盖段、缺口、各段截止日、计数、比例和依据。`group_by` 设为 `status` 时使用批次快照的来源状态分组，交付统计仍按各段末日复算。

## 模板导入与资产预览

应用迁移 `0006_asset_preview` 后，维护者可生成固定表头、登记资产版本及配置预览。已生成的空模板位于 `CXO_RUN_DIR/results/m03-b3/templates`，完整模拟样例位于同级 `sample` 目录。样例包含七类资产的导入清单及里程碑预览配置。

```powershell
. ./tools/maint/use-d-workspace.ps1
$env:UV_PROJECT_ENVIRONMENT = Join-Path $env:CXO_RUN_DIR 'envs/m03-b3'
$sample = Join-Path $env:CXO_RUN_DIR 'results/m03-b3/sample'
uv run --directory backend --locked python -m app.modules.assets.template_maintenance import (Join-Path $sample 'manifest.json')
uv run --directory backend --locked python -m app.modules.assets.template_maintenance configure milestone (Join-Path $sample 'milestone-preview.json')
```

登记前先在目标库创建清单所列的工作台项目，并配置数据库连接。清单的 `files` 把资产代码与模板文件相连，`references` 可绑定已经登记的配套版本。导入保留源项目编号及行号，授权使用工作台规范编号。项目和关联校验或版本登记失败时，整份登记回滚。可用 `template milestone <新路径.csv或.xlsx>` 生成单个空模板。

CSV 使用 UTF-8，支持 BOM。多表 XLSX 按资产代码选取工作表，单表可用任意名称。使用固定表头和原始单元格值，同一个工作簿最多 20 个工作表，每表最多 50,000 行（含表头）和 200 列。文件上限 20 MiB，XLSX 解压数据上限 100 MiB。

登录工作台的「资产预览」后选择项目、资产及已登记版本。页面调用 `GET /api/v1/assets/{asset}/preview?project_code=…&version=…`，与智能体的 `asset_preview_tool` 共用预览查询。每次返回最多 10 个授权样例，包含可读固定列及取样方式。维护者可配置状态组顺序，状态字段不可读时按稳定编号取样。

## 数据质量检查

应用 `0007_quality_cases` 迁移后，登录并通过 `POST /api/v1/assets/{asset}/dq-results` 对指定资产版本执行冻结规则。请求固定为 `version`、`rule_id`、`project_codes`。首批规则版本为 `m03-b4-v1`。例如检查里程碑首次承诺日。

```json
{
  "version": "sim-templates-v1",
  "rule_id": "required_planned",
  "project_codes": ["sim-p001"]
}
```

试用其他检查时，可对研发任务使用 `unique`，对质量状态使用 `production_link`，对生产批次使用 `state`。结果记录资产和规则版本、授权范围、检查状态和可定位样例。异常率使用可核验记录数作分母。状态映射缺口单列，零可核验记录时比例留空。单次检查最多处理 200,000 条数据记录和 60 秒，源表与对照表共用限额。

本机维护者可将命名输入登记为显式选择的质量验收版本。先按 模板导入 说明登记完整模拟基线，再使用已配置的目标数据库连接运行以下命令。

```powershell
. ./tools/maint/use-d-workspace.ps1
$env:UV_PROJECT_ENVIRONMENT = Join-Path $env:CXO_RUN_DIR 'envs/m03-b4'
$case = Join-Path $env:CXO_RUN_DIR 'results/m03-b1/cases/missing-required'
uv run --directory backend --locked python -m tools.m03_b4 sim-templates-v1 $case
```

该例输出 `sim-templates-v1-missing-required`。在质量查询中明确选用该版本即可与基线对照。登记只接受生成的 `cases` 输入目录，并核对同源基线的摘要、实际已登记行和变动范围。验收答案保留在独立的 `acceptance` 目录。

## 质量规则维护

应用 `0008_quality_rules` 迁移后，具备 `publish_quality_rules` 子权限的管理员可打开工作台「质量规则」。选择资产和规则编号，填写已登记的测试版本、项目、检查配置及预期样本。管理员可从「资产预览」复制样本标识，再保存草稿、校验并试运行。通过后可发布并在同一页面查看历史、复制历史配置及处理停用字段。

`POST /api/v1/assets/{asset}/dq-results` 对已发布的维护规则默认使用现行版本。请求可添加整数 `rule_version`，例如 `2`，按原版本复查。内置规则继续使用 `m03-b4-v1`。

停用字段及正式替代依据由维护者按资产、目标版本和项目登记。JSON 清单含 `asset`、`version`、`project_code`、`retired`，可选 `migrations` 和 `missing_values`。迁移条目登记 `old`、`source_version`、`targets` 和 `source_ref`，缺失词表按字段登记。

```powershell
. ./tools/maint/use-d-workspace.ps1
$catalog = Join-Path $env:CXO_RUN_DIR 'results/m03-b5/field-catalog.json'
uv run --directory backend --locked python -m app.modules.assets.quality_catalog_maintenance $catalog
```

发布者需具有测试项目及规则字段的当前权限。停用字段存在唯一且适用的正式映射时，页面展示依据并等待确认。手动替换需要业务理由，可附加有权读取的文档版本。

## 数据批次清单与默认批次

应用 `0009_data_batches` 后，维护者可用 `batch_maintenance` 发布不可变清单。清单的 `batch_id`、`title`、`kind`、`project_codes` 和 `business_as_of` 描述批次。`assets` 按资产代码登记 `version`、经核实的 `business_as_of` 和 `source_ref`。目标版本的 `complete_projects` 声明可据其确认关联缺失的项目。数据未更新时，可以继续引用适用于本业务时点的既有版本。

示例引用 模板导入 的 `sim-templates-v1`，先在目标库登记该版本及 `sim-p001` 项目。

```powershell
. ./tools/maint/use-d-workspace.ps1
$manifest = Join-Path $env:CXO_RUN_DIR 'results/m03-b6/november.json'
uv run --directory backend --locked python -m app.modules.assets.batch_maintenance publish $manifest --reason '核实十一月清单及配套版本'
uv run --directory backend --locked python -m app.modules.assets.batch_maintenance current --project sim-p001 --batch november --reason '设为该项目范围的当前普通批次'
```

`current` 以完整项目组合为键，多项目范围重复传入 `--project`。用 `--clear` 清除该范围的指定值。发布与指定当前批次分别执行。普通批次使用项目权限，登记为 `restricted: true` 的批次还需通过 `access <批次> <账号 UUID> grant --reason …` 授权。用 `revoke` 撤销该批次的读取权。命名异常批次在需求卡中显式查找并选用。

工作台「需求卡」保存卡面批次和业务时点，可刷新或主动切换。确认时服务端按当前授权复核卡面选择，把清单绑定到不可变的需求版本。历史报告经相同的需求版本找到当时的清单及检查记录。报告系统发布含批次数据的正文或 PDF 时登记 `data_batch_fields`，读取时逐字段复核。

可选的 `delivery_batch_id` 指向已登记的交付统计覆盖证据。统计批次的项目、业务时点、里程碑明细和变更历史须与清单配套。缺少覆盖证据的期间显示「覆盖待核实」。

## 知识资料导入与发布

应用 `0010_knowledge` 迁移并按启动说明启用本地模型。具备 `publish_knowledge` 子权限及项目提交权限的管理员可从工作台「知识资料」批量导入，或为已有资料追加新版本。模拟工具生成的模拟资料位于 `CXO_RUN_DIR/results/m03-b1/baseline/knowledge`，可选取文件导入并逐批核实。

解析完成后，打开版本并对照原件核实条款和附表。工作台展示解析原文、质量提示、引用原句和位置。可跳到唯一目标，重新指向目标或补充必要依赖。发布时任选已核实区域，若依赖尚待核实或未在本次发布范围内，服务端会暂缓该条款。停用附表会同步停用仍依赖它的条款。

项目读者可通过 `GET /api/v1/documents/{id}/versions/{version_no}/clauses` 读取对应版本已发布条款。追加版本时，首次发布后才更新现行版本。历史版本仍按当时的版本号查询，每次读取复核当前授权及条款停用状态。

## 知识索引与术语表

应用 `0011_knowledge_index` 后，Worker 自动为当前已发布的条款构建关键词及 BGE-M3 向量索引。片段随文档版本记录章节标题、核实正文偏移及可用原文位置。资料换版、停用或授权变化后，下一次查询按现行发布范围和当前项目、字段权限复核。

`POST /api/v1/knowledge/search` 接受 `query` 和可选的 `channel`（`keyword`、`vector`、`both`），各路最多返回 50 条。`project_codes` 和 `system_code` 可限定本次范围，`context_project_codes` 和 `context_system_code` 承接已知会话范围。若返回 `needs_clarification`，候选为空，`options` 给出可读的项目、系统和术语含义。选定后用原问题及该选项的项目、系统重新查询。

上传时可指定适用系统编号。发布人可通过 `/api/v1/admin/knowledge/versions/{version_id}/terms` 查询和登记已核实的词条，携带区域编号 `region_id`、术语 `canonical`、`aliases`、`system_name` 及来源摘录 `quote`。摘录在条款中重复时需补充 `quote_start`。词条停用入口为 `DELETE` 同路径加词条 ID。

以下命令生成两份模拟系统资料及术语清单。导入时使用清单中的系统编号，核实发布后用相应的条款编号登记。

```powershell
. ./tools/maint/use-d-workspace.ps1
$glossary = Join-Path $env:CXO_RUN_DIR 'results/m04-b2/glossary'
uv run --directory backend --locked python -m tools.m04_b2 $glossary
```

独立关键词与向量候选供后续融合使用。

## 混合检索与引用

`POST /api/v1/knowledge/retrieve` 接受原问题和与独立检索相同的项目、系统范围。两路候选经 RRF 取前 30，补入有权读取的直接邻段，以本地 BGE 重排统一打分。正常请求默认邻段开启，最多返回 12 个片段及 8,000 个证据文本 token。`context_text` 是已计数的完整证据字符串。`trace` 按阶段返回片段标识、正文偏移、融合名次、邻段来源和重排分数。

证据计数使用固定版本的 DeepSeek V4.1 Flash tokenizer。离线部署可将 `tokenizer.json` 放入 `CXO_MODEL_CACHE/weights/DeepSeek-V4.1-Flash/517ef625df97ec57aadc91b67506a57c20fdc5bb/`。启动时模型服务仍按需加载，读取后核对 SHA-256。 [官方 tokenizer](https://huggingface.co/deepseek-ai/DeepSeek-V4.1-Flash/blob/517ef625df97ec57aadc91b67506a57c20fdc5bb/tokenizer.json)

每条证据的 `citation.read_url` 固定资料版本、条款以及核实正文偏移。阅读接口返回该条的已发布正文、定位和仍有权读取的附表入口。遇到无法唯一定位的摘录，证据标记为 `needs_verification`，仅靠该证据的结论保持待确认。

对照工具 `python -m tools.m04_b3 <API 地址> <案例 JSON> <结果 JSON>` 使用 `CXO_EVAL_USER` 和 `CXO_EVAL_PASSWORD` 登录。案例含 `id`、`query` 和按版本及出处核实的 `facts`。逐题保存两种邻段设置的阶段覆盖、最终上下文覆盖、证据文本 token 数及 GPU 重排用量。

## 来源规则与检索问答集

工作台「来源规则」供持有 `publish_source_rules` 权限的管理员维护。选择事项、项目范围、生效期和来源顺序，保存草稿后可选取样例查看采用依据的变化。有同级冲突时，页面显示可见规则、重叠范围和样例。划分适用范围或登记替代关系后，重新试运行才能发布。

知识发布人可在 `POST /api/v1/admin/knowledge/versions/{version_id}/source-statements` 登记条款中的具体说法，携带 `region_id`、`topic`、`fact_key`、`source_kind`、`value`、`quote` 和 `valid_from`。需要指定摘录起点、截止日、能力说明审核状态或明确被替代声明时，分别传 `quote_start`、`valid_until`、`reviewed` 或 `replaces`。

`POST /api/v1/knowledge/sources/resolve` 接受 `as_of` 和逐项的 `facts`。每项包括 `project_code`、`topic`、`fact_key` 及可选的 `system_code`。结果列明采用和待核实说法、固定版本引用、规则版本及核实途径。预置事项为 `capability`（系统能力）、`field`（字段口径）和 `access`（访问权限）。

```powershell
. ./tools/maint/use-d-workspace.ps1
$reviewRoot = Join-Path $env:CXO_RUN_DIR 'results/m04-b4/qa-review-v2'
uv run --directory backend --locked --offline python -m tools.m04_b4_eval $reviewRoot validate
```

新批次使用空目录执行 `generate`。逐题核对问题、参考答案、必要事实、证据版本与语言及可见范围，修订后执行 `review <题号> --reviewer <人工复核人> --decision approve --note <复核依据>`，有问题的题可记录 `reject`。题目变更会使旧签核失效。对应分组全部签核后，`freeze <development|acceptance> <输出文件>` 固定题目、源文档、版本摘要和复核记录。验收集参考答案仅供评测人使用。

## 自建指标评测系统

评测模块基于 FR-13 v1.1 自建证据链指标体系（评分版本 `m10-c2-v1`，完整覆盖门槛指标 `E1`、`E4`、`C1`、`C2`、`F1`、`F2`、`R1`、`R2`、`R3`、`R4`、`B1` 及诊断指标 `E2`、`F3`、`F4`、`R5`、`B2`–`B4`），数据库迁移至 `0031_evaluation_gates`。

Windows 宿主机运行以下命令前，在项目根目录点源加载 `tools/maint/use-d-workspace.ps1`，再进入 `backend/` 使用 `.venv\Scripts\python.exe` 执行，评测数据与产物保存在 `CXO_RUN_DIR`（保留集及终审记录须存放在应用容器挂载与备份目录之外）。

1. **基准制作与冻结（`tools.m10_b2`）**：
   - `seed` 生成问答开发 120／验收 60、诊断开发 40／验收 30 候选题，`material` 导出待发布资料与版本映射模板。
   - `draft` 使用 2–3 家非 DeepSeek 模型独立起草，`review-template` 与 `record-review` 完成人工终审登记。
   - `snapshot` 建立业务库逻辑快照，`freeze` 校验规模、终审与已发布资料后冻结基准版本，`export-inputs` 仅导出被测输入包。
2. **评测批次登记与执行（`tools.m10_b4` + 工作台「评测任务」）**：
   - `python -m tools.m10_b4 prepare --actor <账号UUID> --release <冻结目录> --system-version <版本> --commit <完整提交哈希> --sources <映射JSON> --spending-limit <批次上限元>` 登记评测计划。
   - 配置 `DEEPSEEK_API_KEY` 后运行 `python -m tools.m10_b4 worker --release <冻结目录>` 启动串行评分工作进程（全机 1 执行 + 3 等待，批内串行）。
   - 发起人在工作台「评测任务」预览费用并启动批次，结束后可查看分组结果、版本对比、只读共享及单指标补评。
3. **两步校准、交叉判定与 T-29 门槛冻结（`tools.m10_b8` + 工作台「校准 / 复核」）**：
   - 发起人在已结束的开发批次点击「校准」，完成首轮至少 30 条问答与 5 份诊断的两步盲审（先提交判断依据再查看自动分数）。
   - 运行 `python -m tools.m10_b8 cross --actor <账号UUID> --batch <开发批次UUID> --input <非DeepSeek供应商JSON>` 写入第二评审模型交叉判定。
   - 在校准对照页核对共用/分组候选门槛、人工一致率与盲点，由用户确认并冻结正式门槛版本（T-29）。
   - 独立验收批次须绑定已冻结门槛与系统版本提交哈希，并通过 `python -m tools.m10_b8 controls --actor <账号UUID> --batch <验收批次UUID> --input <JUnit XML>` 导入同版本的权限、撤权与审核确定性控制测试结果后，方可出具最终结论。

## Windows 本机 DeepSeek 密钥

在仓库根目录的 PowerShell 中运行 `& .\tools\maint\deepseek-key.ps1`，在密码框输入密钥并点击 Save key。再次运行可更换密钥，取消会保留原值。密文位于已被 Git 忽略的 `.runtime/deepseek.dpapi`，使用当前 Windows 账户的 DPAPI 保护。不要把密钥贴到命令行或聊天中。

在启动 API、worker 或压测的同一 PowerShell 进程中加载。已有进程变量优先，换密钥后请用新终端加载并重启相应服务。此操作不会写入用户级环境变量，也不会自动修改 Docker 配置。

```powershell
. .\tools\maint\use-d-workspace.ps1
& .\tools\maint\deepseek-key.ps1 -Load
Set-Location backend
.\.venv\Scripts\python.exe -m app.modules.models.verify_deepseek
```

最后一条命令只验证认证和模型清单。后续新启动的子进程会继承该环境变量。用完后关闭终端，或在该终端中执行 `Remove-Item Env:DEEPSEEK_API_KEY, Env:CXO_EXTERNAL_CREDENTIAL_CONFIGURED -ErrorAction SilentlyContinue`。

## 并发与开发批次复核

Windows 从仓库根目录执行。将 `$batchId` 设为要汇总的开发批次 UUID。先将 `CXO_TEST_DATABASE_URL` 和 `CXO_TEST_REDIS_URL` 指向隔离的 PostgreSQL（UTF-8、pgvector）和 Redis，缺少配置时对应集成测试会跳过。汇总命令单独使用 `CXO_DATABASE_URL` 指向有开发批次的库，仅读取已结束且仍保留明细的开发批次，无需模型密钥。

```powershell
. .\tools\maint\use-d-workspace.ps1
Set-Location backend
.\.venv\Scripts\python.exe -m pytest -q -rs tests/test_m11_b1.py tests/test_local_models.py tests/test_deepseek.py tests/test_durable_model_attempts.py tests/test_diagnosis_lifecycle.py tests/test_knowledge_index.py tests/test_resources.py tests/test_diagnosis_intake.py::test_revoke_attachment_before_or_after_handoff_removes_prefill
.\.venv\Scripts\python.exe -m tools.m11_b1 $batchId
```

可追加 `--observations "$env:CXO_RUN_DIR\results\m11-b1-local\observations.json"`。JSON 对象中 `qa_first_s`、`qa_total_s`、`page_s` 分别为问答首字、问答总耗时、单页解析的秒数数组，`ram_gb`、`vram_gb` 为采样峰值（十进制 GB）。各字段可省略，缺测列入 `missing`。记录样本来源、运行条件及采样范围，跨轮次数据不能用来推断同一次运行的容量。诊断耗时取完成态任务创建到对应报告生成的时间，分位数取升序第 ⌈p × n⌉ 项。API 按范围与状态分组，缓存输入已计入输入，预留与结算分列。
