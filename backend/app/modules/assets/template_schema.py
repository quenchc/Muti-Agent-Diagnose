from dataclasses import dataclass
from typing import Literal

AssetCode = Literal[
    "project",
    "source_project_mapping",
    "milestone",
    "research_task",
    "production_batch",
    "quality_record",
    "delivery_history",
]


@dataclass(frozen=True)
class Template:
    label: str
    fields: tuple[str, ...]
    key: tuple[str, ...]
    preview: tuple[str, ...]
    optional: tuple[str, ...] = ()
    state_field: str | None = None
    states: tuple[str, ...] = ()
    parents: tuple[AssetCode, ...] = ()


PROJECT = ("project_id",)
SOURCE = (*PROJECT, "source_system", "source_project_no")
PROJECT_TYPES = ("research", "production", "handoff")
RESTRICTED = frozenset({"owner_ref"})
SOURCE_STATE_EXTRAS = {("milestone", "RD"): {"待客户确认": None}}
TEMPLATES: dict[AssetCode, Template] = {
    "project": Template(
        "企业项目",
        (*PROJECT, "name", "project_type", "customer_code", "division_code", "region", "status"),
        PROJECT,
        ("name", "project_type", "region", "status"),
        state_field="status",
        states=("进行中", "已完成", "暂停", "已取消"),
    ),
    "source_project_mapping": Template(
        "源系统项目映射",
        (*SOURCE, "project_type", "verification_status", "verification_ref"),
        ("source_system", "source_project_no"),
        ("source_system", "source_project_no", "verification_status"),
        optional=("project_id", "project_type", "verification_ref"),
        state_field="verification_status",
        states=("verified", "pending", "conflict"),
        parents=("project",),
    ),
    "milestone": Template(
        "里程碑与交付",
        (
            *SOURCE,
            "milestone_no",
            "status",
            "first_commitment_date",
            "effective_due_date",
            "actual_completion_date",
            "cancellation_effective_date",
            "owner_ref",
        ),
        (*PROJECT, "milestone_no"),
        ("milestone_no", "effective_due_date", "actual_completion_date", "status"),
        optional=(
            "first_commitment_date",
            "effective_due_date",
            "actual_completion_date",
            "cancellation_effective_date",
            "owner_ref",
        ),
        state_field="status",
        states=("进行中", "已完成", "已取消", "未开始"),
        parents=("source_project_mapping",),
    ),
    "research_task": Template(
        "研发任务",
        (
            *SOURCE,
            "task_no",
            "status",
            "planned_start_date",
            "planned_completion_date",
            "actual_completion_date",
            "stage",
        ),
        (*PROJECT, "task_no"),
        ("task_no", "stage", "planned_completion_date", "status"),
        optional=("actual_completion_date",),
        state_field="status",
        states=("计划中", "进行中", "已完成", "搁置"),
        parents=("source_project_mapping",),
    ),
    "production_batch": Template(
        "生产批次",
        (
            *SOURCE,
            "batch_no",
            "status",
            "planned_completion_date",
            "actual_completion_date",
            "size",
        ),
        (*PROJECT, "batch_no"),
        ("batch_no", "planned_completion_date", "actual_completion_date", "status"),
        optional=("actual_completion_date",),
        state_field="status",
        states=("排产", "生产中", "完成", "作废"),
        parents=("source_project_mapping",),
    ),
    "quality_record": Template(
        "质量状态",
        (
            *SOURCE,
            "batch_no",
            "record_no",
            "status",
            "inspection_status",
            "deviation_status",
            "release_status",
            "record_system",
        ),
        (*PROJECT, "batch_no", "record_no"),
        ("batch_no", "record_no", "status", "record_system"),
        state_field="status",
        states=("待检", "检验中", "合格", "偏差处理中", "已放行"),
        parents=("source_project_mapping", "production_batch"),
    ),
    "delivery_history": Template(
        "交付变更历史",
        (
            *PROJECT,
            "milestone_no",
            "sequence_no",
            "event_type",
            "approved_on",
            "previous_due_date",
            "new_due_date",
            "cancellation_effective_date",
            "decision_ref",
        ),
        (*PROJECT, "milestone_no", "sequence_no"),
        ("milestone_no", "event_type", "approved_on", "new_due_date"),
        optional=("previous_due_date", "new_due_date", "cancellation_effective_date"),
        parents=("milestone",),
    ),
}

LABELS = {
    "name": "项目名称",
    "project_type": "项目类型",
    "region": "区域",
    "status": "状态",
    "milestone_no": "里程碑编号",
    "first_commitment_date": "首次承诺日",
    "effective_due_date": "有效到期日",
    "actual_completion_date": "实际完成日",
    "cancellation_effective_date": "取消生效日",
    "owner_ref": "负责人编号",
    "source_system": "源系统",
    "source_project_no": "源项目编号",
    "verification_status": "核实状态",
    "task_no": "任务编号",
    "stage": "研发阶段",
    "planned_completion_date": "计划完成日",
    "batch_no": "批次编号",
    "record_no": "质量记录编号",
    "record_system": "记录系统",
    "event_type": "变更类型",
    "approved_on": "批准日",
    "new_due_date": "新承诺日",
    "previous_due_date": "变更前到期日",
    "decision_ref": "批准依据",
    "project_id": "项目编号",
    "customer_code": "客户编号",
    "division_code": "事业部",
    "verification_ref": "核实依据",
    "planned_start_date": "计划开始日",
    "size": "批次规模",
    "inspection_status": "检验状态",
    "deviation_status": "偏差状态",
    "release_status": "放行状态",
    "sequence_no": "变更序号",
}
