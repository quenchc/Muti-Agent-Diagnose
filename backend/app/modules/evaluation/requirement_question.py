"""Build the frozen question from the report's confirmed requirement version."""

from dataclasses import dataclass

from app.modules.reports.builder import (
    CATEGORY_LABELS,
    GRAIN_LABELS,
    OUTPUT_LABELS,
    QUALITY_OP_LABELS,
)

LABELS = ("目标", "范围", "必需条件", "预期输出")


@dataclass(frozen=True)
class RequirementQuestion:
    fields: dict[str, str]
    constraints: dict[str, list[str]]

    @property
    def text(self):
        return "\n".join(f"{label}：{self.fields[label]}" for label in LABELS)


def _text(values, labels=None):
    if isinstance(values, str):
        return values
    if isinstance(values, list):
        return "；".join(
            (labels or {}).get(value, value) for value in values if isinstance(value, str)
        )
    return ""


def _audience(row):
    return " · ".join(
        value
        for value in (
            row.get("audience"),
            row.get("scope"),
            GRAIN_LABELS.get(row.get("grain")),
            _text(row.get("project_codes")),
            _text(row.get("customer_codes")),
        )
        if isinstance(value, str) and value
    )


def _required(fields, batch_id):
    items = fields.get("items")
    text = (
        [
            row["text"]
            for row in items
            if isinstance(row, dict)
            and row.get("priority") == "required"
            and isinstance(row.get("text"), str)
        ]
        if isinstance(items, list)
        else []
    )
    audiences = fields.get("audiences")
    if isinstance(audiences, list):
        text.extend(
            _audience(row)
            for row in audiences
            if isinstance(row, dict) and row.get("priority") == "required"
        )
    quality = fields.get("quality")
    if isinstance(quality, dict):
        text.extend(
            [
                _text(quality.get("operations"), QUALITY_OP_LABELS),
                _text(quality.get("authoritative_system")),
                _text(quality.get("unknowns")),
                _text(quality.get("other")),
            ]
        )
    if fields.get("needs_quality_check"):
        text.append("执行数据质量检查")
    if fields.get("needs_delivery_rate"):
        text.append("统计准时交付率")
    if batch_id:
        text.append(f"绑定数据批次 {batch_id}")
    return "；".join(
        dict.fromkeys(
            part
            for part in [
                _text(fields.get("required_conditions")),
                *text,
            ]
            if part
        )
    )


def from_version(version):
    fields = version.fields if isinstance(version.fields, dict) else {}
    scope = _text(fields.get("scope_text")) or _text(fields.get("scope"))
    if not scope and version.project_codes:
        scope = f"仅限项目{'、'.join(version.project_codes)}"
    scope_parts = [scope]
    if customers := _text(fields.get("customer_codes")):
        scope_parts.append(f"客户范围 {customers}")
    if categories := _text(fields.get("data_categories"), CATEGORY_LABELS):
        scope_parts.append(f"数据范围 {categories}")
    period = fields.get("period")
    if isinstance(period, dict):
        if value := _text(period.get("value")):
            scope_parts.append(f"统计期间 {value}")
        elif period.get("start") or period.get("end"):
            scope_parts.append(f"统计期间 {period.get('start') or ''} 至 {period.get('end') or ''}")
    confirmed_scope = []
    if version.project_codes:
        confirmed_scope.append(f"仅限项目{'、'.join(version.project_codes)}")
    if fields.get("across_projects") is False:
        confirmed_scope.append("仅限单项目，不做跨项目汇总")
    elif fields.get("across_projects") is True:
        confirmed_scope.append("需要在已确认项目范围内跨项目汇总")
    if exclusions := _text(fields.get("fit_exclusions")):
        confirmed_scope.append(f"适配评估排除 {exclusions}")
    required_sources = [
        f"「{row['text']}」须由至少两份独立来源核实"
        for row in (fields.get("items") or [])
        if isinstance(row, dict)
        and row.get("priority") == "required"
        and row.get("min_sources") == 2
        and row.get("text")
    ]
    return RequirementQuestion(
        fields=dict(
            zip(
                LABELS,
                (
                    _text(fields.get("goal")),
                    "；".join(filter(None, scope_parts)),
                    _required(fields, getattr(version, "data_batch_id", None)),
                    _text(fields.get("expected_output_text"))
                    or _text(fields.get("expected_outputs"), OUTPUT_LABELS),
                ),
                strict=True,
            )
        ),
        constraints={"范围": confirmed_scope, "必需条件": required_sources},
    )
