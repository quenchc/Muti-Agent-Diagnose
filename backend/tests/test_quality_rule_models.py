import pytest


def test_typed_rule_payload_rejects_executable_input_and_parameter_overflow():
    from pydantic import TypeAdapter, ValidationError

    from app.modules.assets.quality_admin_models import RuleConfig, compile_rule

    parser = TypeAdapter(RuleConfig)
    with pytest.raises(ValidationError):
        parser.validate_python({"kind": "required", "field": "status", "sql": "select 1"})
    with pytest.raises(ValidationError):
        parser.validate_python({"kind": "unique", "keys": ["a"] * 5})
    with pytest.raises(ValueError, match="状态字段"):
        compile_rule(
            "milestone",
            parser.validate_python(
                {
                    "kind": "required",
                    "field": "actual_completion_date",
                    "condition_field": "owner_ref",
                    "condition_values": ["已完成"],
                }
            ),
        )


def test_trial_outcomes_include_rows_that_exit_scope():
    from app.modules.assets.quality_checks import QualityRow, Required, evaluate

    data = [QualityRow("r", "p1", 1, 2, {"state": "open", "actual": None})]
    old, new = {}, {}
    assert evaluate(Required("actual"), data, outcomes=old)["abnormal"] == 1
    assert evaluate(Required("actual", "state", ("closed",)), data, outcomes=new)["applicable"] == 0
    assert old == {"r": "abnormal"} and new == {"r": "not_applicable"}
