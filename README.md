# CXO · 多智能体协作诊断系统（Multi-Agent）

[![CI](https://github.com/quenchc/Muti-Agent-Diagnose/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/quenchc/Muti-Agent-Diagnose/actions/workflows/ci.yml)

CXO 是一个面向企业 IT 和架构团队的多智能体项目。它让**方案、资产、合规三个 Agent** 协作评估业务需求，帮助团队判断哪些系统可以复用、哪些数据可以使用，以及上线前还需要哪些审批。

在协作模式下，方案 Agent 提出候选方案，资产和合规 Agent 并行核查数据与制度。发现证据缺口或权限冲突时，三个 Agent 会共享核查结果、发起补查，并据此修订方案或请求用户澄清。工作台还支持知识问答，最终报告可追溯到原始条款、数据版本和审核记录。

[快速开始](#快速开始) · [演示与验收](docs/acceptance.md) · [设计与需求](docs/requirements.md) · [部署与运维](docs/operations.md) · [验证记录](docs/B12-交付与维护.md)

## 多 Agent 协作架构

```mermaid
flowchart TD
    Card(["用户确认需求卡"]) --> Solution["方案 Agent<br/>匹配系统能力，提出复用方案"]
    Solution -->|核查数据| Asset["资产 Agent<br/>核对字段权限、项目映射和统计期间"]
    Solution -->|核查制度| Policy["合规 Agent<br/>核对适用条款、授权边界和必审角色"]
    Asset -->|数据可用范围| Board["共享证据与核查结果<br/>对照候选方案，识别缺口与冲突"]
    Policy -->|使用限制与审批要求| Board
    Board -.->|证据不足，发起补查| Solution
    Board -->|存在可行备选| Revise["修订方案并复核能力、数据和制度"]
    Board -->|关键条件待确认| Ask(["请求用户澄清"])
    Board -->|已有充分依据| Report["诊断报告<br/>技术适配、落地条件、审核路径与证据来源"]
    Revise -->|复核完成| Report
    Revise -->|仍需确认| Ask

    classDef agent fill:#e0f2fe,stroke:#0369a1,color:#0c4a6e,stroke-width:2px
    classDef shared fill:#fef3c7,stroke:#b45309,color:#78350f
    classDef output fill:#dcfce7,stroke:#15803d,color:#14532d
    class Solution,Asset,Policy agent
    class Board shared
    class Report output
```

蓝色节点代表三个 Agent。资产与合规核查并行执行，虚线表示补查。可查看[协作编排](backend/app/modules/diagnosis/collaboration.py)和[方案修订](backend/app/modules/diagnosis/revisions.py)的实现。

## 一个诊断示例

项目经理希望在看板中查看员工级明细。系统说明证明看板支持明细展示，但当前账号只有项目级汇总权限。

| 角色 | 核查内容 | 对方案的影响 |
| --- | --- | --- |
| 方案专家 | 将必需项与已审核的能力声明逐条匹配 | 保留有原文依据的技术能力 |
| 资产专家 | 核对字段可见性、项目映射和统计期间 | 标明不能读取的字段和缺失的数据范围 |
| 合规专家 | 检查适用制度、授权边界和必审角色 | 明细为必需条件时请求澄清，可协商时核验项目级聚合备选 |

报告分别呈现技术适配和落地条件。即使技术匹配，未确认的数据权限仍会阻止直接复用。审核通过也不会扩大数据权限。以上为合成场景，详见[候选方案修订示例](docs/B5-冲突与修订.md)。

## 系统架构

```mermaid
flowchart TD
    UI["React · TypeScript 工作台"] --> API["FastAPI · 身份与项目授权"]
    API --> QA["知识问答"]
    API --> Card["确认需求卡"]
    Card --> Worker["Celery · Redis 任务队列"]
    Worker --> Graph["诊断编排 · 方案 / 资产 / 合规"]
    QA --> Search["关键词与向量检索 · RRF 融合 · 重排"]
    Graph --> Search
    Graph --> Tools["只读资产工具与治理规则"]
    Search --> DB[("PostgreSQL · pgvector")]
    Tools --> DB
    QA --> Gateway["DeepSeek 网关 · 预算与调用台账"]
    Graph --> Gateway
    Graph --> Report["适配矩阵 · 审核 · Web / PDF 报告"]
    QA --> Eval["冻结评测与逐例复核"]
    Report --> Eval
```

- **证据可追溯**。从[检索流水线](backend/app/modules/knowledge/pipeline.py)追踪条款来源、版本和片段位置。项目或字段授权变化后，重新核验报告访问权限。
- **任务可恢复**。[诊断队列](backend/app/modules/diagnosis/queue.py)保存阶段进度，[调用记录](backend/app/modules/diagnosis/reliability.py)支持恢复已完成的工具操作。模型请求先核价并预留预算。
- **结果可复核**。[评测模块](backend/app/modules/evaluation)分别记录证据、事实、需求覆盖和行为指标。评分缺失、生成失败和不适用各自统计。

## 当前状态

默认启用原诊断流程。多智能体协作和单候选报告仍处于验证阶段。可在隔离演示环境按[协作模式说明](docs/B12-交付与维护.md#协作模式)开启。已用真实 DeepSeek 对同一批 **60 条问答、30 条诊断**重新生成结果。自动评分进度、未达项和开发版差异见 [B11 回归记录](docs/B11-同集评分回归.md)。该批次复用了历史题目，不能据此推断新样本准确率。

## 工作流程

1. **知识问答**。选择授权项目，检索已发布条款，沿引用打开原文及版本。资料不足时显示缺口。
2. **需求确认**。从问答、附件或新需求起草需求卡，核对项目、使用人群、数据类别、必需项和预期输出。
3. **并行诊断**。方案、资产、合规三个专家按确认范围调用只读工具。缺少必要依据时补查或请求澄清。
4. **报告与审核**。查看适配矩阵、风险、来源和建设建议，按角色审核，保留修订记录，支持 Web 与 PDF。
5. **质量评测**。隔离开发与独立验收资料，冻结基准和门槛，保存逐例结果、费用记录与人工复核意见。

## 快速开始

以下步骤适用于 Windows、Docker Desktop 与 WSL2。准备 Node.js 24 和 Docker Compose。首次构建需要下载镜像、依赖和模型，建议先查看[运行环境](docs/operations.md#运行环境)。运行 Docker 前确认 Docker Desktop 的磁盘映像位于 D 盘。CPU 配置适合检查基础服务，完整的本地重排需要可用的 CUDA 环境。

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
