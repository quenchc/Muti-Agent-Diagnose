# CXO 企业 AI 诊断智能体

面向企业 IT 和架构团队的本地工作台。团队可以查询已发布的制度和系统说明，也可以把业务需求转成可追溯的方案诊断报告，核对已有能力、数据可用性和审核要求。

[部署与运维](docs/operations.md) · [需求与设计](docs/requirements.md) · [演示与验收](docs/acceptance.md) · [持续集成](.github/workflows/ci.yml)

## 工作流程

1. **知识问答**。选择授权项目，检索已发布条款，沿引用打开原文及版本。资料不足时显示缺口。
2. **需求确认**。从问答、附件或新需求起草需求卡，核对项目、使用人群、数据类别、必需项和预期输出。
3. **并行诊断**。方案、资产、合规三个专家按确认范围调用只读工具。缺少必要依据时补查或请求澄清。
4. **报告与审核**。查看适配矩阵、风险、来源和建设建议，按角色审核，保留修订记录，支持 Web 与 PDF。
5. **质量评测**。隔离开发与独立验收资料，冻结基准和门槛，保存逐例结果、费用记录与人工复核意见。

## 快速开始

以下步骤适用于 Windows、Docker Desktop 与 WSL2。准备 Node.js 24 和 Docker Compose。首次构建需要下载镜像、依赖和模型，建议先查看[运行环境](docs/operations.md#运行环境)。运行 Docker 前确认 Docker Desktop 的磁盘映像位于 D 盘。

在 WSL2 的仓库根目录运行以下命令。示例使用 CPU，如已配置 NVIDIA GPU，请将 `CXO_GPU` 改为 `1`。

```bash
export CXO_GPU=0 CXO_MODELS=1
export CXO_DATA_DIR="$PWD/.runtime/data"
export CXO_BACKUP_DIR="$PWD/.runtime/backups"
export CXO_TECH_LOG_DIR="$PWD/.runtime/logs/technical"
export CXO_MODEL_CACHE="$PWD/.runtime/cache/models"
install -d -m 0700 "$CXO_DATA_DIR" "$CXO_BACKUP_DIR" "$CXO_TECH_LOG_DIR" "$CXO_MODEL_CACHE"
test -e deploy/.env || (umask 077; printf 'POSTGRES_PASSWORD=%s\n' "$(openssl rand -hex 24)" > deploy/.env)

# 启用真实问答与诊断时输入 DeepSeek 密钥。仅检查基础服务时可留空。
read -rsp "DeepSeek API key: " DEEPSEEK_API_KEY
printf "\n"
export DEEPSEEK_API_KEY

bash tools/maint/compose.sh build api model-svc
bash tools/maint/compose.sh up -d --wait postgres
bash tools/maint/compose.sh run --no-deps api python -m app.modules.operations.db upgrade
bash tools/maint/compose.sh up -d --wait --wait-timeout 120
curl -fsS http://127.0.0.1:8000/health/ready
```

首次建库后初始化两名管理员。已有环境跳过初始化，按[账号管理说明](docs/operations.md#账号和项目管理)维护授权。

```bash
bash tools/maint/compose.sh exec api python -m app.modules.identity.maintenance init-admins
```

在 Windows PowerShell 的仓库根目录启动前端。

```powershell
. .\tools\maint\use-d-workspace.ps1
Set-Location frontend
npm ci
npm run dev
```

打开终端显示的工作台地址，默认为 [http://127.0.0.1:5173](http://127.0.0.1:5173)。首次登录修改口令，创建项目并授权。按[演示指南](docs/acceptance.md)导入模拟资料，完成条款核实与发布。

**数据与费用** · 向量检索与重排由本地模型执行。启用 DeepSeek 后，模型请求会将问题及必要的相关材料发送至外部服务。先核对[单价与预算](docs/operations.md#deepseek-接入验证)，只使用获准发送的内容。密钥、运行数据、模型权重、备份和评测答案均不随仓库分发。

## 仓库结构

| 目录 | 职责 |
| --- | --- |
| [backend/app](backend/app) | FastAPI 接口、业务模块、模型服务及 Celery 后台任务 |
| [backend/migrations](backend/migrations) | PostgreSQL 与 pgvector 数据库迁移 |
| [backend/tools](backend/tools) | 模拟数据生成、检索验证、基准制作与评测 |
| [backend/tests](backend/tests) | 单元、集成与权限回归测试 |
| [backend/maintenance-age](backend/maintenance-age) | 加密备份辅助程序 |
| [frontend](frontend) | React、TypeScript、Vite 与 Ant Design 工作台 |
| [deploy](deploy) | Compose 服务、GPU 配置与数据库初始化 |
| [tools/maint](tools/maint) | 启动、密钥管理、备份恢复与部署检查 |

## 开发与维护

- [测试与构建](docs/operations.md#开发和验收)使用独立测试库。数据库迁移应串行执行。
- [备份](docs/operations.md#本机加密备份)及[恢复与切换](docs/operations.md#独立恢复与切换)前，核对数据目录、归档摘要和密钥保管方式。
- 使用原启动环境执行 `bash tools/maint/compose.sh down` 可停止服务并保留数据卷。
