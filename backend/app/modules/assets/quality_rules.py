from app.modules.assets.quality_checks import Link, Required, Rule, State, Unique, fields_for
from app.modules.assets.template_schema import SOURCE_STATE_EXTRAS, TEMPLATES, AssetCode

RULE_VERSION = "m03-b4-v1"
DICTIONARY_VERSION = "sim-source-status-v1"


def _rules(asset: AssetCode) -> dict[str, Rule]:
    template = TEMPLATES[asset]
    unique = (
        Unique(template.key[1:], ("project_id",))
        if template.key[0] == "project_id" and len(template.key) > 1
        else Unique(template.key)
    )
    rules: dict[str, Rule] = {"unique": unique}
    if template.state_field:
        system_field = (
            "record_system"
            if asset == "quality_record"
            else (
                "source_system"
                if "source_system" in template.fields and asset != "source_project_mapping"
                else None
            )
        )
        systems = (
            ("QMS",)
            if system_field == "record_system"
            else ("RD", "PROD")
            if system_field
            else ("",)
        )
        dictionaries = {
            system: dict(zip(template.states, template.states, strict=True)) for system in systems
        }
        for system, mapping in dictionaries.items():
            mapping.update(SOURCE_STATE_EXTRAS.get((asset, system), {}))
        rules["state"] = State(template.state_field, system_field, DICTIONARY_VERSION, dictionaries)
    if asset == "milestone":
        rules.update(
            required_planned=Required("first_commitment_date"),
            required_completed=Required("actual_completion_date", "status", ("已完成",)),
            unique_in_project=Unique(("milestone_no",), ("project_id",)),
        )
    if asset == "research_task":
        rules["required_stage"] = Required("stage")
    if "source_project_mapping" in template.parents:
        source_ids = ("source_system", "source_project_no")
        rules["source_link"] = Link(source_ids, "source_project_mapping", source_ids)
    if asset == "quality_record":
        rules["production_link"] = Link(("batch_no",), "production_batch", ("batch_no",))
    if asset == "delivery_history":
        rules["delivery_link"] = Link(("milestone_no",), "milestone", ("milestone_no",))
    for rule in rules.values():
        if set(fields_for(rule)) - set(template.fields):
            raise ValueError("质量规则引用了目录外字段")
        if isinstance(rule, Link) and set(rule.target_keys) - set(TEMPLATES[rule.asset].fields):
            raise ValueError("质量规则引用了目标目录外字段")
    return rules


RULES = {asset: _rules(asset) for asset in TEMPLATES}
