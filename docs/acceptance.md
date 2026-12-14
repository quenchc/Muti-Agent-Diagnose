# CXO 本机交付与验收手册

面向演示人员、维护者和验收人。正式结论须同时具备独立评测、权限等控制测试、规定的人工复核和用户签收记录。本机演示不能证明企业生产环境的容量和可用性。

## 一、启动和导入

1. 在 Windows 仓库根目录执行 `. .\tools\maint\use-d-workspace.ps1`。确认模型缓存在 `CXO_MODEL_CACHE`，验收文件在 `CXO_RUN_DIR/results`。用 Docker 前先核对 Docker Desktop 的 Disk image location 在 D 盘。WSL 使用对应的 `/mnt/d/` 路径。
2. 按 [启动流程](operations.md#启动) 在 WSL 项目根目录配置互不嵌套的数据、备份、日志和模型目录，构建服务、启动 PostgreSQL、执行迁移，再启动 API、Worker、Redis 及模型服务。已有环境先确认数据库与备份，勿重新初始化。运行 `bash tools/maint/compose.sh ps` 并检查 `curl -fsS http://127.0.0.1:8000/health/ready`。当前数据库应为 `0031_evaluation_gates`，就绪检查应返回 ok。单独核实 Worker 和模型队列。
3. 首次部署按 [账号和项目管理](operations.md#账号和项目管理) 初始化管理员，首次登录改口令。为提交人授予项目提交权限，为只读用户授予项目读取权限，审核人另设。管理员的管理权限不能代替业务数据授权。
4. 前端在 Windows 的 `frontend` 目录使用 Node 24 执行 `npm ci`、`npm run build` 和 `npm run dev`，打开终端显示的地址。API 非默认端口时先设置 `CXO_API_URL`。在真正发起模型请求的 API、Worker 或宿主机执行进程配置密钥，核实价格和预算。Windows 密钥加载详见 [密钥说明](operations.md#windows-本机-deepseek-密钥)。环境变量不会跨终端自动同步。
5. 仅在演示库按 [模拟资料生成](operations.md#模拟资产和知识资料) 生成固定批次，建立对应项目。按 [模板导入](operations.md#模板导入与资产预览) 导入清单、登记版本并配置里程碑预览，核对行数、来源编号和当前数据批次。资料管理员在「知识资料」选择项目，导入 Markdown，核实条款、附表和依赖后发布。等向量索引完成，普通成员查询一条已发布定义并打开引用定位。独立验收资料另走下节，不能用于演示或调参。

## 二、演示与签收矩阵

建议先用提交人演示正常路径，再切换只读用户和独立审核人。记录账号角色、版本、任务或报告编号、实际结果、偏差和复测证据。使用新版本重新诊断时保留旧版记录。

| 编号 | 操作 | 可判定的预期结果 |
| --- | --- | --- |
| 01 | 登录，按编码和权限过滤项目，点击去提问 | 仅显示授权项目，带入所选范围，待用户新建会话 |
| 02 | 查询已发布条款，打开引用，尝试访问未授权版本 | 正确定位原文。无权访问时不能读取原文或下载 |
| 03 | 从问答转诊断，制造附件与输入冲突，修改并确认 | 未确认不执行，重复确认只生成一个任务，需求版本可查 |
| 04 | 提交四条，检查三专家、补查与取消恢复 | 同时执行最多三条，补查不超过首轮后四轮，断点恢复不重复发布 |
| 05 | 查看受限字段、证据缺口与预览 | 未确认范围不可越过，缺少证据不能推断低风险 |
| 06 | 自审、并行审核、退回、修订再提交 | 禁止自审，缺必需意见不得通过，旧意见不能批准新版本 |
| 07 | 比较 Web 与 PDF，撤销附表授权后重复访问 | 版本、状态和证据对应，撤权后缓存不得恢复访问 |
| 08 | 备份、校验并恢复到独立目录 | 文件、版本关联、权限、费用门禁和恢复状态均可核查 |
| 09 | 执行独立验收，逐例比较冻结预期与实际 | 60 条问答、30 条诊断，无遗漏。评分、复核、异常和控制证据完整 |

签收记录应包括日期、签收人、系统版本及完整提交哈希、基准与语料快照 ID、门槛版本、批次 ID、证据位置、未达项与处理意见。尚未执行的项目保留待验状态。

## 三、独立验收

### 终审与资料隔离

以下 PowerShell 在仓库根目录开始。操作人需具备验收资料权限。网页只在本机打开，不启动文件共享，不放进前端目录或业务数据挂载。页面不联网，不自动保存。先阅读来源与需求卡，逐字段核对候选依据、必需结论、禁答项、行为、跨语言必要性及冲突，填入真实终审人和依据。候选均不正确时停止该例，用基准制作工具修订标注后重新校验。不要为凑进度任选一项。

```powershell
. .\tools\maint\use-d-workspace.ps1
Set-Location backend
$py = '.\.venv\Scripts\python.exe'
$base = Join-Path $env:CXO_RUN_DIR 'results/m10-b2/candidates-v3'
$out = Join-Path $env:CXO_RUN_DIR 'results/m11-b2'
# 已有 review.html 时直接打开。重建时使用新的文件名。
& $py -m tools.m11_b2 $base "$out\review.html"
```

通过「导出进度」保存到 D 盘受控目录。中断后用「恢复进度」载入最近的 JSON。完成 90 条后将完整文件保存为下列路径并导入。字段缺失、提案哈希不匹配或证据定位失败时先修正对应记录。工具不会覆盖已有终审目录。

```powershell
& $py -m tools.m11_b2 $base "$out\reviews" --decisions "$out\acceptance-decisions.json"
```

### 冻结和执行

1. 按 `$base\material\acceptance\import-manifest.json` 将验收资料发布到独立项目，登记已核实的能力声明与版本映射，检查引用和索引。按同目录 source-map 模板生成 `$out\source-map.json`。使用能读取相应项目并有评测权限的账号，将其 UUID 赋给 `$actor`。确认目标库有已冻结且评分版本匹配的 T-29，核对可用额度、核价有效期和对账状态。
2. 连接目标库后执行下列命令，将 snapshot 返回的 UUID 赋给 `$corpus`。冻结后只将 inputs.json 交给被测系统。终审文件、参考答案和评分依据保留在宿主机。

```powershell
& $py -m tools.m10_b2 snapshot --actor $actor
& $py -m tools.m10_b2 freeze --actor $actor --corpus $corpus --split acceptance --seed "$base\seed.json" --drafts "$base\drafts" --reviews "$out\reviews" --source-map "$out\source-map.json" --output "$out\release"
& $py -m tools.m10_b2 export-inputs --actor $actor --release "$out\release" --output "$out\inputs.json"
```

3. 在批准的模型调用范围内，按冻结快照和项目范围运行每条输入。逐例保存问答尝试或报告版本 UUID，形成以案例编号为键的 `$out\sources.json`。确认案例唯一、无复用、报告与确认卡一致，不能把基准作为输入。按 [评测系统操作说明](operations.md#自建指标评测系统) 执行 prepare、费用预览和启动，绑定同一候选提交、系统版本、费用上限及门槛。启动评分 worker 后在评测任务中检查进度。
4. 在同一干净提交上执行下列控制检查。测试数据库须独立于业务库，配置 `CXO_TEST_DATABASE_URL`，使用 UTF-8 和 pgvector。避免向同一测试库并行启动多套迁移。系统版本 `$version` 和批次 `$batch` 须取自本次正式登记。预演加 `--rehearsal` 并更换输出目录，预演不生成可导入的 controls.xml。

```powershell
& $py -m tools.m11_controls "$out\controls" --system-version $version
& $py -m tools.m10_b8 controls --actor $actor --batch $batch --input "$out\controls\controls.xml"
```

5. **逐例台账**应包含案例 ID、冻结预期与证据、实际尝试或报告、生成上下文版本、各指标的适用性与原分数、差异、未达原因、复核依据与处理状态。评分失败保留待完成。每组每个指标的不适用率超过 20% 时，由用户确认样本充分性。对低分、评分异常和危险项执行规定复核，两组分别对其余达标案例随机抽查 20%，向上取整。复核意见独立存储。权限、撤权或审核控制失败不得由质量分抵消。正式质量结论以工作台完成复核后的记录为准。
6. 把批次结论、原始控制测试及未达项附到签收矩阵。若根据验收样本调整系统，须另备未参与调优的保留集再次主张独立验证。

## 四、排错、备份与恢复

| 现象 | 先查什么 | 处理 |
| --- | --- | --- |
| 登录后 503 | ready 中的 database、broker、storage | 确认迁移是否进行中，核对 Redis 和数据目录权限，勿重复执行迁移 |
| 问答无依据或不可预览 | 项目、字段、发布状态、附表及当前索引 | 按原版本重查权限和依赖，区分无结果、无权和模型失败 |
| 排队不动或重复投递 | Worker、运行中任务和检查点 | 先查任务事件和版本，使用已有任务恢复，避免重复创建和计费 |
| 费用暂停 | 价格有效期、任务限额、月限额、未知回执 | 核实平台账单和余额，未对账记录保留，不能清空台账重跑 |
| PDF 不可用 | 当前来源权限、版本及字体 | Windows 核对 CXO_WEASYPRINT_EXE，使用项目支持的独立程序，再验页眉状态与中文字体 |

在 WSL 按 [加密备份](operations.md#本机加密备份) 运行 status、backup、list、verify。保存独立口令，核对归档 SHA-256。恢复先按 [独立恢复与切换](operations.md#独立恢复与切换) 指定新库和空目录，执行 restore、validate-restore。验证通过后由维护者决定是否 switch。切换后复核授权、对账、重新配置外部密钥和校验模型，确认后才恢复计费。切换中断用 recover-switch，切换后 24 小时内按手册处理 rollback。演示时不要切换实际业务库。
