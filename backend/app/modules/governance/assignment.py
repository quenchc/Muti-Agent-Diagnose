from collections.abc import Collection
from uuid import UUID

from sqlalchemy import Text, column, exists, func, select, table
from sqlalchemy.orm import Session

from app.modules.governance.schemas import (
    ROLE_LABELS,
    AssigneeSuggestion,
    ReviewRole,
    ReviewTriggerAssessment,
    TriggeredReviewRole,
)
from app.modules.identity.models import Account, ProjectGrant, RoleGrant
from app.modules.resources.models import ReviewItem, ReviewOpinion

asset_catalog = table(
    "asset_catalog",
    column("asset_code", Text),
    column("dictionary_version", Text),
    column("owner_ref", Text),
)


def _open_todo_counts(session: Session, account_ids: Collection[UUID]) -> dict[UUID, int]:
    ids = list(set(account_ids))
    if not ids:
        return {}
    has_opinion = exists(
        select(ReviewOpinion.id).where(ReviewOpinion.review_item_id == ReviewItem.id)
    )
    rows = session.execute(
        select(ReviewItem.assignee_id, func.count(ReviewItem.id))
        .where(
            ReviewItem.assignee_id.in_(ids),
            ReviewItem.status == "open",
            ~has_opinion,
        )
        .group_by(ReviewItem.assignee_id)
    ).all()
    counts = dict.fromkeys(ids, 0)
    for account_id, count in rows:
        if account_id is not None:
            counts[account_id] = int(count)
    return counts


def _authorized_accounts(session: Session, project_codes: Collection[str]) -> set[UUID]:
    projects = set(project_codes)
    if not projects:
        return set()
    return set(
        session.scalars(
            select(ProjectGrant.account_id)
            .join(Account, Account.id == ProjectGrant.account_id)
            .where(
                ProjectGrant.project_code.in_(projects),
                ProjectGrant.revoked_at.is_(None),
                Account.active.is_(True),
            )
            .group_by(ProjectGrant.account_id)
            .having(func.count(ProjectGrant.project_code) == len(projects))
        )
    )


def _resolve_catalog_owner(
    session: Session,
    asset_code: str | None,
    project_codes: list[str],
    submitter_id: UUID | None,
) -> tuple[Account | None, str | None]:
    if not asset_code:
        return None, "未指定数据资产代码，无法从资产目录定位数据负责人"
    owner_ref = session.scalar(
        select(asset_catalog.c.owner_ref)
        .where(
            asset_catalog.c.asset_code == asset_code,
            asset_catalog.c.owner_ref.is_not(None),
        )
        .order_by(asset_catalog.c.dictionary_version.desc())
        .limit(1)
    )
    if not owner_ref or not owner_ref.strip():
        return None, f"资产目录未登记资产 {asset_code} 的负责人"
    ref = owner_ref.strip()
    account = session.scalar(select(Account).where(Account.username == ref))
    if account is None:
        try:
            account = session.get(Account, UUID(ref))
        except ValueError:
            account = None
    if account is None:
        return None, f"资产目录登记的负责人「{ref}」未对应有效系统账号"
    if not account.active:
        return None, f"资产负责人「{account.username}」账号已停用"
    if submitter_id is not None and account.id == submitter_id:
        return None, f"资产负责人「{account.username}」为需求提交人，按规定禁止自审"
    has_role = (
        session.scalar(
            select(RoleGrant.id).where(
                RoleGrant.account_id == account.id,
                RoleGrant.role == "data_owner",
                RoleGrant.revoked_at.is_(None),
            )
        )
        is not None
    )
    if not has_role:
        return None, f"资产负责人「{account.username}」不具备数据负责人审核资格"
    if not project_codes:
        return None, "缺少项目范围，无法校验数据负责人项目权限"
    authorized = _authorized_accounts(session, project_codes)
    if account.id not in authorized:
        return None, f"资产负责人「{account.username}」缺少全部涉及项目的访问授权"
    return account, None


def _role_candidates(
    session: Session,
    role: ReviewRole,
    project_codes: list[str],
    submitter_id: UUID | None,
) -> list[tuple[Account, int]]:
    if not project_codes:
        return []
    authorized = _authorized_accounts(session, project_codes)
    if not authorized:
        return []
    query = (
        select(Account)
        .join(RoleGrant, RoleGrant.account_id == Account.id)
        .where(
            RoleGrant.role == role,
            RoleGrant.revoked_at.is_(None),
            Account.active.is_(True),
            Account.id.in_(authorized),
        )
    )
    if submitter_id is not None:
        query = query.where(Account.id != submitter_id)
    accounts = list(session.scalars(query))
    counts = _open_todo_counts(session, [acc.id for acc in accounts])
    ranked = [(acc, counts.get(acc.id, 0)) for acc in accounts]
    ranked.sort(key=lambda pair: (pair[1], pair[0].username, str(pair[0].id)))
    return ranked


def suggest_assignments(
    session: Session,
    assessment: ReviewTriggerAssessment,
    submitter_id: UUID | None,
) -> ReviewTriggerAssessment:
    """Compute T-15 reviewer suggestions with role eligibility, project scope & independence."""
    if not assessment.triggered_roles:
        status = "pending_review" if assessment.manual_triage_items else "not_triggered"
        return assessment.model_copy(update={"review_status": status})

    updated: list[TriggeredReviewRole] = [
        item.model_copy(deep=True) for item in assessment.triggered_roles
    ]
    reserved_data_owners: set[UUID] = set()

    # 1. Resolve catalog-pinned data owners first (one owner may cover multiple assets)
    data_owner_accounts: dict[int, Account] = {}
    for idx, item in enumerate(updated):
        if item.role != "data_owner":
            continue
        account, reason = _resolve_catalog_owner(
            session, item.asset_code, item.project_codes, submitter_id
        )
        if account is None:
            item.assignment_status = "unassigned"
            item.suggested_assignee = None
            item.unassigned_reason = reason
            item.candidates_checked = 0
        else:
            data_owner_accounts[idx] = account
            reserved_data_owners.add(account.id)

    if data_owner_accounts:
        owner_counts = _open_todo_counts(session, [acc.id for acc in data_owner_accounts.values()])
        for idx, account in data_owner_accounts.items():
            updated[idx].assignment_status = "suggested"
            updated[idx].suggested_assignee = AssigneeSuggestion(
                account_id=account.id,
                username=account.username,
                open_todo_count=owner_counts.get(account.id, 0),
                source="asset_catalog_owner",
            )
            updated[idx].unassigned_reason = None
            updated[idx].candidates_checked = 1

    # 2. Match independent architecture & security reviewers (T-15 workload + username)
    flex_indices = [idx for idx, item in enumerate(updated) if item.role != "data_owner"]
    all_candidates: dict[int, list[tuple[Account, int]]] = {}
    eligible_candidates: dict[int, list[tuple[Account, int]]] = {}
    for idx in flex_indices:
        item = updated[idx]
        ranked = _role_candidates(session, item.role, item.project_codes, submitter_id)
        all_candidates[idx] = ranked
        eligible_candidates[idx] = [
            pair for pair in ranked if pair[0].id not in reserved_data_owners
        ]
        item.candidates_checked = len(ranked)

    # Augmenting-path bipartite matching preserving preference order (workload, username)
    assigned_by_account: dict[UUID, int] = {}

    def match(idx: int, visited: set[UUID]) -> bool:
        for account, _ in eligible_candidates[idx]:
            if account.id in visited:
                continue
            visited.add(account.id)
            previous = assigned_by_account.get(account.id)
            if previous is None or match(previous, visited):
                assigned_by_account[account.id] = idx
                return True
        return False

    for idx in flex_indices:
        match(idx, set())

    chosen_for_idx: dict[int, tuple[Account, int]] = {}
    for account_id, idx in assigned_by_account.items():
        pair = next(pair for pair in eligible_candidates[idx] if pair[0].id == account_id)
        chosen_for_idx[idx] = pair

    for idx in flex_indices:
        item = updated[idx]
        if idx in chosen_for_idx:
            account, count = chosen_for_idx[idx]
            item.assignment_status = "suggested"
            item.suggested_assignee = AssigneeSuggestion(
                account_id=account.id,
                username=account.username,
                open_todo_count=count,
                source="workload_balanced",
            )
            item.unassigned_reason = None
        else:
            item.assignment_status = "unassigned"
            item.suggested_assignee = None
            if not item.project_codes:
                item.unassigned_reason = "缺少项目范围，无法校验审核人项目权限"
            elif all_candidates[idx]:
                item.unassigned_reason = (
                    f"缺少独立审核人选：具备{ROLE_LABELS[item.role]}资格且有项目权限的人员"
                    "已承担本版其他审核角色"
                )
            else:
                item.unassigned_reason = (
                    f"无具备{ROLE_LABELS[item.role]}资格、拥有全部涉及项目授权"
                    "且非需求提交人的合格人选"
                )

    has_unassigned = any(item.assignment_status == "unassigned" for item in updated)
    review_status = "pending_assignment" if has_unassigned else "pending_review"
    return assessment.model_copy(
        update={"triggered_roles": updated, "review_status": review_status}
    )
