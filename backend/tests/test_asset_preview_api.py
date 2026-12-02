from collections import Counter

import pytest
from sqlalchemy import event, text
from test_asset_templates import MILESTONE, milestone, write_csv
from test_resources import workbench  # noqa: F401

from app.database import get_engine, session_scope
from app.modules.identity import admin
from app.modules.identity.models import Account

LIST = "/api/v1/assets"
PREVIEW = f"{LIST}/milestone/preview"
PROJECT_COLUMNS = (
    "project_id",
    "name",
    "project_type",
    "customer_code",
    "division_code",
    "region",
    "status",
)
MAP_COLUMNS = (
    "project_id",
    "source_system",
    "source_project_no",
    "project_type",
    "verification_status",
    "verification_ref",
)


def prepare_templates(root):
    write_csv(
        root / "project.csv",
        PROJECT_COLUMNS,
        [
            ("RD1", "研发项目", "research", "C01", "BU1", "CN", "进行中"),
            ("prod1", "生产项目", "production", "C01", "BU2", "CN", "进行中"),
        ],
    )
    write_csv(
        root / "mapping.csv",
        MAP_COLUMNS,
        [
            ("RD1", "RD", "RD-0001", "research", "verified", "verification-1"),
            ("prod1", "PROD", "PROD-0002", "production", "verified", "verification-2"),
        ],
    )
    values = [
        milestone(f"M{index:02}", state)
        for index, state in enumerate(
            ["进行中"] * 4 + ["已完成"] * 4 + ["已取消"] * 4,
            start=1,
        )
    ]
    write_csv(root / "milestone.csv", MILESTONE, reversed(values))
    return values


def test_preview_page_and_tool_agree_across_state_sampling_and_field_grants(workbench):  # noqa: F811
    from app.modules.assets.delivery_models import DeliveryPublication
    from app.modules.assets.delivery_store import publish_delivery_batch
    from app.modules.assets.preview import (
        PreviewConfig,
        PreviewRequest,
        asset_preview_tool,
        save_preview_config,
    )
    from app.modules.assets.template_store import ImportManifest, import_templates

    actors, people, root = workbench
    values = prepare_templates(root)
    manifest = ImportManifest(
        version="sample-v1",
        project_codes=["RD1", "prod1"],
        files={
            "project": "project.csv",
            "source_project_mapping": "mapping.csv",
            "milestone": "milestone.csv",
        },
    )
    request = PreviewRequest(project_code="rd1", version="sample-v1")
    query = request.model_dump()
    chosen = ["milestone_no", "effective_due_date", "actual_completion_date", "status"]
    config = PreviewConfig(
        columns=chosen, state_field="status", state_order=["进行中", "已完成", "已取消"]
    )

    with session_scope() as session:
        assert import_templates(session, manifest, root)["milestone"] == 12
        assert (
            session.scalar(
                text(
                    "SELECT data ->> 'project_id' FROM asset_template_row "
                    "WHERE asset_code = 'project' AND project_code = 'rd1'"
                )
            )
            == "RD1"
        )
        source = (
            session.execute(
                text(
                    "SELECT data FROM asset_template_row WHERE asset_code = 'milestone' "
                    "AND version = 'sample-v1' AND project_code = 'rd1' ORDER BY row_no"
                )
            )
            .scalars()
            .all()
        )
        deliveries = []
        for item in source:
            history = (
                [
                    {
                        "sequence_no": 1,
                        "event_type": "cancel",
                        "approved_on": "2026-11-17",
                        "cancellation_effective_date": item["cancellation_effective_date"],
                        "decision_ref": "source approval",
                    }
                ]
                if item["status"] == "已取消"
                else []
            )
            fields = ("milestone_no", "first_commitment_date", "actual_completion_date", "status")
            deliveries.append({**{field: item[field] for field in fields}, "history": history})
        publish_delivery_batch(
            session,
            DeliveryPublication.model_validate(
                {
                    "batch_id": "preview-stats",
                    "asset_version": manifest.version,
                    "snapshot_date": "2026-11-30",
                    "records_by_project": {"rd1": deliveries},
                    "scope": {
                        "rd1": {
                            "coverage": [
                                {
                                    "period": {"start": "2026-11-01", "end": "2026-11-30"},
                                    "source_as_of": "2026-11-30",
                                    "status": "verified",
                                    "source_ref": "sample-v1",
                                    "verified_by": "test",
                                }
                            ]
                        }
                    },
                }
            ),
        )
        operator = session.get(Account, people["operator"])
        field = admin.create_field(
            session, operator, "rd1", "actual_completion_date", "实际完成日", "restricted", "test"
        )
        admin.set_grant(session, None, people["owner"], "field", str(field.id), True, None, "test")
        save_preview_config(session, "milestone", config)
    stats_path = f"{LIST}/milestone/stats/on_time_delivery"
    stats_query = {
        "batch_id": "preview-stats",
        "project_codes": ["rd1"],
        "period": {"kind": "month", "year": 2026, "month": 11},
    }
    stats = actors["owner"].post(stats_path, json=stats_query).json()
    total = stats["projects"]["rd1"]["full_period"]
    assert (total["due"], total["on_time"], total["cancelled_before_due"]) == (8, 4, 4)
    assert actors["owner"].get(LIST, params={"project_code": "rd1"}).status_code == 200
    response = actors["owner"].get(PREVIEW, params=query)
    assert response.status_code == 200, response.text
    page = response.json()
    assert [column["code"] for column in page["columns"]] == chosen
    records = [row["values"] for row in page["rows"]]
    assert Counter(row["status"] for row in records) == {"进行中": 4, "已完成": 3, "已取消": 3}
    with session_scope() as session:
        assert asset_preview_tool(session, people["owner"], "milestone", request) == page
        four = asset_preview_tool(session, people["owner"], "milestone", request, sample_limit=4)
    assert [row["values"]["milestone_no"] for row in four["rows"]] == ["M01", "M05", "M09", "M02"]
    assert actors["owner"].get(PREVIEW, params=query).json() == page
    assert actors["owner"].get(PREVIEW, params={**query, "columns": "owner_ref"}).status_code == 422
    assert actors["member"].get(PREVIEW, params=query).json()["rows"][1]["values"] == {
        "milestone_no": "M05",
        "effective_due_date": "2026-11-20",
        "status": "已完成",
    }
    for actor in ("outsider", "operator"):
        assert actors[actor].get(PREVIEW, params=query).status_code == 404
    empty = actors["outsider"].get(PREVIEW, params={**query, "project_code": "prod1"}).json()
    assert empty["rows"] == []

    write_csv(root / "milestone.csv", MILESTONE, values[:6] + values[-1:])
    small = ImportManifest(
        version="sample-v2",
        project_codes=["rd1"],
        files={"milestone": "milestone.csv"},
        references={"source_project_mapping": "sample-v1"},
    )
    with session_scope() as session:
        assert import_templates(session, small, root)["milestone"] == 7
    result = actors["owner"].get(PREVIEW, params={**query, "version": "sample-v2"}).json()
    assert result["sampling"] == "round_robin"
    assert len({row["row_ref"] for row in result["rows"]}) == 7
    assert [row["values"]["milestone_no"] for row in result["rows"]] == [
        "M01",
        "M05",
        "M12",
        "M02",
        "M06",
        "M03",
        "M04",
    ]

    with session_scope() as session:
        operator = session.get(Account, people["operator"])
        admin.create_field(session, operator, "rd1", "status", "状态", "restricted", "test")
        save_preview_config(
            session,
            "milestone",
            PreviewConfig(
                columns=[*chosen, "owner_ref"],
                state_field="status",
                state_order=config.state_order,
            ),
        )
        assert (
            session.scalar(
                text("SELECT count(*) FROM asset_template_row WHERE asset_code = 'milestone'")
            )
            == 19
        )
        no_status = asset_preview_tool(
            session, people["owner"], "milestone", request, sample_limit=4
        )
    assert no_status["sampling"] == "stable_id"
    assert [row["values"]["milestone_no"] for row in no_status["rows"]] == [
        "M01",
        "M02",
        "M03",
        "M04",
    ]
    assert {column["code"] for column in no_status["columns"]} == set(chosen) - {"status"}
    assert all(
        "owner_ref" not in row["values"] and "status" not in row["values"]
        for row in no_status["rows"]
    )

    assert actors["owner"].post(stats_path, json=stats_query).json() == stats
    assert len(actors["owner"].get(PREVIEW, params=query).json()["rows"]) == 10

    engine = get_engine()
    revised = False

    def restrict_during_preview(conn, cursor, statement, parameters, context, executemany):
        nonlocal revised
        if not revised and "asset_template_row" in statement and "SELECT" in statement:
            revised = True
            with session_scope(engine) as writer:
                operator = writer.get(Account, people["operator"])
                admin.create_field(
                    writer,
                    operator,
                    "rd1",
                    "effective_due_date",
                    "有效到期日",
                    "restricted",
                    "test",
                )

    event.listen(engine, "before_cursor_execute", restrict_during_preview)
    try:
        with session_scope(engine) as reader:
            output = asset_preview_tool(reader, people["owner"], "milestone", request)
        assert revised and "effective_due_date" not in output["rows"][0]["values"]
    finally:
        event.remove(engine, "before_cursor_execute", restrict_during_preview)
    assert actors["owner"].get(PREVIEW, params=query).json() == output


def test_import_rejects_cross_project_relationship_and_preserves_registered_version(workbench):  # noqa: F811
    from app.modules.assets.template_store import ImportManifest, import_templates
    from app.modules.assets.templates import TemplateError

    _, _, root = workbench
    prepare_templates(root)
    manifest = ImportManifest(
        version="assets-1",
        project_codes=["rd1", "prod1"],
        files={
            "project": "project.csv",
            "source_project_mapping": "mapping.csv",
            "milestone": "milestone.csv",
        },
    )
    with session_scope() as session:
        first = import_templates(session, manifest, root)
        assert import_templates(session, manifest, root) == first
    write_csv(
        root / "milestone.csv", MILESTONE, [milestone("bad", system="PROD", source="PROD-0002")]
    )
    with (
        pytest.raises(TemplateError, match="里程碑|milestone.*核实映射"),
        session_scope() as session,
    ):
        import_templates(session, manifest.model_copy(update={"version": "bad-boundary"}), root)
    write_csv(root / "milestone.csv", MILESTONE, [milestone("added")])
    write_csv(
        root / "history.csv",
        (
            "project_id",
            "milestone_no",
            "sequence_no",
            "event_type",
            "approved_on",
            "previous_due_date",
            "new_due_date",
            "cancellation_effective_date",
            "decision_ref",
        ),
        [("rd1", "added", 1, "reschedule", "2026-11-10", "2026-11-20", "2026-11-21", None, "test")],
    )
    with session_scope() as session:
        failed = manifest.model_copy(
            update={"files": {**manifest.files, "delivery_history": "history.csv"}}
        )
        with pytest.raises(TemplateError, match="版本.*不同"):
            import_templates(session, failed, root)
        admin.create_project(session, None, "still-active", "仍可提交", "test")
    with session_scope() as session:
        assert session.scalar(text("SELECT count(*) FROM asset_template_version")) == 3
        assert (
            session.scalar(text("SELECT code FROM project WHERE code = 'still-active'"))
            == "still-active"
        )
        assert (
            session.scalar(
                text("SELECT count(*) FROM asset_template_row WHERE asset_code = 'milestone'")
            )
            == 12
        )


def test_related_versions_reject_incoherent_transitive_source_pins(workbench):  # noqa: F811
    from app.modules.assets.template_store import ImportManifest, import_templates
    from app.modules.assets.templates import TemplateError

    _, _, root = workbench
    prepare_templates(root)
    write_csv(
        root / "production.csv",
        (
            "project_id",
            "source_system",
            "source_project_no",
            "batch_no",
            "status",
            "planned_completion_date",
            "actual_completion_date",
            "size",
        ),
        [("prod1", "PROD", "PROD-0002", "B01", "排产", "2026-11-20", None, 25)],
    )
    with session_scope() as session:
        import_templates(
            session,
            ImportManifest(
                version="batch-v1",
                project_codes=["rd1", "prod1"],
                files={
                    "project": "project.csv",
                    "source_project_mapping": "mapping.csv",
                    "production_batch": "production.csv",
                },
            ),
            root,
        )
    write_csv(
        root / "mapping.csv",
        MAP_COLUMNS,
        [
            ("prod1", "PROD", "PROD-0003", "production", "verified", "new-evidence"),
        ],
    )
    with session_scope() as session:
        import_templates(
            session,
            ImportManifest(
                version="mapping-v2",
                project_codes=["prod1"],
                files={"source_project_mapping": "mapping.csv"},
                references={"project": "batch-v1"},
            ),
            root,
        )
    quality_columns = (
        "project_id",
        "source_system",
        "source_project_no",
        "batch_no",
        "record_no",
        "status",
        "inspection_status",
        "deviation_status",
        "release_status",
        "record_system",
    )
    template = ImportManifest(
        version="quality-v1",
        project_codes=["prod1"],
        files={"quality_record": "quality.csv"},
        references={"source_project_mapping": "mapping-v2", "production_batch": "batch-v1"},
    )
    write_csv(
        root / "quality.csv",
        quality_columns,
        [
            (
                "prod1",
                "PROD",
                "PROD-0003",
                "B01",
                "Q01",
                "待检",
                "待检",
                "无未结偏差",
                "未放行",
                "QMS",
            ),
        ],
    )
    with pytest.raises(TemplateError, match="配套版本冲突"), session_scope() as session:
        import_templates(session, template, root)
    write_csv(
        root / "quality.csv",
        quality_columns,
        [
            (
                "prod1",
                "PROD",
                "PROD-0002",
                "B01",
                "Q01",
                "待检",
                "待检",
                "无未结偏差",
                "未放行",
                "QMS",
            ),
        ],
    )
    with session_scope() as session:
        expected = template.model_copy(update={"references": {"production_batch": "batch-v1"}})
        assert import_templates(session, expected, root) == {"quality_record": 1}
