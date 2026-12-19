import hashlib
import os
import re
from decimal import Decimal
from uuid import UUID, uuid4

from pydantic import ValidationError
from sqlalchemy import func, select, text

from app.modules.assets import batch_store
from app.modules.diagnosis import attachments, extraction, progress, versioning
from app.modules.diagnosis.agent_contracts import CONFIG_KEY, REVISION_GRAPH, new_profile
from app.modules.diagnosis.models import DiagnosisTask, Intake
from app.modules.diagnosis.schemas import Audience, Card, Item
from app.modules.identity.errors import IdentityError, invalid_input, not_found
from app.modules.qa.models import Question
from app.modules.qa.service import owned_session
from app.modules.resources import access
from app.modules.resources import service as resources
from app.modules.resources.models import RequirementVersion

UNKNOWN = {"", "未知", "待确认", "不清楚", "未确定", "unknown"}
LABELS = {
    "goal": "问题与目标",
    "audience_context": "使用者与业务场景",
    "project_codes": "项目范围",
    "across_projects": "是否跨项目",
    "data_categories": "数据类别",
    "expected_outputs": "预期诊断输出",
    "audiences": "查看人群行",
    "items": "需求项及优先级",
    "quality": "质量数据用途与权威记录系统",
    "customer_codes": "客户范围",
    "period": "统计期间",
    "batch_id": "数据批次",
}


def _known(text):
    return text.strip().lower() not in UNKNOWN


def _card(payload):
    try:
        return Card.model_validate(payload)
    except ValidationError:
        raise invalid_input("请检查需求卡字段、枚举及行内容") from None


def own_intake(session, actor_id, intake_id, *, write=False):
    intake = session.get(Intake, intake_id, with_for_update=write, populate_existing=write)
    if intake is None or intake.owner_id != actor_id:
        raise not_found()
    task = _task_for(session, intake)
    submitted_version = (
        task.requirement_version_id if task else _hidden_requirement(session, intake)
    )
    if version_id := submitted_version or intake.base_version_id:
        version = session.get(RequirementVersion, version_id)
        versioning.require_version(
            session, actor_id, version, write=write and not submitted_version
        )
    return intake


def _task_for(session, intake):
    return session.scalar(select(DiagnosisTask).where(DiagnosisTask.intake_id == intake.id))


def _hidden_requirement(session, intake):
    return session.scalar(
        text("""
            SELECT requirement_version_id FROM diagnosis_task
            WHERE intake_id = :intake_id AND cleanup_marked_at IS NOT NULL
            UNION ALL
            SELECT requirement_version_id FROM retention_diagnosis_gap
            WHERE intake_id = :intake_id
            LIMIT 1
        """),
        {"intake_id": intake.id},
    )


def _removed_progress(session, actor_id, intake):
    row = session.execute(
        text("""
            SELECT requirement_version_id, last_sequence
            FROM retention_diagnosis_gap WHERE intake_id = :id
        """),
        {"id": intake.id},
    ).first()
    if row is None:
        return None
    version = session.get(RequirementVersion, row.requirement_version_id)
    if version is None:
        return None
    try:
        access.require_read(session, actor_id, access.scope_for(session, version))
    except IdentityError as error:
        if error.status != 404:
            raise
        return None
    return {"from": 1, "to": row.last_sequence} if row.last_sequence else None


def _check_revision(intake, revision):
    if intake.revision != revision:
        raise IdentityError("revision_conflict", "草稿已更新，请刷新后再提交", 409)


def _editable(session, actor_id, intake_id, revision):
    intake = own_intake(session, actor_id, intake_id, write=True)
    _check_revision(intake, revision)
    if _task_for(session, intake) or _hidden_requirement(session, intake):
        raise IdentityError("already_submitted", "需求已确认，请从任务查看固定版本", 409)
    return intake


def _snapshot(session, intake):
    docs = attachments.readable(session, intake.owner_id, intake.attachment_ids)
    card, sources, conflicts = attachments.without_revoked(
        intake.card, intake.provenance, intake.conflicts, docs
    )
    return _card(card), sources, conflicts, docs


def _has_value(field, value):
    if field == "quality":
        return any(value.values())
    return value is not None if field == "across_projects" else bool(value)


def _merge(card, sources, conflicts, proposed, source, *, fill_only=False):
    for field, value in proposed.items():
        original = card[field]
        if field == "quality":
            value = original | value
        if original == value:
            continue
        if fill_only and _has_value(field, original):
            continue
        if sources.get(field, {}).get("kind") == "manual" and _has_value(field, original):
            conflicts[field] = {"field": field, "quote": source["quote"], "proposal": value}
            continue
        card[field] = value
        sources[field] = (
            attachments.preserving_dependencies(source, sources.get(field, {}))
            if field == "quality"
            else source
        )


def _from_documents(session, card, sources, conflicts, documents, projects):
    for document in documents:
        if attachments.outside_scope(session, [document], card["project_codes"]):
            continue
        if text := attachments.extract(session, document):
            update = extraction.suggestions(text[:2000], projects, attachment=True)
            _merge(
                card,
                sources,
                conflicts,
                update,
                {"kind": "attachment", "attachment_id": str(document.id), "quote": text[:500]},
                fill_only=True,
            )


def start(session, actor_id, qa_session_id, text):
    conversation = None
    documents = []
    origin_key = hashlib.sha256(text.encode()).hexdigest()
    if qa_session_id:
        conversation = owned_session(session, actor_id, qa_session_id)
        lookup = select(Intake).where(Intake.qa_session_id == qa_session_id)
        if text:
            lookup = lookup.where(Intake.origin_key == origin_key)
        existing = session.scalar(lookup.order_by(Intake.created_at.desc(), Intake.id).limit(1))
        if existing:
            return existing
        documents = attachments.session_versions(session, actor_id, qa_session_id)
    projects = extraction.available_projects(session, actor_id)
    card = Card().model_dump(mode="json")
    sources, conflicts = {}, {}
    messages = []
    if conversation:
        messages = list(
            reversed(
                list(
                    session.scalars(
                        select(Question.query)
                        .where(Question.session_id == qa_session_id, Question.query.is_not(None))
                        .order_by(Question.created_at.desc(), Question.id)
                        .limit(30)
                    )
                )
            )
        )
    if text:
        messages.append(text)
    for message in messages:
        update = extraction.suggestions(message, projects)
        _merge(card, sources, conflicts, update, {"kind": "dialogue", "quote": message})
    if conversation and not card["project_codes"]:
        scoped = [p["code"] for p in projects if p["code"] in conversation.project_codes]
        if scoped and set(scoped) == set(conversation.project_codes):
            _merge(
                card,
                sources,
                conflicts,
                {"project_codes": scoped, "across_projects": len(scoped) > 1},
                {"kind": "session", "quote": "问答会话所选项目"},
            )
    _from_documents(session, card, sources, conflicts, documents, projects)
    if messages and not card["goal"]:
        card["goal"] = messages[-1]
        sources["goal"] = {"kind": "dialogue", "quote": messages[-1]}
    if card["goal"] and not card["items"]:
        card["items"] = [Item(text=card["goal"]).model_dump(mode="json")]
        sources["items"] = sources["goal"]
    final_card = _pin_default(session, actor_id, _card(card))
    intake = Intake(
        owner_id=actor_id,
        qa_session_id=qa_session_id,
        origin_key=origin_key,
        messages=messages,
        card=final_card.model_dump(mode="json"),
        provenance=sources,
        conflicts=conflicts,
        attachment_ids=[item.id for item in documents],
    )
    session.add(intake)
    session.flush()
    return intake


def _save(session, intake, card, sources, conflicts, documents):
    updated = _pin_default(session, intake.owner_id, _card(card))
    intake.card = updated.model_dump(mode="json")
    if "version_extras" in intake.provenance and "version_extras" not in sources:
        intake.version_extras = {}
    intake.provenance, intake.conflicts = sources, conflicts
    intake.attachment_ids = [entry.id for entry in documents]
    intake.revision += 1
    return intake


def _check_projects(card, allowed):
    permitted = {row["code"] for row in allowed}
    selected = set(card.project_codes)
    rows = {code for audience in card.audiences for code in audience.project_codes}
    if not (selected | rows) <= permitted:
        raise not_found()


def edit(session, actor_id, intake_id, data):
    intake = _editable(session, actor_id, intake_id, data.revision)
    snapshot, sources, conflicts, documents = _snapshot(session, intake)
    card = snapshot.model_dump(mode="json")
    projects = extraction.available_projects(session, actor_id)
    omitted = set(intake.provenance) - set(sources)
    if data.attachment_ids is not None:
        selected = attachments.checked(session, actor_id, data.attachment_ids)
        previous = {entry.id for entry in documents}
        card, sources, conflicts = attachments.without_revoked(card, sources, conflicts, selected)
        omitted.update(set(intake.provenance) - set(sources))
        documents = selected
        _from_documents(
            session,
            card,
            sources,
            conflicts,
            [entry for entry in documents if entry.id not in previous],
            projects,
        )
    if set(data.changes) & omitted:
        raise IdentityError(
            "attachments_changed", "附件范围已变化，请刷新并保存附件后重新填写相关字段", 409
        )
    for key, value in data.changes.items():
        card[key] = value
        sources[key] = attachments.preserving_dependencies({"kind": "manual"}, sources.get(key, {}))
        conflicts.pop(key, None)
    checked = _card(card)
    if "batch_id" not in data.changes and set(checked.project_codes) != set(snapshot.project_codes):
        card["batch_id"] = None
        checked.batch_id = None
    _check_projects(checked, projects)
    if attachments.outside_scope(session, documents, checked.project_codes):
        raise invalid_input("附件所属项目超出所选范围，请移除该附件或调整项目范围")
    if checked.batch_id and (requires_batch(checked) or intake.base_version_id):
        batch_store.require_selection(session, actor_id, checked.project_codes, checked.batch_id)
    return _save(session, intake, card, sources, conflicts, documents)


def supplement(session, actor_id, intake_id, data):
    intake = _editable(session, actor_id, intake_id, data.revision)
    snapshot, sources, conflicts, documents = _snapshot(session, intake)
    card = snapshot.model_dump(mode="json")
    projects = extraction.available_projects(session, actor_id)
    update = extraction.suggestions(data.text, projects)
    if snapshot.project_codes and re.search(r"生产.{0,12}(?:也想看|也要看|也需要看)", data.text):
        conflicts["project_codes"] = {
            "field": "project_codes",
            "quote": data.text,
            "kind": "production_scope",
        }
        update.pop("project_codes", None)
        update.pop("across_projects", None)
        update.pop("audiences", None)
    _merge(card, sources, conflicts, update, {"kind": "dialogue", "quote": data.text})
    if card["project_codes"] != snapshot.project_codes:
        card["batch_id"] = None
    intake.messages = [*intake.messages, data.text]
    return _save(session, intake, card, sources, conflicts, documents)


def resolve_conflict(session, actor_id, intake_id, data):
    intake = _editable(session, actor_id, intake_id, data.revision)
    snapshot, sources, conflicts, documents = _snapshot(session, intake)
    card = snapshot.model_dump(mode="json")
    conflict = conflicts.get(data.field)
    if not conflict:
        raise not_found()
    choices = {}
    if conflict.get("kind") == "production_scope":
        if data.choice == "include_projects":
            available = extraction.production_projects(
                extraction.available_projects(session, actor_id)
            )
            additional = set(available) - set(snapshot.project_codes)
            if len(additional) != 1:
                raise invalid_input("请在项目范围中手工选择拟纳入且已授权的生产项目")
            codes = sorted(set(snapshot.project_codes) | additional)
            choices = {"project_codes": codes, "across_projects": len(codes) > 1}
        elif data.choice == "audience_only":
            if any(row.audience == "生产部门" for row in snapshot.audiences):
                raise invalid_input("已有生产部门查看行，请在原行中调整")
            row = Audience(audience="生产部门", project_codes=snapshot.project_codes)
            choices = {"audiences": [*card["audiences"], row.model_dump(mode="json")]}
        elif data.choice != "keep":
            raise invalid_input("请选择生产部门查看人员或项目范围")
    elif data.choice == "replace":
        choices = {data.field: conflict["proposal"]}
    elif data.choice != "keep":
        raise invalid_input("请选择保留手工值或采用补充")
    for field, value in choices.items():
        card[field] = value
        sources[field] = attachments.preserving_dependencies(
            {"kind": "manual", "quote": conflict["quote"]}, sources.get(field, {})
        )
    if card["project_codes"] != snapshot.project_codes:
        card["batch_id"] = None
    conflicts.pop(data.field)
    _check_projects(_card(card), extraction.available_projects(session, actor_id))
    return _save(session, intake, card, sources, conflicts, documents)


def requires_batch(card):
    return (
        "preview" in card.expected_outputs or card.needs_quality_check or card.needs_delivery_rate
    )


def _missing(card, batch_id):
    missing = [field for field in ("goal", "audience_context") if not _known(getattr(card, field))]
    missing.extend(
        field
        for field in ("project_codes", "data_categories", "expected_outputs")
        if not getattr(card, field)
    )
    if card.across_projects is None or card.across_projects != (len(set(card.project_codes)) > 1):
        missing.append("across_projects")
    if (card.across_projects and not card.audiences) or any(
        not _known(row.audience)
        or not row.grain
        or not row.priority
        or not (row.project_codes or any(_known(code) for code in row.customer_codes))
        or not set(row.project_codes) <= set(card.project_codes)
        or any(not _known(code) for code in row.customer_codes)
        for row in card.audiences
    ):
        missing.append("audiences")
    if not card.items or any(not _known(row.text) or not row.priority for row in card.items):
        missing.append("items")
    if "quality" in card.data_categories and (
        not card.quality.operations
        or not _known(card.quality.authoritative_system)
        or ("other" in card.quality.operations and not _known(card.quality.other))
    ):
        missing.append("quality")
    if card.multiple_customers and (
        len(set(card.customer_codes)) < 2 or any(not _known(code) for code in card.customer_codes)
    ):
        missing.append("customer_codes")
    if card.needs_delivery_rate and not _valid_period(card.period):
        missing.append("period")
    if requires_batch(card) and not batch_id:
        missing.append("batch_id")
    return missing


def _valid_period(period):
    if not period:
        return False
    if period.kind == "custom":
        return period.start and period.end and period.start <= period.end
    expression = r"[0-9]{4}-(?:0[1-9]|1[0-2])" if period.kind == "month" else r"[0-9]{4}-Q[1-4]"
    return re.fullmatch(expression, period.value)


def _batches(session, actor_id, card, include_anomalies=False, *, keep_selected=False):
    if not (card.project_codes and (requires_batch(card) or (keep_selected and card.batch_id))):
        return None
    return batch_store.batch_selection(
        session,
        actor_id,
        card.project_codes,
        card.batch_id,
        include_anomalies=include_anomalies,
    )


def _chosen(batches):
    if not batches or batches["selection_unavailable"]:
        return None
    row = batches["selected"]
    return row["batch_id"] if row else None


def _pin_default(session, actor_id, card):
    if card.batch_id or not (requires_batch(card) and card.project_codes):
        return card
    batches = _batches(session, actor_id, card)
    if batches["current"]:
        card.batch_id = batches["current"]["batch_id"]
    return card


def submit(session, actor_id, intake_id, revision):
    found = own_intake(session, actor_id, intake_id)
    base = session.get(RequirementVersion, found.base_version_id) if found.base_version_id else None
    if base:
        versioning.owned_requirement(session, actor_id, base.requirement_id, write=True)
    intake = own_intake(session, actor_id, intake_id, write=True)
    if task := _task_for(session, intake):
        if task.submitted_revision != revision:
            raise IdentityError("already_submitted", "此需求卡已有确认任务", 409)
        task_view(session, actor_id, task)
        return intake
    if _hidden_requirement(session, intake):
        raise IdentityError("already_submitted", "此需求卡已有确认任务", 409)
    _check_revision(intake, revision)
    if (
        base
        and versioning.latest_version(session, actor_id, base.requirement_id, write=True).id
        != base.id
    ):
        raise IdentityError("base_version_changed", "已有新确认版本，请从最新版重新起草", 409)
    card, _, conflicts, docs = _snapshot(session, intake)
    if len(docs) != len(intake.attachment_ids):
        raise IdentityError("attachments_changed", "附件权限已变化，请刷新并保存可用附件", 409)
    if attachments.outside_scope(session, docs, card.project_codes):
        raise invalid_input("附件所属项目超出所选范围，请移除该附件或调整项目范围")
    if conflicts:
        raise invalid_input("请先解决待澄清的需求冲突")
    _check_projects(card, extraction.available_projects(session, actor_id))
    if card.fit_exclusions:
        from app.modules.diagnosis.solution_fit import requirements

        fit_rows = requirements(card)
        included = {row.dimension for row in fit_rows} | {
            condition.dimension for row in fit_rows for condition in row.conditions
        }
        if excluded := [dimension for dimension in card.fit_exclusions if dimension in included]:
            raise invalid_input("以下比较维度已有已确认需求，请核对排除项：" + "、".join(excluded))
    batch_id = _chosen(_batches(session, actor_id, card, keep_selected=base is not None))
    if base and card.batch_id and not batch_id:
        raise IdentityError("data_batch_reselect", "原卡面批次不可用，请重新选择", 409)
    if missing := _missing(card, batch_id):
        raise invalid_input("请先确认" + "、".join(LABELS[field] for field in missing))
    payload = intake.version_extras | card.model_dump(mode="json", exclude={"batch_id"})
    if "quality" not in card.data_categories:
        payload.pop("quality")
    document_ids = [entry.id for entry in docs]
    if base:
        version = resources.append_requirement_version(
            session,
            actor_id,
            base.requirement_id,
            card.project_codes,
            payload,
            document_ids,
            batch_id,
        )
    else:
        draft = resources.create_requirement(
            session,
            actor_id,
            card.project_codes,
            payload,
            document_ids,
            requires_data_batch=requires_batch(card),
        )
        session.flush()
        draft.data_batch_id = batch_id
        version = resources.confirm_requirement(
            session, actor_id, draft.requirement_id, draft.revision
        )
    try:
        profile = new_profile(
            os.environ.get("CXO_DIAGNOSIS_MODE", "legacy"),
            solutions=os.environ.get("CXO_SOLUTION_AGENT") == "1",
            domains=os.environ.get("CXO_DOMAIN_AGENTS") == "1",
            revisions=os.environ.get("CXO_AGENT_REVISIONS") == "1",
            communication=os.environ.get("CXO_AGENT_COLLABORATION") == "1",
        )
    except ValidationError as exc:
        raise IdentityError("invalid_execution_mode", "诊断执行模式配置无效", 503) from exc
    task = DiagnosisTask(
        intake_id=intake.id,
        requirement_version_id=version.id,
        submitted_revision=revision,
        progress={CONFIG_KEY: profile.model_dump(mode="json")},
    )
    if os.environ.get("CXO_AGENT_REPORTS") == "1" and profile.graph_version == REVISION_GRAPH:
        task.progress["_revision_reports"] = True
        if os.environ.get("CXO_AGENT_SINGLE_REPORTS") == "1":
            task.progress["_single_reports"] = True
    session.add(task)
    session.flush()
    progress.append(session, task, progress.Submitted())
    return intake


def detail(session, actor_id, intake, include_anomalies=False):
    card, sources, conflicts, docs = _snapshot(session, intake)
    task = _task_for(session, intake)
    batches = _batches(
        session, actor_id, card, include_anomalies, keep_selected=intake.base_version_id is not None
    )
    base = (
        session.get(RequirementVersion, intake.base_version_id) if intake.base_version_id else None
    )
    return {
        "id": intake.id,
        "qa_session_id": intake.qa_session_id,
        "revision": intake.revision,
        "base_version_no": base.version_no if base else None,
        "card": card,
        "provenance": sources,
        "conflicts": list(conflicts.values()),
        "attachments": [attachments.view(session, entry) for entry in docs],
        "attachments_changed": len(docs) != len(intake.attachment_ids),
        "attachments_outside_scope": attachments.outside_scope(session, docs, card.project_codes),
        "messages": intake.messages[-30:],
        "batches": batches,
        "missing": _missing(card, _chosen(batches)),
        "task": task_view(session, actor_id, task) if task else None,
        "submitted": task is not None or _hidden_requirement(session, intake) is not None,
        "removed_progress": None if task else _removed_progress(session, actor_id, intake),
    }


def list_intakes(session, actor_id):
    rows = session.execute(
        select(Intake, DiagnosisTask)
        .outerjoin(DiagnosisTask, DiagnosisTask.intake_id == Intake.id)
        .where(Intake.owner_id == actor_id)
        .order_by(Intake.created_at.desc(), Intake.id)
        .limit(100)
    ).all()
    results = []
    for intake, task in rows:
        submitted_version = (
            task.requirement_version_id if task else _hidden_requirement(session, intake)
        )
        if version_id := submitted_version or intake.base_version_id:
            version = session.get(RequirementVersion, version_id)
            try:
                versioning.require_version(session, actor_id, version)
            except IdentityError as error:
                if error.status != 404:
                    raise
                continue
        results.append(
            {
                "id": intake.id,
                "goal": _snapshot(session, intake)[0].goal,
                "created_at": intake.created_at,
                "submitted": submitted_version is not None,
            }
        )
    return results


def task_view(session, actor_id, task):
    own_intake(session, actor_id, task.intake_id)
    version = session.get(RequirementVersion, task.requirement_version_id)
    access.require_read(session, actor_id, access.scope_for(session, version))
    return {
        "id": task.id,
        "state": task.state,
        "reason": task.progress.get("reason"),
        "requirement_version_id": version.id,
        "requirement_id": version.requirement_id,
        "version_no": version.version_no,
        "data_batch_id": version.data_batch_id,
        "clarification": task.clarifications[-1] if task.clarifications else None,
        "clarifications": task.clarifications[-30:],
        "basis_pause": task.basis_pause,
    }


def task_by_id(session, task_id, *, write=False):
    task = session.get(
        DiagnosisTask, UUID(str(task_id)), with_for_update=write, populate_existing=write
    )
    if task is None:
        raise not_found()
    return task


def request_clarification(session, task_id, text):
    """Trusted diagnosis worker entry point. Public intake callers can only reply."""
    task = task_by_id(session, task_id, write=True)
    if task.state not in {"queued", "running"}:
        raise IdentityError("task_state_changed", "任务当前不能发出澄清", 409)
    id_ = str(uuid4())
    task.clarifications = [*task.clarifications, {"id": id_, "text": text, "reply": None}]
    progress.append(session, task, progress.Clarification(clarification_id=id_, status="requested"))
    return id_


def _queue_again(task):
    task.queued_at = func.clock_timestamp()
    task.execution_generation += 1


def _confirm_restored_task(session, task):
    from app.modules.operations.recovery_state import confirm_task

    return confirm_task(session, task)


def cancel(session, actor_id, task_id):
    task = task_by_id(session, task_id, write=True)
    task_view(session, actor_id, task)
    progress.record(session, task.id, progress.Status(state="cancelled"))
    return task


def resume(session, actor_id, task_id):
    task = task_by_id(session, task_id, write=True)
    view = task_view(session, actor_id, task)
    latest = versioning.latest_version(session, actor_id, view["requirement_id"], write=True)
    if latest.id != task.requirement_version_id:
        raise IdentityError("requirement_version_changed", "需求已有新版，请提交新版诊断", 409)
    if task.state in {"queued", "running"}:
        return task
    if task.state not in {"paused", "incomplete", "cancelled", "manual_confirmation"}:
        raise IdentityError("task_state_changed", "当前状态不能恢复诊断", 409)
    if task.progress.get("reason") in {"rule_changed", "version_changed"} or task.basis_pause:
        raise IdentityError("task_state_changed", "依据已变化，请提交新诊断", 409)
    # Requeuing cannot replenish fixed per-diagnosis tool and lookup allowances.
    if task.progress.get("_resource_limit"):
        return task
    if task.state == "paused" and task.progress.get("reason") in {
        "monthly_budget",
        "task_budget",
        "call_limit",
        "price_unavailable",
    }:
        from app.modules.models import budget

        required = Decimal(task.progress.get("_budget_required", "0"))
        if blocked := budget.resume_block(
            session, task.id, required, task.progress.get("_budget_ceilings")
        ):
            progress.record(session, task.id, progress.Status(state="paused", reason=blocked))
            return task
    if _confirm_restored_task(session, task):
        task.queued_at = func.clock_timestamp()
    else:
        _queue_again(task)
    progress.append(session, task, progress.Status(state="queued"))
    return task


def reply(session, actor_id, task_id, data):
    task = task_by_id(session, task_id, write=True)
    current = task_view(session, actor_id, task)["clarification"]
    if not current or current["id"] != str(data.id):
        raise not_found()
    if current["reply"] == data.text:
        return task
    if task.state != "awaiting_clarification" or current["reply"] is not None:
        raise IdentityError("task_state_changed", "当前澄清已回复或不可回复", 409)
    if _confirm_restored_task(session, task):
        # A reply changes the inputs, while previous call identities remain in the ledger.
        task.execution_lease = None
    task.clarifications = [*task.clarifications[:-1], current | {"reply": data.text}]
    _queue_again(task)
    progress.append(
        session, task, progress.Clarification(clarification_id=data.id, status="replied")
    )
    return task
