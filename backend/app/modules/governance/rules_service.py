from datetime import UTC, date, datetime
from uuid import UUID

from fastapi.encoders import jsonable_encoder
from pydantic import ValidationError
from sqlalchemy import Date, cast, func, select
from sqlalchemy.orm import Session

from app.modules.governance.assignment import suggest_assignments
from app.modules.governance.engine import (
    PublishedRule,
    evaluate_review_rules,
    evaluate_risk_rules,
    rule_applies,
)
from app.modules.governance.models import GovernanceRule, GovernanceRuleTrial
from app.modules.governance.schemas import (
    CreateRuleDraft,
    EditRuleDraft,
    ExtractedFacts,
    GovernanceEvaluation,
    PublishRuleRequest,
    ReviewRuleConfig,
    RiskRuleConfig,
    RuleScope,
    RuleType,
    RunTrialRequest,
)
from app.modules.identity.access import can_access_project, has_permission, project_scope
from app.modules.identity.audit import record
from app.modules.identity.errors import IdentityError, invalid_input, not_found
from app.modules.identity.models import Project

RULE_PERMISSIONS: dict[RuleType, str] = {
    "risk": "publish_risk_rules",
    "review": "publish_review_rules",
}


def _today_shanghai(session: Session) -> date:
    return session.scalar(select(cast(func.timezone("Asia/Shanghai", func.now()), Date)))


def _allowed_projects(session: Session, actor_id: UUID) -> set[str]:
    return {code for code, _ in session.execute(project_scope(actor_id)).all()}


def access_summary(session: Session, actor_id: UUID) -> dict[str, bool]:
    return {
        "publish_risk_rules": has_permission(session, actor_id, "publish_risk_rules"),
        "publish_review_rules": has_permission(session, actor_id, "publish_review_rules"),
    }


def require_rule_manager(session: Session, actor_id: UUID, rule_type: RuleType) -> set[str]:
    if not has_permission(session, actor_id, RULE_PERMISSIONS[rule_type]):
        raise not_found()
    return _allowed_projects(session, actor_id)


def _conflict(message: str) -> IdentityError:
    return IdentityError("governance_rule_conflict", message, 409)


def _validate_config(rule_type: RuleType, raw: dict) -> dict:
    model = RiskRuleConfig if rule_type == "risk" else ReviewRuleConfig
    try:
        parsed = model.model_validate(raw)
    except ValidationError as exc:
        detail = "; ".join(err["msg"] for err in exc.errors()[:3])
        raise invalid_input(f"规则配置校验失败：{detail}") from exc
    return parsed.model_dump(mode="json")


def _validate_scope(session: Session, allowed: set[str], scope: RuleScope) -> dict:
    if scope.project_codes:
        existing = set(
            session.scalars(select(Project.code).where(Project.code.in_(scope.project_codes)))
        )
        if not set(scope.project_codes) <= existing or not set(scope.project_codes) <= allowed:
            raise not_found()
    return scope.model_dump(mode="json")


def _validate_replaces(
    session: Session, allowed: set[str], rule_type: RuleType, replaces: UUID | None
) -> GovernanceRule | None:
    if replaces is None:
        return None
    target = session.get(GovernanceRule, replaces)
    if target is None or target.rule_type != rule_type or target.status != "published":
        raise not_found()
    target_projects = set(target.scope.get("project_codes", []))
    if target_projects and not target_projects <= allowed:
        raise not_found()
    return target


def _to_published_rule(row: GovernanceRule) -> PublishedRule:
    config_model = RiskRuleConfig if row.rule_type == "risk" else ReviewRuleConfig
    return PublishedRule(
        id=row.id,
        rule_type=row.rule_type,
        rule_code=row.rule_code,
        version_no=row.version_no,
        name=row.name,
        scope=RuleScope.model_validate(row.scope),
        config=config_model.model_validate(row.config),
    )


def _view(
    row: GovernanceRule,
    *,
    trials: list[GovernanceRuleTrial] | None = None,
    latest_trial: GovernanceRuleTrial | None = None,
) -> dict:
    data = {
        "id": row.id,
        "rule_type": row.rule_type,
        "rule_code": row.rule_code,
        "version_no": row.version_no,
        "revision": row.revision,
        "status": row.status,
        "name": row.name,
        "scope": row.scope,
        "config": row.config,
        "replaces": row.replaces,
        "superseded_by": row.superseded_by,
        "trial_run_id": row.trial_run_id,
        "edited_by": row.edited_by,
        "published_by": row.published_by,
        "published_at": row.published_at,
        "created_at": row.created_at,
        "updated_at": row.updated_at,
    }
    if latest_trial is not None:
        data["latest_trial"] = _trial_view(latest_trial)
    if trials is not None:
        data["trials"] = [_trial_view(item) for item in trials]
    return data


def _trial_view(trial: GovernanceRuleTrial) -> dict:
    return {
        "id": trial.id,
        "rule_id": trial.rule_id,
        "rule_type": trial.rule_type,
        "revision": trial.revision,
        "samples": trial.samples,
        "results": trial.results,
        "passed": trial.passed,
        "created_by": trial.created_by,
        "created_at": trial.created_at,
    }


def list_rules(session: Session, actor_id: UUID, rule_type: RuleType) -> list[dict]:
    allowed = require_rule_manager(session, actor_id, rule_type)
    rows = list(
        session.scalars(
            select(GovernanceRule)
            .where(GovernanceRule.rule_type == rule_type)
            .order_by(GovernanceRule.rule_code, GovernanceRule.version_no.desc())
        )
    )
    visible = [row for row in rows if set(row.scope.get("project_codes", [])) <= allowed]
    trial_ids = [row.trial_run_id for row in visible if row.trial_run_id is not None]
    trials_by_id = (
        {
            trial.id: trial
            for trial in session.scalars(
                select(GovernanceRuleTrial).where(GovernanceRuleTrial.id.in_(trial_ids))
            )
        }
        if trial_ids
        else {}
    )
    return [
        _view(row, latest_trial=trials_by_id.get(row.trial_run_id) if row.trial_run_id else None)
        for row in visible
    ]


def get_rule(session: Session, actor_id: UUID, rule_type: RuleType, rule_id: UUID) -> dict:
    allowed = require_rule_manager(session, actor_id, rule_type)
    row = session.get(GovernanceRule, rule_id)
    if row is None or row.rule_type != rule_type:
        raise not_found()
    if not set(row.scope.get("project_codes", [])) <= allowed:
        raise not_found()
    trials = list(
        session.scalars(
            select(GovernanceRuleTrial)
            .where(GovernanceRuleTrial.rule_id == row.id)
            .order_by(GovernanceRuleTrial.created_at.desc())
            .limit(10)
        )
    )
    return _view(row, trials=trials, latest_trial=trials[0] if trials else None)


def create_draft(
    session: Session, actor_id: UUID, rule_type: RuleType, payload: CreateRuleDraft
) -> dict:
    allowed = require_rule_manager(session, actor_id, rule_type)
    scope = _validate_scope(session, allowed, payload.scope)
    config = _validate_config(rule_type, payload.config)
    _validate_replaces(session, allowed, rule_type, payload.replaces)

    latest_version = session.scalar(
        select(func.max(GovernanceRule.version_no)).where(
            GovernanceRule.rule_type == rule_type,
            GovernanceRule.rule_code == payload.rule_code,
        )
    )
    row = GovernanceRule(
        rule_type=rule_type,
        rule_code=payload.rule_code,
        version_no=(latest_version or 0) + 1,
        revision=1,
        status="draft",
        name=payload.name,
        scope=scope,
        config=config,
        replaces=payload.replaces,
        edited_by=actor_id,
    )
    session.add(row)
    session.flush()
    record(
        session,
        actor_id,
        f"governance.{rule_type}_rule.create_draft",
        "governance_rule",
        row.id,
        config["reason"],
        after={"rule_type": rule_type, "rule_code": row.rule_code, "version_no": row.version_no},
    )
    return _view(row)


def _locked_draft(
    session: Session, actor_id: UUID, rule_type: RuleType, rule_id: UUID, revision: int
) -> tuple[GovernanceRule, set[str]]:
    allowed = require_rule_manager(session, actor_id, rule_type)
    row = session.get(GovernanceRule, rule_id, with_for_update=True)
    if row is None or row.rule_type != rule_type:
        raise not_found()
    if not set(row.scope.get("project_codes", [])) <= allowed:
        raise not_found()
    if row.status in {"published", "superseded"}:
        raise _conflict("已发布或已替代的规则版本不可修改，请新建规则版本")
    if row.revision != revision:
        raise _conflict("草稿已被更新，请刷新当前修订号后重试")
    return row, allowed


def edit_draft(
    session: Session, actor_id: UUID, rule_type: RuleType, rule_id: UUID, payload: EditRuleDraft
) -> dict:
    row, allowed = _locked_draft(session, actor_id, rule_type, rule_id, payload.revision)
    before = {"name": row.name, "scope": row.scope, "config": row.config, "revision": row.revision}
    row.name = payload.name
    row.scope = _validate_scope(session, allowed, payload.scope)
    row.config = _validate_config(rule_type, payload.config)
    _validate_replaces(session, allowed, rule_type, payload.replaces)
    row.replaces = payload.replaces
    row.status = "draft"
    row.trial_run_id = None
    row.edited_by = actor_id
    row.revision += 1
    row.updated_at = datetime.now(UTC)
    record(
        session,
        actor_id,
        f"governance.{rule_type}_rule.edit_draft",
        "governance_rule",
        row.id,
        row.config["reason"],
        before=before,
        after={
            "name": row.name,
            "scope": row.scope,
            "config": row.config,
            "revision": row.revision,
        },
    )
    return _view(row)


def load_published_rules(
    session: Session, rule_type: RuleType | None = None
) -> list[PublishedRule]:
    query = select(GovernanceRule).where(GovernanceRule.status == "published")
    if rule_type is not None:
        query = query.where(GovernanceRule.rule_type == rule_type)
    rows = list(
        session.scalars(
            query.order_by(
                GovernanceRule.rule_type, GovernanceRule.rule_code, GovernanceRule.version_no
            )
        )
    )
    return [_to_published_rule(row) for row in rows]


def run_trial(
    session: Session, actor_id: UUID, rule_type: RuleType, rule_id: UUID, payload: RunTrialRequest
) -> dict:
    row, _ = _locked_draft(session, actor_id, rule_type, rule_id, payload.revision)
    candidate = _to_published_rule(row)
    current_published = load_published_rules(session)
    proposed_published = [
        item
        for item in current_published
        if item.id != row.replaces
        and not (item.rule_type == row.rule_type and item.rule_code == row.rule_code)
    ]
    proposed_published.append(candidate)

    today = _today_shanghai(session)
    results = []
    all_passed = True

    for sample in payload.samples:
        as_of = sample.facts.as_of or today
        before_risk = evaluate_risk_rules(sample.facts, current_published, as_of)
        before_review = evaluate_review_rules(sample.facts, before_risk, current_published, as_of)
        after_risk = evaluate_risk_rules(sample.facts, proposed_published, as_of)
        after_review = evaluate_review_rules(sample.facts, after_risk, proposed_published, as_of)

        mismatches: list[str] = []
        if (
            sample.expected_overall_status is not None
            and after_risk.overall_status != sample.expected_overall_status
        ):
            mismatches.append(
                f"预期风险状态 {sample.expected_overall_status}，实际 {after_risk.overall_status}"
            )
        if (
            sample.expected_overall_level is not None
            and after_risk.overall_level != sample.expected_overall_level
        ):
            mismatches.append(
                f"预期风险等级 {sample.expected_overall_level}，实际 {after_risk.overall_level}"
            )
        if sample.expected_review_roles is not None:
            actual_roles = sorted({item.role for item in after_review.triggered_roles})
            expected_roles = sorted(set(sample.expected_review_roles))
            if actual_roles != expected_roles:
                mismatches.append(f"预期审核角色 {expected_roles}，实际 {actual_roles}")
        if sample.expected_triggered is not None:
            if rule_type == "risk":
                draft_items = [item for item in after_risk.items if item.rule_id == row.id]
                actual_triggered = any(item.status in {"hit", "pending"} for item in draft_items)
            else:
                draft_evals = [item for item in after_review.evaluations if item.rule_id == row.id]
                actual_triggered = any(item.triggered for item in draft_evals)
            if actual_triggered != sample.expected_triggered:
                mismatches.append(
                    f"预期本规则触发={sample.expected_triggered}，实际={actual_triggered}"
                )

        passed = not mismatches
        if not passed:
            all_passed = False
        results.append(
            {
                "name": sample.name,
                "applies": rule_applies(candidate.scope, sample.facts, as_of),
                "passed": passed,
                "mismatches": mismatches,
                "before": {
                    "risk": before_risk.model_dump(mode="json"),
                    "review": before_review.model_dump(mode="json"),
                },
                "after": {
                    "risk": after_risk.model_dump(mode="json"),
                    "review": after_review.model_dump(mode="json"),
                },
            }
        )

    trial = GovernanceRuleTrial(
        rule_id=row.id,
        rule_type=rule_type,
        revision=row.revision,
        samples=jsonable_encoder([sample.model_dump(mode="json") for sample in payload.samples]),
        results=jsonable_encoder(results),
        passed=all_passed,
        created_by=actor_id,
    )
    session.add(trial)
    session.flush()

    row.trial_run_id = trial.id
    row.status = "trial_passed" if all_passed else "draft"
    row.edited_by = actor_id
    row.revision += 1
    row.updated_at = datetime.now(UTC)
    return _view(row, latest_trial=trial)


def publish_rule(
    session: Session,
    actor_id: UUID,
    rule_type: RuleType,
    rule_id: UUID,
    payload: PublishRuleRequest,
) -> dict:
    row, allowed = _locked_draft(session, actor_id, rule_type, rule_id, payload.revision)
    if row.status != "trial_passed" or row.trial_run_id != payload.trial_run_id:
        raise _conflict("发布前须完成并核对当前修订的试运行，且试运行全部通过")
    trial = session.get(GovernanceRuleTrial, payload.trial_run_id)
    if (
        trial is None
        or trial.rule_id != row.id
        or not trial.passed
        or trial.created_by != actor_id
        or trial.revision != row.revision - 1
    ):
        raise _conflict("试运行记录须由当前账号针对最新草稿修订完成并通过")

    _validate_scope(session, allowed, RuleScope.model_validate(row.scope))
    _validate_config(rule_type, row.config)
    replaced = _validate_replaces(session, allowed, rule_type, row.replaces)

    now = datetime.now(UTC)
    superseded_ids: list[str] = []
    if replaced is not None:
        replaced.status = "superseded"
        replaced.superseded_by = row.id
        replaced.updated_at = now
        superseded_ids.append(str(replaced.id))

    prior_same_code = list(
        session.scalars(
            select(GovernanceRule)
            .where(
                GovernanceRule.rule_type == rule_type,
                GovernanceRule.rule_code == row.rule_code,
                GovernanceRule.status == "published",
                GovernanceRule.id != row.id,
            )
            .with_for_update()
        )
    )
    for prior in prior_same_code:
        prior.status = "superseded"
        prior.superseded_by = row.id
        prior.updated_at = now
        superseded_ids.append(str(prior.id))

    row.status = "published"
    row.published_by = actor_id
    row.published_at = now
    row.revision += 1
    row.updated_at = now
    session.flush()

    from app.modules.governance.impact import screen_published_rule

    impacts = screen_published_rule(session, row, now=now)
    record(
        session,
        actor_id,
        f"governance.{rule_type}_rule.publish",
        "governance_rule",
        row.id,
        row.config["reason"],
        after={
            "rule_type": rule_type,
            "rule_code": row.rule_code,
            "version_no": row.version_no,
            "trial_run_id": str(trial.id),
            "superseded_ids": superseded_ids,
            "impact_count": len(impacts),
        },
    )
    return _view(row, latest_trial=trial) | {"impact_count": len(impacts)}


def evaluate_governance(
    session: Session,
    actor_id: UUID,
    facts: ExtractedFacts,
    *,
    submitter_id: UUID | None = None,
    require_project_access: bool = True,
) -> GovernanceEvaluation:
    """Evaluate extracted facts against currently published rules with permission enforcement."""
    if not facts.project_codes:
        raise invalid_input("请至少指定一个项目范围")
    if require_project_access:
        for code in facts.project_codes:
            if not can_access_project(session, actor_id, code):
                raise not_found()

    as_of = facts.as_of or _today_shanghai(session)
    published = load_published_rules(session)
    risk = evaluate_risk_rules(facts, published, as_of)
    review_raw = evaluate_review_rules(facts, risk, published, as_of)
    review = suggest_assignments(session, review_raw, submitter_id or actor_id)

    used_refs = [rule.ref() for rule in published if rule_applies(rule.scope, facts, as_of)]
    return GovernanceEvaluation(
        risk=risk,
        review=review,
        evaluated_at=datetime.now(UTC),
        rule_versions_used=used_refs,
    )
