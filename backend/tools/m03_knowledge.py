import hashlib
from pathlib import Path

# Each topic supplies a distinct source observation in both corpus languages.
TOPICS = {
    "systems": [
        (
            "交付进度看板",
            "Delivery dashboard",
            "按有效到期日分组，展示待交积压和已完成项。",
            "Groups open and completed deliverables by effective due date.",
        ),
        (
            "研发任务台账",
            "Research task register",
            "按项目查看阶段和任务状态，保留计划开始及完成日期。",
            "Shows task stages, statuses and planned dates by research project.",
        ),
        (
            "生产计划视图",
            "Production scheduling view",
            "按生产项目及批次展示排产和完成情况。",
            "Shows scheduled and completed batches by production project.",
        ),
        (
            "质量状态摘要",
            "Quality status summary",
            "读取 QMS 状态摘要，放行决策留在 QMS。",
            "Reads QMS status summaries while release decisions remain in QMS.",
        ),
        (
            "系统编号对照",
            "System identifier crosswalk",
            "按系统名和源编号提取项目映射的核实记录。",
            "Looks up mapping evidence by source system and original project number.",
        ),
        (
            "研发生产交接",
            "Research-to-production handoff",
            "并列展示交接项目的研发与生产里程碑。",
            "Shows research and production milestones side by side for handoff projects.",
        ),
        (
            "周报导出",
            "Weekly report export",
            "导出经项目授权的汇总，附导出日期与批次版本。",
            "Exports project-authorized summaries with the export date and batch version.",
        ),
        (
            "改期待办",
            "Reschedule review queue",
            "列出待核的到期日调整和对应批准凭据。",
            "Lists due date revisions awaiting confirmation and their approval references.",
        ),
        (
            "异常复核工作台",
            "Data exception workbench",
            "展示脱敏的问题样本和受影响记录数量。",
            "Shows redacted exception samples and counts of affected records.",
        ),
        (
            "报表证据追踪",
            "Report evidence tracking",
            "保留报表所用来源版本和具体条款位置。",
            "Retains the source versions and clause locators used in reports.",
        ),
    ],
    "data": [
        (
            "企业项目编号",
            "Enterprise project identifier",
            "项目编号全局唯一，同名项目各自保留。",
            "Enterprise IDs are unique. Projects may share a name.",
        ),
        (
            "源项目编号",
            "Source project number",
            "系统名和源项目编号组成全局业务键，缺核实凭据时关联待定。",
            "The source system and project number form a global key. Verify each link.",
        ),
        (
            "有效到期日",
            "Effective due date",
            "根据当时有效承诺与批准顺序还原到期日。",
            "Reconstruct the due date from each effective commitment and the approval sequence.",
        ),
        (
            "实际完成日",
            "Actual completion date",
            "完成日期为空时，要区分未完成和完成后缺录。",
            "Distinguish an unfinished deliverable from a completed one with an unrecorded date.",
        ),
        (
            "取消生效日期",
            "Cancellation effective date",
            "保存取消批准依据及生效日期，统计时与有效到期日比较。",
            "Keep cancellation approval evidence and compare its effective date to the due date.",
        ),
        (
            "研发任务阶段",
            "Research task stage",
            "任务号只在项目内唯一，任务记录可独立于生产批次存在。",
            "Task numbers are unique within a project. A task may have no production batch.",
        ),
        (
            "生产批次编号",
            "Production batch number",
            "在项目内用批次编号校验质量状态的目标记录。",
            "Validate a quality record's batch reference within the same project.",
        ),
        (
            "质量记录系统",
            "Quality system of record",
            "用记录系统定位检验、偏差及放行状态的权威来源。",
            "The system of record identifies the source for inspection, deviation and release.",
        ),
        (
            "来源状态字典",
            "Source status dictionary",
            "按字典版本验证源状态，另记看板映射是否缺失。",
            "Validate source statuses by dictionary version. Track missing dashboard mappings.",
        ),
        (
            "负责人编号",
            "Restricted owner reference",
            "只在获授该字段的范围内读取负责人编号。",
            "Allow access to the owner reference only within an explicit field grant.",
        ),
    ],
    "compliance": [
        (
            "项目授权登记",
            "Project access register",
            "申请单记录用途、项目、授权人和授权期限。",
            "An access request records its purpose, project, authorizer and validity period.",
        ),
        (
            "最小字段集",
            "Minimum field set",
            "进度报表按用途列出必需字段，受限字段须单独审批。",
            "List fields needed for the progress report. Obtain approval for restricted fields.",
        ),
        (
            "证据版本共享",
            "Evidence version sharing",
            "共享指定版本，撤销项目权限后重新检查引用访问。",
            "Share a specific version. Recheck evidence access when a project grant ends.",
        ),
        (
            "资料到期复核",
            "Evidence expiration review",
            "到期资料进入复核队列，判断当前证据时须核对生效期。",
            "Check effective periods before using evidence. Route expired documents for review.",
        ),
        (
            "统计分歧处理",
            "Conflicting metric definitions",
            "汇总不同部门指标前，先记录各方分母和适用期间。",
            "Record each team's denominator and period before comparing metrics.",
        ),
        (
            "资产责任交接",
            "Asset stewardship handoff",
            "负责人离开时，把资产、代理人和有效期交给指定团队。",
            "When a steward leaves, record the new team, deputy and effective period.",
        ),
        (
            "受控导出",
            "Controlled export",
            "导出记录包含字段范围、收件范围和审批编号。",
            "The export record includes the field scope, recipients and approval reference.",
        ),
        (
            "状态摘要使用",
            "Authorized use of status summaries",
            "审批单明确读取摘要、复制明细和写回原记录各自的用途。",
            "Approvals specify summary access, detail copying or writes to the system of record.",
        ),
        (
            "数据分类登记",
            "Data classification register",
            "台账记录业务字段分类、分类依据和复核人。",
            "The register records field classification, its rationale and the reviewer.",
        ),
        (
            "电子记录留痕",
            "Electronic record audit trail",
            "演示审计记录包含操作者、时间及版本号。",
            "The simulated audit trail identifies the actor, time and record version.",
        ),
    ],
}

PROFILES = [
    (
        "zh",
        "研发项目试点",
        "试点按单个研发项目核对源表，抽查任务编号及阶段字段。",
        "范围限研发阶段。交接前请研发数据负责人核对映射。",
    ),
    (
        "zh",
        "生产例会",
        "例会按生产项目查询期间，抽样对照生产批次和质量摘要。",
        "质量明细仍由记录系统维护；生产数据负责人确认覆盖期间。",
    ),
    (
        "zh",
        "跨阶段交接",
        "交接验收使用两个来源系统的编号，逐一保留核实凭证。",
        "无法找到唯一核实映射的记录在交接清单中单列待核实。",
    ),
    (
        "zh",
        "月末冻结",
        "月度复盘采用固定数据版本，记录实际覆盖日和缺口。",
        "对于跨期调整，查验批准日期和原有承诺。",
    ),
    (
        "en",
        "Regional pilot",
        "The overseas pilot checks its source export against the project access register.",
        "A local steward confirms the source key and the period covered by the export.",
    ),
    (
        "en",
        "Portfolio review",
        "The monthly review compares delivery evidence across research and production.",
        "Record each source definition until business owners approve a common scope.",
    ),
]

OFFICIAL_REFERENCES = {
    (8, 3): {
        "title": "中华人民共和国数据安全法",
        "official_url": "https://wb.flk.npc.gov.cn/flfg/PDF/8a19eb7aaa1e463cb21ff7cc2bac99d1.pdf",
        "publisher": "全国人民代表大会常务委员会公报",
        "edition": "2021 年第 5 期",
        "source_locator": "第 21、27 条（公报第 353 页）",
        "verified_on": "2026-12-01",
        "summary": (
            "第 21 条建立数据分类分级保护制度。第 27 条规定数据处理活动的安全管理义务，"
            "并为重要数据处理者规定负责人和管理机构要求。"
            "应用到具体企业数据时，应核对范围和适用目录。"
        ),
    },
    (9, 5): {
        "title": "21 CFR Part 11 — Electronic Records and Electronic Signatures",
        "official_url": "https://www.govinfo.gov/content/pkg/CFR-2025-title21-vol1/pdf/CFR-2025-title21-vol1-part11.pdf",
        "publisher": "U.S. Government Publishing Office",
        "edition": "2025-04-01 CFR edition",
        "source_locator": "21 CFR §§ 11.1 and 11.10(d)–(e)",
        "verified_on": "2026-12-01",
        "summary": (
            "Section 11.1 defines the scope of the electronic records provisions. "
            "Within that scope, section 11.10 calls for authorized access and time-stamped audit "
            "trails for covered closed systems. Confirm the scope for the specific project."
        ),
    },
}


def write_knowledge(baseline: Path):
    documents = []
    (baseline / "knowledge").mkdir()
    for domain, topics in TOPICS.items():
        for topic_number, (title_zh, title_en, note_zh, note_en) in enumerate(topics):
            for profile_number, (language, profile, observation, limit) in enumerate(PROFILES):
                document_id = (
                    f"{domain.upper()}-{topic_number * len(PROFILES) + profile_number + 1:03}"
                )
                path = f"knowledge/{document_id}.md"
                meta = {
                    "document_id": document_id,
                    "primary_domain": domain,
                    "primary_language": language,
                    "path": path,
                }
                official = (
                    OFFICIAL_REFERENCES.get((topic_number, profile_number))
                    if domain == "compliance"
                    else None
                )
                if official:
                    meta.update(kind="real_standard", **official)
                    source = f"[{official['publisher']}]({official['official_url']})"
                    body = (
                        f"# {official['title']}\n\n{official['summary']}\n\n"
                        f"{official['edition']} · {official['source_locator']}"
                        f" · {official['verified_on']}\n\n{source}\n"
                    )
                else:
                    title = (
                        f"{title_zh} · {profile}" if language == "zh" else f"{title_en} · {profile}"
                    )
                    meta.update(
                        kind="simulated", title=title, version="1", effective_on="2026-01-01"
                    )
                    if language == "zh":
                        body = (
                            f"# {title}\n\n模拟资料，编号 `{document_id}`。"
                            f"\n\n## 用途\n\n{note_zh}\n\n## 核对场景\n\n{observation}"
                            f"\n\n## 适用范围\n\n{limit}\n"
                        )
                    else:
                        body = (
                            f"# {title}\n\nSimulated material, reference `{document_id}`."
                            f"\n\n## Use\n\n{note_en}\n\n## Verification scenario\n\n{observation}"
                            f"\n\n## Scope\n\n{limit}\n"
                        )
                content = body.encode("utf-8")
                (baseline / path).write_bytes(content)
                documents.append({**meta, "sha256": hashlib.sha256(content).hexdigest()})
    return documents
