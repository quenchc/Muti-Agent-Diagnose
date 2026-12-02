from datetime import date, timedelta
from random import Random

SEED = 30301
SNAPSHOT_DATE = date(2026, 11, 30)
PROJECT_TYPES = ("research", "production", "handoff")
SIZES = {"milestone": 7500, "research_task": 7500, "production_batch": 7500, "quality_record": 7500}
KEYS = {
    "project": ("project_id",),
    "source_project_mapping": ("source_system", "source_project_no"),
    "milestone": ("project_id", "milestone_no"),
    "research_task": ("project_id", "task_no"),
    "production_batch": ("project_id", "batch_no"),
    "quality_record": ("project_id", "batch_no", "record_no"),
    "delivery_history": ("project_id", "milestone_no", "sequence_no"),
}
STATES = {
    "project": ("进行中", "已完成", "暂停", "已取消"),
    "source_project_mapping": ("verified", "pending", "conflict"),
    "milestone": ("未开始", "进行中", "已完成", "已取消"),
    "research_task": ("计划中", "进行中", "已完成", "搁置"),
    "production_batch": ("排产", "生产中", "完成", "作废"),
    "quality_record": ("待检", "检验中", "合格", "偏差处理中", "已放行"),
}


def build_baseline():
    rng = Random(SEED)
    projects = []
    mappings = []
    links = {}
    customers = [f"C{number:02}" for number in range(1, 9) for _ in range(4 if number <= 6 else 3)]
    regions = ["CN"] * 22 + ["overseas"] * 8
    rng.shuffle(customers)
    rng.shuffle(regions)
    for index, (customer, region) in enumerate(zip(customers, regions, strict=True), start=1):
        project_id = f"SIM-P{index:03}"
        project_type = PROJECT_TYPES[(index - 1) // 10]
        name = "进度协同看板" if index in (1, 11) else f"模拟企业项目 {index:02}"
        projects.append(
            {
                "project_id": project_id,
                "name": name,
                "project_type": project_type,
                "customer_code": customer,
                "division_code": f"BU{(index - 1) % 3 + 1}",
                "region": region,
                "status": rng.choice(STATES["project"]),
            }
        )
        for system in ("RD", "PROD"):
            if (system, project_type) in (("RD", "production"), ("PROD", "research")):
                continue
            source_project_no = f"{system}-{index:04}"
            link = {
                "source_system": system,
                "source_project_no": source_project_no,
                "project_id": project_id,
            }
            links[project_id, system] = link
            mappings.append(
                {
                    **link,
                    "project_type": project_type,
                    "verification_status": "verified",
                    "verification_ref": f"SIM-MAP-{source_project_no}",
                }
            )

    milestones = []
    history = []
    for (project_id, system), link in links.items():
        if system != "RD" and (project_id, "RD") in links:
            continue
        for number in range(1, 251):
            source = link if number % 2 else links.get((project_id, "PROD"), link)
            due = date(2026, 1, 1) + timedelta(days=rng.randrange(180))
            status = rng.choice(STATES["milestone"][:3])
            completed = due + timedelta(days=rng.randrange(-8, 12)) if status == "已完成" else None
            row = {
                **source,
                "milestone_no": f"M{number:04}",
                "status": status,
                "first_commitment_date": due,
                "effective_due_date": due,
                "actual_completion_date": completed,
                "cancellation_effective_date": None,
                "owner_ref": f"SIM-OWNER-{(number - 1) % 12 + 1:02}",
            }
            if project_id == "SIM-P001" and number <= 6:
                _delivery_examples(row, number, history)
            milestones.append(row)

    tasks = []
    batches = []
    quality = []
    for (_, system), link in links.items():
        for number in range(1, 376):
            planned = date(2026, 2, 1) + timedelta(days=rng.randrange(225))
            if system == "RD":
                status = rng.choice(STATES["research_task"])
                tasks.append(
                    {
                        **link,
                        "task_no": f"R{number:04}",
                        "status": status,
                        "planned_start_date": planned - timedelta(days=10),
                        "planned_completion_date": planned,
                        "actual_completion_date": planned if status == "已完成" else None,
                        "stage": rng.choice(("方案设计", "集成验证", "交接准备")),
                    }
                )
            else:
                status = rng.choice(STATES["production_batch"])
                batch = {
                    **link,
                    "batch_no": f"B{number:04}",
                    "status": status,
                    "planned_completion_date": planned,
                    "size": rng.randrange(100, 5001),
                    "actual_completion_date": planned if status == "完成" else None,
                }
                batches.append(batch)
                status = rng.choice(STATES["quality_record"]) if status == "完成" else "待检"
                quality.append(
                    {
                        **link,
                        "batch_no": batch["batch_no"],
                        "record_no": "Q0001",
                        "status": status,
                        "inspection_status": {"待检": "待检", "检验中": "检验中"}.get(
                            status, "已检"
                        ),
                        "deviation_status": "处理中" if status == "偏差处理中" else "无未结偏差",
                        "release_status": "已放行" if status == "已放行" else "未放行",
                        "record_system": "QMS",
                    }
                )
    return {
        "project": projects,
        "source_project_mapping": mappings,
        "milestone": milestones,
        "delivery_history": history,
        "research_task": tasks,
        "production_batch": batches,
        "quality_record": quality,
    }


def _delivery_examples(row, number, history):
    def november(day):
        return date(2026, 11, day)

    first = date(2026, 10, 31) if number == 1 else november(15)
    effective = first
    completed = {1: november(10), 2: november(12)}.get(number)
    cancelled = {4: november(14), 5: november(16)}.get(number)
    key = {"project_id": row["project_id"], "milestone_no": row["milestone_no"]}
    reschedules = {
        1: [(date(2026, 10, 29), november(5)), (november(3), november(10))],
        2: [(november(16), november(25))],
        6: [(november(13), date(2026, 12, 5))],
    }
    for index, (approved_on, new_due) in enumerate(reschedules.get(number, ()), start=1):
        history.append(
            {
                **key,
                "sequence_no": index,
                "event_type": "reschedule",
                "approved_on": approved_on,
                "previous_due_date": effective,
                "new_due_date": new_due,
                "cancellation_effective_date": None,
                "decision_ref": f"SIM-APP-M{number:04}-{index:02}",
            }
        )
        if approved_on < effective:
            effective = new_due
    if cancelled:
        history.append(
            {
                **key,
                "sequence_no": 1,
                "event_type": "cancel",
                "approved_on": cancelled,
                "previous_due_date": None,
                "new_due_date": None,
                "cancellation_effective_date": cancelled,
                "decision_ref": f"SIM-CANCEL-M{number:04}",
            }
        )
    row.update(
        first_commitment_date=first,
        effective_due_date=effective,
        actual_completion_date=completed,
        cancellation_effective_date=cancelled,
        status="已取消" if cancelled else "已完成" if completed else "进行中",
    )


def asset_catalog():
    metric = {
        "label": "准时交付率",
        "unit": "交付项",
        "as_of": "period_end",
        "period_basis": "effective_due_date",
        "numerator": "分母中于有效到期日或之前实际完成的交付项数。",
        "denominator": "有效到期日落在期间内（含起止日）且到期时仍应履行的交付项数，含逾期未交。",
        "reschedule": (
            "从首次正式承诺日起按批准顺序还原。须在当时有效到期日前获批才更新，逾期补批保留原结果。"
        ),
        "cancellation": "到期前正式生效的取消排除并单列。到期后取消保留到期时结果。",
        "missing_dates": "报告已核实子集及待核实数。已核实分母为零时无可计算比例。",
        "required_fields": [
            "first_commitment_date",
            "effective_due_date",
            "actual_completion_date",
            "cancellation_effective_date",
        ],
        "supporting_asset": "delivery_history",
        "authority": "RD / PROD，源系统口径须逐项核对",
    }
    names_and_scopes = {
        "project": ("企业项目主表", "全局"),
        "source_project_mapping": ("源系统项目映射", "全局"),
        "milestone": ("里程碑与交付", "项目内"),
        "research_task": ("研发任务", "项目内"),
        "production_batch": ("生产批次", "项目内"),
        "quality_record": ("质量状态", "项目内"),
        "delivery_history": ("交付变更历史", "交付项内"),
    }
    return {
        "dictionary_version": "sim-dictionary-v1",
        "assets": {
            asset: {
                "label": label,
                "key": KEYS[asset],
                "key_scope": scope,
                "source_statuses": STATES.get(asset, ()),
                "owner_ref": f"SIM-STEWARD-{number:02}",
                "restricted_fields": ["owner_ref"] if asset == "milestone" else [],
                "metrics": {"on_time_delivery": metric} if asset == "milestone" else {},
            }
            for number, (asset, (label, scope)) in enumerate(names_and_scopes.items(), start=1)
        },
    }
