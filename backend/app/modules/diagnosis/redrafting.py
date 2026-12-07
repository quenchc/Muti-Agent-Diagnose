from pydantic import ValidationError
from sqlalchemy import func, or_, select, update

from app.modules.diagnosis import service, versioning
from app.modules.diagnosis.models import Intake
from app.modules.identity.errors import IdentityError, invalid_input, not_found
from app.modules.resources import access
from app.modules.resources.models import (
    ReportVersion,
    Requirement,
    RequirementVersion,
    ReviewTask,
    VersionShare,
)

DIMENSIONS = {
    "audience": "查看人群",
    "project_codes": "项目范围",
    "customer_codes": "客户范围",
    "scope": "范围说明",
    "grain": "数据粒度",
    "priority": "优先级",
}
FINDING_LABELS = {
    "authorization_verified": "授权依据已核实",
    "authorization_missing": "缺少授权依据",
}


def report_versions(session, actor_id):
    shared_ids = select(VersionShare.report_version_id).where(
        VersionShare.recipient_id == actor_id,
        VersionShare.revoked_at.is_(None),
        VersionShare.report_version_id.is_not(None),
    )
    rows = session.execute(
        select(ReportVersion, RequirementVersion, Requirement.owner_id)
        .join(RequirementVersion, RequirementVersion.id == ReportVersion.requirement_version_id)
        .join(Requirement, Requirement.id == RequirementVersion.requirement_id)
        .where(or_(Requirement.owner_id == actor_id, ReportVersion.id.in_(shared_ids)))
        .order_by(ReportVersion.created_at.desc(), ReportVersion.id)
        .limit(100)
    ).all()
    report_ids = {report.report_id for report, _, _ in rows}
    latest_by_report = {}
    if report_ids:
        latest_by_report = dict(
            session.execute(
                select(ReportVersion.report_id, func.max(ReportVersion.version_no))
                .where(ReportVersion.report_id.in_(report_ids))
                .group_by(ReportVersion.report_id)
            ).all()
        )
    version_ids = [report.id for report, _, _ in rows]
    reviews_by_version = {}
    if version_ids:
        reviews_by_version = {
            rt.report_version_id: rt.status
            for rt in session.scalars(
                select(ReviewTask).where(ReviewTask.report_version_id.in_(version_ids))
            )
        }
    results = []
    for report, version, owner_id in rows:
        try:
            scope = access.scope_for(session, report)
        except IdentityError as error:
            if error.status != 404:
                raise
            continue
        if not access._base_read_allowed(session, actor_id, scope):
            continue
        latest_no = latest_by_report.get(report.report_id, report.version_no)
        results.append(
            {
                "report_id": report.report_id,
                "version_no": report.version_no,
                "latest_version_no": latest_no,
                "is_latest_version": report.version_no == latest_no,
                "requirement_version_no": version.version_no,
                "diagnosis_status": report.diagnosis_status,
                "review_status": reviews_by_version.get(report.id, "not_triggered"),
                "shared": owner_id != actor_id,
                "created_at": report.created_at,
                "goal": version.fields.get("goal")
                if isinstance(version.fields.get("goal"), str)
                else "",
            }
        )
    return results


def _report_scope(session, actor_id, report_id, version_no):
    scope = access.find_version(session, "reports", report_id, version_no)
    report = access.require_read(session, actor_id, scope)
    version = session.get(RequirementVersion, report.requirement_version_id)
    if version is None:
        raise not_found()
    return scope, report, version


def _findings(report):
    rows = report.sections.get("audience_findings", [])
    if not isinstance(rows, list):
        return {}
    findings = {}
    duplicate = set()
    for finding in rows:
        if not isinstance(finding, dict) or not isinstance(finding.get("row_id"), str):
            continue
        key = finding["row_id"]
        if key in findings:
            duplicate.add(key)
        findings[key] = finding
    return {key: value for key, value in findings.items() if key not in duplicate}


def _audience_rows(version):
    try:
        return {str(row.id): row for row in versioning.card_for(version).audiences}
    except ValidationError:
        return {}


def _covers(summary, detail):
    return (
        summary.grain == "summary"
        and detail.grain in {"project_detail", "record_detail"}
        and detail.priority == "negotiable"
        and summary.audience == detail.audience
        and bool(detail.project_codes or detail.customer_codes)
        and set(detail.project_codes) <= set(summary.project_codes)
        and set(detail.customer_codes) <= set(summary.customer_codes)
    )


def _pair(rows, findings, key):
    detail, finding = rows.get(key), findings.get(key, {})
    summary_id = finding.get("summary_row_id")
    if (
        not detail
        or not isinstance(summary_id, str)
        or finding.get("status") != "authorization_missing"
    ):
        return None
    summary = rows.get(summary_id)
    if (
        summary
        and findings.get(summary_id, {}).get("status") == "authorization_verified"
        and _covers(summary, detail)
    ):
        return detail, summary
    return None


def read_report_rows(session, actor_id, report_id, version_no):
    scope, report, version = _report_scope(session, actor_id, report_id, version_no)
    allowed = scope.owner_id == actor_id and access.project_access(
        session, actor_id, scope.projects, write=True
    )
    rows, findings = _audience_rows(version), _findings(report)
    summary = report.sections.get("summary")
    lookup = report.sections.get("targeted_lookup")
    lookup_sources = {}
    if lookup is not None:
        from app.modules.diagnosis.fit_sources import lookup_clause_links
        from app.modules.diagnosis.lookup import LookupReport

        lookup_sources = lookup_clause_links(
            session, actor_id, LookupReport.model_validate(lookup), scope.projects
        )
    from app.modules.governance.impact import report_basis_impacts

    basis_impacts = report_basis_impacts(session, report.id)
    return {
        **{
            key: report.sections[key]
            for key in ("solution_fit", "targeted_lookup", "governance", "source_resolutions")
            if key in report.sections
        },
        **({"lookup_sources": lookup_sources} if lookup is not None else {}),
        "basis_impacts": basis_impacts,
        "report_id": report.report_id,
        "version_no": report.version_no,
        "requirement_version_no": version.version_no,
        "summary": summary if isinstance(summary, str) else None,
        "rows": [
            {
                "row": row,
                "finding": FINDING_LABELS.get(status) if isinstance(status, str) else None,
                "can_redraft": allowed and _pair(rows, findings, key) is not None,
            }
            for key, row in rows.items()
            for status in [findings.get(key, {}).get("status")]
        ],
    }


def _changed(before, after):
    changed = []
    for key, label in DIMENSIONS.items():
        old, new = getattr(before, key), getattr(after, key)
        if isinstance(old, list):
            old, new = set(old), set(new)
        if old != new:
            changed.append(label)
    return changed


def _corresponding(row, candidates, label):
    same_id = next((item for item in candidates if item.id == row.id), None)
    if same_id and (changed := _changed(row, same_id)):
        return None, [f"{label}的{'、'.join(changed)}已变更"]
    matches = [item for item in candidates if not _changed(row, item)]
    if len(matches) != 1:
        return None, [f"无法唯一对应{label}。该行可能已删除、拆分或合并"]
    return matches[0], []


def _compare(pair, candidates):
    detail, detail_errors = _corresponding(pair[0], candidates, "目标明细行")
    summary, summary_errors = _corresponding(pair[1], candidates, "关联汇总行")
    return (detail, summary), detail_errors + summary_errors


def _plan(session, actor_id, report, original, latest, draft, original_pair):
    latest_pair, reasons = _compare(original_pair, list(_audience_rows(latest).values()))
    card, _, conflicts, documents = service._snapshot(session, draft)
    proposal = (None, None)
    if reasons:
        reasons = [f"最新版 V{latest.version_no}：{reason}" for reason in reasons]
    elif len(documents) != len(draft.attachment_ids):
        reasons = ["草稿附件权限已变化，请重新确认附件及受影响的字段"]
    elif "audiences" in conflicts:
        reasons = ["草稿中的查看人群行存在待澄清的修改"]
    else:
        proposal, reasons = _compare(latest_pair, card.audiences)
        reasons = [f"当前草稿：{reason}" for reason in reasons]
    return {
        "status": "conflict" if reasons else "proposed",
        "reasons": reasons,
        "report_version_no": report.version_no,
        "report_requirement_version": original.version_no,
        "latest_requirement_version": latest.version_no,
        "draft": service.detail(session, actor_id, draft),
        "removed": None if reasons else proposal[0],
        "retained_summary": None if reasons else proposal[1],
    }


def follow_up(session, actor_id, intake_id):
    previous = service.own_intake(session, actor_id, intake_id)
    task = service._task_for(session, previous)
    if task is None:
        raise invalid_input("请从已确认需求版本起草新版")
    task_data = service.task_view(session, actor_id, task)
    versioning.owned_requirement(session, actor_id, task_data["requirement_id"], write=True)
    latest = versioning.latest_version(session, actor_id, task_data["requirement_id"], write=True)
    return service.detail(session, actor_id, versioning.follow_up_draft(session, actor_id, latest))


def report_preview(session, actor_id, report_id, version_no, row_id, application=None):
    scope, report, original = _report_scope(session, actor_id, report_id, version_no)
    if scope.owner_id != actor_id or not access.project_access(
        session, actor_id, scope.projects, write=True
    ):
        raise not_found()
    pair = _pair(_audience_rows(original), _findings(report), str(row_id))
    if pair is None:
        raise not_found()
    versioning.owned_requirement(session, actor_id, original.requirement_id, write=True)
    latest = versioning.latest_version(session, actor_id, original.requirement_id, write=True)
    draft = versioning.follow_up_draft(session, actor_id, latest)
    plan = _plan(session, actor_id, report, original, latest, draft, pair)
    if application is None or plan["status"] != "proposed":
        return plan
    if application.intake_id != draft.id or application.revision != draft.revision:
        return _refreshed(plan)
    removed = plan["removed"]
    remaining = [row for row in draft.card["audiences"] if row["id"] != str(removed.id)]
    written = session.scalar(
        update(Intake)
        .where(Intake.id == draft.id, Intake.revision == application.revision)
        .values(card=draft.card | {"audiences": remaining}, revision=Intake.revision + 1)
        .returning(Intake.id)
        .execution_options(synchronize_session=False)
    )
    session.refresh(draft)
    if written is None:
        return _refreshed(_plan(session, actor_id, report, original, latest, draft, pair))
    return plan | {"status": "applied", "draft": service.detail(session, actor_id, draft)}


def _refreshed(plan):
    if plan["status"] == "proposed":
        return plan | {"status": "refreshed", "reasons": ["草稿已更新，请核对差异后再次应用"]}
    return plan
