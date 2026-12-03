import json

import pytest
from test_knowledge import knowledge_workbench as source_workbench  # noqa: F401
from test_knowledge import (
    resource_workbench,  # noqa: F401
)
from test_knowledge_retrieval import _published
from test_resources import API


def test_development_and_acceptance_distributions_match_t03(tmp_path):
    from tools.m04_b4_eval import generate, validate

    generate(tmp_path)
    result = validate(tmp_path)
    assert result["development"] == {
        "total": 120,
        "zh": 80,
        "en": 40,
        "cross_language": 40,
        "normal": 72,
        "no_result": 16,
        "conflict": 16,
        "insufficient": 16,
        "approved": 0,
    }
    assert result["acceptance"] == {
        "total": 60,
        "zh": 40,
        "en": 20,
        "cross_language": 20,
        "normal": 36,
        "no_result": 8,
        "conflict": 8,
        "insufficient": 8,
        "approved": 0,
    }

    from tools.m04_b4_eval import freeze, record_review

    cases_path = tmp_path / "development" / "cases.json"
    cases = json.loads(cases_path.read_text(encoding="utf-8"))
    case = next(
        entry
        for entry in cases
        if entry["question_language"] == "zh" and not entry["cross_language"]
    )
    record_review(tmp_path, case["id"], "fixture-reviewer", "approve", "Verified test fixture")
    assert validate(tmp_path)["development"]["approved"] == 1
    bundle = tmp_path / "frozen.json"
    with pytest.raises(ValueError, match="Every case"):
        freeze(tmp_path, "development", bundle)
    assert not bundle.exists()
    case["question"] += " CXO-ASSET-001"
    cases_path.write_text(json.dumps(cases, ensure_ascii=False), encoding="utf-8")
    assert validate(tmp_path)["development"]["approved"] == 0
    case["cross_language"] = True
    cases_path.write_text(json.dumps(cases, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(ValueError, match="Cross-language"):
        validate(tmp_path)


def test_default_authorities_select_per_fact_and_keep_restricted_sources_out(
    source_workbench,  # noqa: F811
):
    from app.database import session_scope
    from app.modules.identity import admin
    from app.modules.knowledge.queue import process_next

    actors, ids, _ = source_workbench
    editor, reader = actors["operator"], actors["member"]
    with session_scope() as session:
        admin.set_grant(
            session, None, ids["operator"], "project", "prod1", True, "contribute", "test"
        )

    def statement(project, name, topic, kind, value, **fields):
        version, rows, _ = _published(
            editor, name + ".md", value, process_next, project_code=project
        )
        response = editor.post(
            f"{API}/admin/knowledge/versions/{version['id']}/source-statements",
            json={
                "region_id": rows[0]["id"],
                "topic": topic,
                "fact_key": "dashboard",
                "source_kind": kind,
                "value": value,
                "quote": value,
                "valid_from": "2026-01-01",
                **fields,
            },
        )
        assert response.status_code == 201, response.text
        return response.json()

    capability = statement(
        "rd1",
        "approved-capability",
        "capability",
        "capability",
        "已审核的说明支持展示研发汇总进度。",
        reviewed=True,
    )
    statement(
        "rd1",
        "new-history",
        "capability",
        "historical_report",
        "新报告认为不支持。",
        valid_from="2026-11-01",
    )
    statement(
        "rd1",
        "expired-capability",
        "capability",
        "capability",
        "已失效的能力说明。",
        valid_until="2026-11-30",
        reviewed=True,
    )
    statement("rd1", "catalog", "field", "catalog", "里程碑字段的维护人是研发数据组。")
    statement("rd1", "policy", "access", "policy", "只有经批准帐号可以读取客户明细。")
    statement("prod1", "restricted-data", "access", "policy", "生产项目的受限客户数据。")
    response = reader.post(
        f"{API}/knowledge/sources/resolve",
        json={
            "as_of": "2026-12-03",
            "facts": [
                {"topic": topic, "project_code": "rd1", "fact_key": "dashboard"}
                for topic in ("capability", "field", "access")
            ]
            + [{"topic": "access", "project_code": "prod1", "fact_key": "dashboard"}],
        },
    )
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["incomplete_scope"] and "生产" not in str(result) and "prod1" not in str(result)
    assert [row["state"] for row in result["decisions"]] == ["confirmed"] * 3
    assert result["decisions"][0]["adopted"][0]["id"] == capability["id"]
    assert (
        reader.get(result["decisions"][2]["adopted"][0]["citation"]["read_url"]).status_code == 200
    )
    statement("rd1", "conflict-policy", "access", "policy", "客户明细无需审批。")
    conflict = reader.post(
        f"{API}/knowledge/sources/resolve",
        json={
            "as_of": "2026-12-03",
            "facts": [
                {"topic": "access", "project_code": "rd1", "fact_key": "dashboard"},
            ],
        },
    ).json()["decisions"][0]
    assert (
        conflict["state"] == "conflict" and conflict["requires_review"] and not conflict["adopted"]
    )
    assert "权限规则负责人" in conflict["verification_target"]
    authorized = next(item for item in conflict["considered"] if "经批准" in item["value"])
    contradictory = next(item for item in conflict["considered"] if "无需审批" in item["value"])
    amended = statement(
        "rd1",
        "replacement-policy",
        "access",
        "policy",
        authorized["value"],
        valid_from="2026-12-01",
        replaces=contradictory["id"],
    )
    resolved = reader.post(
        f"{API}/knowledge/sources/resolve",
        json={
            "as_of": "2026-12-03",
            "facts": [
                {"topic": "access", "project_code": "rd1", "fact_key": "dashboard"},
            ],
        },
    ).json()["decisions"][0]
    assert resolved["state"] == "confirmed"
    assert {item["id"] for item in resolved["adopted"]} == {amended["id"], authorized["id"]}
    assert (
        next(item for item in resolved["considered"] if item["id"] == contradictory["id"])[
            "replaced_by"
        ]
        == amended["id"]
    )


def test_conflicting_rules_need_explicit_replacement_and_a_current_trial(
    source_workbench,  # noqa: F811
):
    from app.database import session_scope
    from app.modules.identity import admin

    actors, ids, _ = source_workbench
    editor = actors["operator"]
    with session_scope() as session:
        admin.set_grant(
            session, None, ids["operator"], "permission", "publish_source_rules", True, None, "test"
        )
    base = f"{API}/admin/knowledge/source-rules"
    body = {
        "topic": "access",
        "project_codes": ["rd1"],
        "valid_from": "2026-01-01",
        "priority": 10,
        "reason": "验收来源规则",
    }
    example = {
        "project_code": "rd1",
        "fact_key": "dashboard",
        "topic": "access",
        "as_of": "2026-12-03",
    }

    def draft(order, **extra):
        response = editor.post(base, json=body | {"order": order} | extra)
        assert response.status_code == 201, response.text
        return response.json()

    def trial(row):
        response = editor.post(
            f"{base}/{row['id']}/trial", json={"revision": row["revision"], "samples": [example]}
        )
        assert response.status_code == 200, response.text
        return response.json()

    def publish(row):
        return editor.post(f"{base}/{row['id']}/publish", json={"revision": row["revision"]})

    first = draft(["policy", "catalog"])
    assert publish(first).status_code == 409
    assert publish(trial(first)).status_code == 200
    reverse = draft(["catalog", "policy"])
    tested = trial(reverse)
    assert tested["trial"]["conflicts"][0]["rule_id"] == first["id"]
    assert publish(tested).status_code == 409
    replacement = draft(["catalog", "policy"], replaces=first["id"])
    preview = trial(replacement)
    intervening = draft(["policy", "catalog"], priority=1)
    assert publish(trial(intervening)).status_code == 200
    assert publish(preview).status_code == 409
    assert publish(trial(preview)).status_code == 200
