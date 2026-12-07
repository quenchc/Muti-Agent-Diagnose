from datetime import date, datetime
from uuid import UUID

from sqlalchemy import select
from test_knowledge import knowledge_workbench as cal_workbench  # noqa: F401
from test_knowledge import resource_workbench  # noqa: F401
from test_m07_b3_reviews import _make_client, _make_report
from test_resources import API

from app.database import session_scope
from app.modules.governance.calendar import (
    SECONDS_PER_WORKDAY,
    SHANGHAI,
    compute_due_at,
    work_seconds_between,
)
from app.modules.governance.review_service import (
    TriggerInput,
    pause_review_item,
    resume_review_item,
    serialize_task,
    start_review_for_report,
)
from app.modules.identity import admin
from app.modules.identity.models import AuditLog
from app.modules.resources.models import ReviewItem, ReviewOpinion, ReviewTask

CALENDAR_API = f"{API}/admin/calendar"
REVIEWS_API = f"{API}/reviews"


def test_ac_p7_29_business_day_math_custom_days_and_pause_deduction():
    # 2026-12-11 is Friday
    friday_15 = datetime(2026, 12, 11, 15, 0, tzinfo=SHANGHAI)
    assert friday_15.weekday() == 4

    # Default 3 business days, normal Sat/Sun weekend -> Wednesday 2026-12-16 15:00
    assert compute_due_at(friday_15, 0, 3, {}) == datetime(2026, 12, 16, 15, 0, tzinfo=SHANGHAI)

    # Monday 2026-12-14 registered as holiday -> Thursday 2026-12-17 15:00
    mon_holiday = {date(2026, 12, 14): "holiday"}
    assert compute_due_at(friday_15, 0, 3, mon_holiday) == datetime(
        2026, 12, 17, 15, 0, tzinfo=SHANGHAI
    )

    # Saturday 2026-12-12 registered as workday -> Tuesday 2026-12-15 15:00
    sat_workday = {date(2026, 12, 12): "workday"}
    assert compute_due_at(friday_15, 0, 3, sat_workday) == datetime(
        2026, 12, 15, 15, 0, tzinfo=SHANGHAI
    )

    # Custom SLA days (5 business days) -> next Friday 2026-12-18 15:00
    assert compute_due_at(friday_15, 0, 5, {}) == datetime(2026, 12, 18, 15, 0, tzinfo=SHANGHAI)

    # Pause deduction: Friday 15:00 -> Monday 15:00 = exactly 1 business day (86400s)
    monday_15 = datetime(2026, 12, 14, 15, 0, tzinfo=SHANGHAI)
    elapsed = work_seconds_between(friday_15, monday_15, {})
    assert elapsed == SECONDS_PER_WORKDAY
    # Paused across Tue+Wed, resumed Thu 15:00 -> 2 business days left -> Mon 2026-12-21 15:00
    thursday_15 = datetime(2026, 12, 17, 15, 0, tzinfo=SHANGHAI)
    assert compute_due_at(thursday_15, elapsed, 3, {}) == datetime(
        2026, 12, 21, 15, 0, tzinfo=SHANGHAI
    )


def test_ac_p7_30_admin_calendar_maintenance_and_new_todo_deadlines(cal_workbench):  # noqa: F811
    actors, ids, _ = cal_workbench
    owner, operator = actors["owner"], actors["operator"]
    _, arch_client = _make_client("arch_cal", ["architecture_reviewer"], ["rd1"])

    # Permission isolation & CSRF guard
    assert owner.get(CALENDAR_API).status_code == 404
    assert operator.get(CALENDAR_API).status_code == 404
    assert operator.get(f"{CALENDAR_API}/access").json() == {"manage_work_calendar": False}

    with session_scope() as session:
        admin.set_grant(
            session, None, ids["operator"], "permission", "manage_work_calendar", True, None, "test"
        )
    assert operator.get(f"{CALENDAR_API}/access").json() == {"manage_work_calendar": True}
    assert (
        operator.put(
            f"{CALENDAR_API}/exceptions/2026-12-14",
            headers={"Origin": "https://evil.example"},
            json={"kind": "holiday", "note": "evil", "reason": "csrf"},
        ).status_code
        == 403
    )

    friday_15 = datetime(2026, 12, 11, 15, 0, tzinfo=SHANGHAI)

    # Case 1: Register Monday 2026-12-14 as holiday -> new todo due Thursday 2026-12-17 15:00
    res1 = operator.put(
        f"{CALENDAR_API}/exceptions/2026-12-14",
        json={"kind": "holiday", "note": "调休放假", "reason": "登记周一放假"},
    )
    assert res1.status_code == 200, res1.text
    _, _, rep1_vid = _make_report(ids, owner)
    with session_scope() as session:
        t1 = start_review_for_report(
            session,
            ids["owner"],
            UUID(rep1_vid),
            triggers=[TriggerInput(role="architecture_reviewer", project_codes=["rd1"])],
            now=friday_15,
        )
        t1_id = t1.id
    view1 = owner.get(f"{REVIEWS_API}/{t1_id}").json()
    due1 = datetime.fromisoformat(view1["items"][0]["due_at"]).astimezone(SHANGHAI)
    assert due1 == datetime(2026, 12, 17, 15, 0, tzinfo=SHANGHAI)

    # Case 2: Remove Monday holiday & register Saturday 2026-12-12 as workday -> Tuesday 15:00
    assert (
        operator.request(
            "DELETE",
            f"{CALENDAR_API}/exceptions/2026-12-14",
            json={"reason": "取消周一放假，恢复默认工作日"},
        ).status_code
        == 200
    )
    assert (
        operator.put(
            f"{CALENDAR_API}/exceptions/2026-12-12",
            json={"kind": "workday", "note": "周末调休上班", "reason": "登记周六上班"},
        ).status_code
        == 200
    )
    _, _, rep2_vid = _make_report(ids, owner)
    with session_scope() as session:
        t2 = start_review_for_report(
            session,
            ids["owner"],
            UUID(rep2_vid),
            triggers=[TriggerInput(role="architecture_reviewer", project_codes=["rd1"])],
            now=friday_15,
        )
        t2_id = t2.id
    view2 = owner.get(f"{REVIEWS_API}/{t2_id}").json()
    due2 = datetime.fromisoformat(view2["items"][0]["due_at"]).astimezone(SHANGHAI)
    assert due2 == datetime(2026, 12, 15, 15, 0, tzinfo=SHANGHAI)

    # Custom SLA days setting (5 business days) + audit trail
    upd = operator.patch(
        f"{CALENDAR_API}/settings",
        json={"review_sla_days": 5, "reason": "年度审查期延长时限"},
    )
    assert upd.status_code == 200
    assert upd.json()["review_sla_days"] == 5
    with session_scope() as session:
        audit = session.scalar(
            select(AuditLog).where(AuditLog.action == "calendar.sla_days.update")
        )
        assert audit is not None and audit.after == {"review_sla_days": 5}
    arch_client.close()


def test_ac_p7_28_overdue_parallel_isolation_pause_deduction_and_still_actionable(
    cal_workbench,  # noqa: F811
):
    actors, ids, _ = cal_workbench
    owner = actors["owner"]
    arch_id, arch_client = _make_client("arch_ov", ["architecture_reviewer"], ["rd1"])
    sec_id, sec_client = _make_client("sec_ov", ["security_reviewer"], ["rd1"])

    _, _, rep_vid = _make_report(ids, owner)
    # Assign arch_ov on Friday 2026-12-04 15:00 -> due Wednesday 2026-12-09 15:00
    assigned_early = datetime(2026, 12, 4, 15, 0, tzinfo=SHANGHAI)
    assigned_recent = datetime(2026, 12, 8, 15, 0, tzinfo=SHANGHAI)
    probe_now = datetime(2026, 12, 10, 10, 0, tzinfo=SHANGHAI)

    with session_scope() as session:
        task = start_review_for_report(
            session,
            ids["owner"],
            UUID(rep_vid),
            triggers=[
                TriggerInput(role="architecture_reviewer", project_codes=["rd1"]),
                TriggerInput(role="security_reviewer", project_codes=["rd1"]),
            ],
            now=assigned_early,
        )
        task_id = task.id
        # Stagger security_reviewer start so only architecture_reviewer reaches SLA at probe_now
        sec_item = session.scalar(
            select(ReviewItem).where(
                ReviewItem.task_id == task_id, ReviewItem.role == "security_reviewer"
            )
        )
        sec_item.assigned_at = assigned_recent
        sec_item.active_since = assigned_recent
        sec_item.due_at = compute_due_at(assigned_recent, 0, 3, {})
        sec_item_id = sec_item.id

        arch_item = session.scalar(
            select(ReviewItem).where(
                ReviewItem.task_id == task_id, ReviewItem.role == "architecture_reviewer"
            )
        )
        arch_item_id = arch_item.id

    # Both applicant (owner) and reviewer (arch_ov) see overdue=True ONLY on architecture_reviewer
    with session_scope() as session:
        task = session.get(ReviewTask, task_id)
        for viewer in (ids["owner"], arch_id):
            view = serialize_task(session, viewer, task, now=probe_now)
            by_role = {item["role"]: item for item in view["items"]}
            assert by_role["architecture_reviewer"]["overdue"] is True
            assert by_role["architecture_reviewer"]["status"] == "open"
            assert by_role["security_reviewer"]["overdue"] is False
            assert view["status"] == "in_review"
        # Overdue does NOT auto-generate any opinion or alter conclusion
        assert (
            session.scalar(
                select(ReviewOpinion.id).where(ReviewOpinion.review_item_id == arch_item_id)
            )
            is None
        )

        # Pause security_reviewer on Wed 15:00 (1 day elapsed), resume Fri 15:00 -> 2 days left
        sec_item = session.get(ReviewItem, sec_item_id)
        pause_review_item(session, sec_item, at=datetime(2026, 12, 9, 15, 0, tzinfo=SHANGHAI))
        assert sec_item.status == "paused"
        assert sec_item.elapsed_work_seconds == SECONDS_PER_WORKDAY
        assert sec_item.due_at is None
        paused_view = serialize_task(
            session, ids["owner"], task, now=datetime(2026, 12, 20, 10, 0, tzinfo=SHANGHAI)
        )
        sec_paused = next(i for i in paused_view["items"] if i["role"] == "security_reviewer")
        assert sec_paused["overdue"] is False

        resume_review_item(session, sec_item, at=datetime(2026, 12, 11, 15, 0, tzinfo=SHANGHAI))
        assert sec_item.status == "open"
        # Remaining = 2 business days from Fri 15:00 -> Tue 2026-12-15 15:00
        assert sec_item.due_at.astimezone(SHANGHAI) == datetime(
            2026, 12, 15, 15, 0, tzinfo=SHANGHAI
        )

    # Overdue architecture_reviewer item is STILL actionable and can be approved!
    r1 = arch_client.post(
        f"{REVIEWS_API}/{task_id}/items/{arch_item_id}/opinion",
        json={"action": "approve", "comments": "逾期后仍正常提交通过"},
    )
    assert r1.status_code == 200, r1.text
    r2 = sec_client.post(
        f"{REVIEWS_API}/{task_id}/items/{sec_item_id}/opinion",
        json={"action": "approve", "comments": "安全合规通过"},
    )
    assert r2.status_code == 200, r2.text
    assert r2.json()["status"] == "approved"
    assert arch_id != sec_id
    arch_client.close()
    sec_client.close()
