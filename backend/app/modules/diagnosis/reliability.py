import json
import os
from dataclasses import dataclass
from datetime import timedelta
from hashlib import sha256
from random import uniform
from time import sleep
from uuid import UUID, uuid5

from sqlalchemy import Date, cast, func, select, tuple_
from sqlalchemy.exc import OperationalError, SQLAlchemyError

from app.database import session_scope
from app.modules.assets.batch_store import read_manifest
from app.modules.assets.preview import configs, list_asset_versions
from app.modules.assets.quality_rule_tables import catalogs
from app.modules.assets.quality_rules import RULE_VERSION
from app.modules.diagnosis import progress, versioning
from app.modules.diagnosis.agent_contracts import (
    COMM_GRAPH,
    CONFIG_KEY,
    DOMAIN_GRAPH,
    REVISION_GRAPH,
)
from app.modules.diagnosis.domain_tools import EXTRA_TOOLS
from app.modules.diagnosis.execution_types import ToolResult, ToolScope
from app.modules.diagnosis.models import DiagnosisCall, DiagnosisTask, Intake
from app.modules.identity.access import readable_fields
from app.modules.identity.errors import IdentityError, not_found
from app.modules.identity.models import ProjectField
from app.modules.knowledge.index_models import KnowledgeChunk, KnowledgeIndex, KnowledgeTerm
from app.modules.knowledge.service import published_scope
from app.modules.knowledge.source_models import SourceRule, SourceStatement
from app.modules.knowledge.source_selection import (
    active_rules,
    project_attributes,
    statement_scope,
)
from app.modules.qa.models import QuestionSession
from app.modules.resources.models import RequirementVersion

TOOL_BACKOFF = (2, 8)


def _fingerprint(value) -> str:
    return sha256(
        json.dumps(value, default=str, ensure_ascii=False, sort_keys=True).encode()
    ).hexdigest()


def _knowledge_inputs(session, actor, projects, corpus_id=None):
    day = session.scalar(select(cast(func.timezone("Asia/Shanghai", func.now()), Date)))
    meta_by_project = project_attributes(session, projects)
    rules = list(session.scalars(select(SourceRule).where(SourceRule.published_at.is_not(None))))
    topics = ("access", "capability", "field")
    active = {
        topic: [
            (
                project,
                sorted(
                    str(rule.id)
                    for rule in active_rules(
                        [rule for rule in rules if rule.topic == topic],
                        project,
                        day.isoformat(),
                        project_meta=meta_by_project.get(project),
                    )
                ),
            )
            for project in projects
        ]
        for topic in topics
    }
    scope = published_scope(actor, corpus_id=corpus_id).subquery()
    clauses = [
        tuple(row)
        for row in session.execute(
            select(
                scope.c.version_id,
                scope.c.id,
                func.md5(scope.c.text),
                scope.c.dependencies,
                scope.c.source_origin,
            )
            .where(scope.c.project_code.in_(projects))
            .order_by(scope.c.version_id, scope.c.id)
        )
    ]
    versions = {row[0] for row in clauses}
    index_state = []
    if versions:
        index_state = [
            tuple(row)
            for row in session.execute(
                select(
                    KnowledgeIndex.version_id,
                    KnowledgeIndex.revision,
                    KnowledgeIndex.settings,
                )
                .where(KnowledgeIndex.version_id.in_(versions))
                .order_by(KnowledgeIndex.version_id)
            )
        ]
        index_state.extend(
            tuple(row)
            for row in session.execute(
                select(
                    KnowledgeChunk.version_id,
                    KnowledgeChunk.region_id,
                    KnowledgeChunk.generation,
                    func.count(),
                    func.count().filter(KnowledgeChunk.embedding.is_not(None)),
                )
                .join(
                    scope,
                    (scope.c.version_id == KnowledgeChunk.version_id)
                    & (scope.c.id == KnowledgeChunk.region_id),
                )
                .where(scope.c.project_code.in_(projects))
                .group_by(
                    KnowledgeChunk.version_id, KnowledgeChunk.region_id, KnowledgeChunk.generation
                )
                .order_by(
                    KnowledgeChunk.version_id, KnowledgeChunk.region_id, KnowledgeChunk.generation
                )
            )
        )
        index_state.extend(
            session.scalars(
                select(KnowledgeTerm.id)
                .join(
                    scope,
                    (scope.c.version_id == KnowledgeTerm.version_id)
                    & (scope.c.id == KnowledgeTerm.region_id),
                )
                .where(scope.c.project_code.in_(projects), KnowledgeTerm.disabled_at.is_(None))
                .order_by(KnowledgeTerm.id)
            )
        )
    statements = statement_scope(actor, corpus_id=corpus_id)
    topic_rows = session.execute(
        statements.with_only_columns(
            SourceStatement.topic,
            SourceStatement.id,
        )
        .where(
            statements.selected_columns.project_code.in_(projects),
            SourceStatement.topic.in_(topics),
            SourceStatement.valid_from <= day,
            (SourceStatement.valid_until.is_(None) | (SourceStatement.valid_until >= day)),
        )
        .order_by(SourceStatement.id)
    ).all()
    return {
        topic: _fingerprint(
            (
                clauses,
                index_state,
                [id_ for kind, id_ in topic_rows if topic == kind],
                active[topic],
            )
        )
        for topic in topics
    }


def _asset_inputs(session, actor, projects, manifest, card):
    from app.modules.diagnosis.execution_tools import assessed_assets

    fields = [(project, sorted(readable_fields(session, actor, project))) for project in projects]
    assets = assessed_assets(card)
    catalog = (
        [
            (
                project,
                list_asset_versions(
                    session,
                    actor,
                    project,
                    allow_quality_only=bool(manifest and manifest["kind"] == "anomaly"),
                ),
            )
            for project in projects
        ]
        if not manifest
        else []
    )
    preview = (
        [
            tuple(row)
            for row in session.execute(
                select(configs)
                .where(configs.c.asset_code.in_(assets))
                .order_by(configs.c.asset_code)
            )
        ]
        if "preview" in card.expected_outputs
        else []
    )
    return {
        "catalog": _fingerprint((manifest, fields, catalog)),
        "preview": _fingerprint((manifest, fields, preview)),
        "quality": _fingerprint((manifest, fields, RULE_VERSION)),
        "statistics": _fingerprint((manifest, fields)),
    }


def authority(session, task):
    intake = session.get(Intake, task.intake_id)
    version = session.get(RequirementVersion, task.requirement_version_id)
    if intake is None or version is None:
        raise not_found()
    actor = intake.owner_id
    versioning.owned_requirement(session, actor, version.requirement_id)
    versioning.require_version(session, actor, version, write=True)
    if versioning.latest_version(session, actor, version.requirement_id).id != version.id:
        raise IdentityError("requirement_version_changed", "需求已有新版，请提交新版诊断", 409)
    return actor, version


def evaluation_corpus_id(session, task):
    return session.scalar(
        select(QuestionSession.evaluation_corpus_id)
        .join(Intake, Intake.qa_session_id == QuestionSession.id)
        .where(Intake.id == task.intake_id)
    )


def capture_inputs(session, actor, version, task):
    projects = sorted(version.project_codes)
    card = versioning.card_for(version)
    manifest = (
        read_manifest(session, actor, projects, version.data_batch_id)
        if version.data_batch_id
        else None
    )
    corpus_id = evaluation_corpus_id(session, task)
    if corpus_id is not None:
        from app.modules.evaluation.corpus import require_replayable

        require_replayable(session, actor, corpus_id, projects)
    knowledge = _knowledge_inputs(session, actor, projects, corpus_id)
    assets = _asset_inputs(session, actor, projects, manifest, card)
    if (task.progress.get(CONFIG_KEY) or {}).get("graph_version") in {
        DOMAIN_GRAPH,
        COMM_GRAPH,
        REVISION_GRAPH,
    }:
        # Newly restricted template fields may have been implicit before registration.
        # The list of explicit grants alone would not detect that transition.
        sensitive = (
            session.execute(
                select(ProjectField.project_code, ProjectField.code)
                .where(
                    ProjectField.project_code.in_(projects),
                    ProjectField.sensitivity == "restricted",
                )
                .order_by(ProjectField.project_code, ProjectField.code)
            )
            .tuples()
            .all()
        )
        pins = (
            [(name, item["version"]) for name, item in manifest["assets"].items()]
            if manifest
            else []
        )
        c = catalogs.c
        field_catalogs = session.execute(
            select(c.asset, c.version, c.project_code, c.data)
            .where(c.project_code.in_(projects), tuple_(c.asset, c.version).in_(pins))
            .order_by(c.asset, c.version, c.project_code)
        )
        policy = _fingerprint(
            ([tuple(row) for row in sensitive], [tuple(row) for row in field_catalogs])
        )
        assets = {name: _fingerprint((value, policy)) for name, value in assets.items()}
    if (task.progress.get(CONFIG_KEY) or {}).get("graph_version") in {COMM_GRAPH, REVISION_GRAPH}:
        from app.modules.governance.rules_service import load_published_rules

        # A change to the applicable constraint set invalidates outstanding requests.
        day = session.scalar(select(cast(func.timezone("Asia/Shanghai", func.now()), Date)))
        assets["constraints"] = _fingerprint(
            (day, [str(rule.id) for rule in load_published_rules(session)])
        )
    return {
        "solutions": knowledge["capability"],
        "compliance": knowledge["access"],
        **assets,
        "clarifications": _fingerprint(
            [item["reply"] for item in task.clarifications if item["reply"]]
        ),
        "model": _fingerprint(bool(os.environ.get("DEEPSEEK_API_KEY"))),
    }


def _failed(retryable=False) -> ToolResult:
    return ToolResult(
        status="failed",
        scope=ToolScope(),
        retryable=retryable,
        limitations=["核验工具暂时不可用" if retryable else "核验工具执行失败"],
    )


def transient(error: SQLAlchemyError) -> bool:
    original = getattr(error, "orig", None)
    state = getattr(original, "sqlstate", None)
    return isinstance(error, OperationalError) and (
        error.connection_invalidated
        or state is None
        or state.startswith("08")
        or state in {"40001", "40P01", "55P03", "57014", "57P01", "57P02", "57P03"}
    )


@dataclass(frozen=True)
class DurableExecution:
    task_id: UUID
    generation: int
    inputs: dict
    lease: UUID

    def verify(self, session, *, lock=False):
        task = session.get(
            DiagnosisTask, self.task_id, with_for_update=lock, populate_existing=True
        )
        if (
            task is None
            or task.state != "running"
            or task.execution_generation != self.generation
            or task.execution_lease != self.lease
        ):
            raise IdentityError("task_state_changed", "当前诊断已停止派发", 409)
        return task, *authority(session, task)

    def check_inputs(self, session, task, actor, version):
        if capture_inputs(session, actor, version, task) != self.inputs:
            raise IdentityError(
                "diagnosis_inputs_changed", "可用资料或使用权限已变化，请重新核对", 409
            )

    def dispatch_guard(self, connection):
        # Hold the same task-row lock used by cancel until the ledger intent commits.
        current = connection.execute(
            "SELECT state, execution_generation, execution_lease FROM diagnosis_task "
            "WHERE id = %s FOR UPDATE",
            (self.task_id,),
        ).fetchone()
        if current != ("running", self.generation, self.lease):
            raise IdentityError("task_state_changed", "当前诊断已停止派发", 409)

    def plan_id(
        self, expert, default=None, *, graph_version=None, subtask=None, step=None, snapshot=None
    ):
        if graph_version is not None:
            if (
                default is not None
                or not subtask
                or type(step) is not int
                or step < 0
                or snapshot is None
            ):
                raise ValueError("Missing decision identity")
            key = _fingerprint(
                (
                    graph_version,
                    expert,
                    subtask,
                    step,
                    snapshot,
                    self.inputs[expert],
                    self.inputs["clarifications"],
                    self.inputs["model"],
                )
            )
            return uuid5(self.task_id, f"agent-decision:{key}")
        # Model plans use the confirmed request, default tools and accepted replies.
        key = _fingerprint(
            (
                expert,
                default.model_dump(mode="json"),
                self.inputs["clarifications"],
                self.inputs["model"],
            )
        )
        return uuid5(self.task_id, f"model-plan:{key}")

    def retry_progress(self, attempt, _reason):
        with session_scope() as session:
            task, _, _ = self.verify(session, lock=True)
            progress.append(
                session, task, progress.Retry(attempt=attempt, reason="temporary_failure")
            )

    def call(self, expert, call, target, round_number, execute, *, knowledge_calls=None):
        domain = expert if call.tool == "knowledge" else call.tool
        if domain in EXTRA_TOOLS:
            domain = "catalog"
        key = _fingerprint(
            (
                round_number,
                expert,
                call.model_dump(mode="json"),
                target.model_dump(mode="json") if target else None,
                self.inputs[domain],
            )
        )
        if knowledge_calls is not None and key not in knowledge_calls:
            knowledge_calls[key] = expert
        while True:
            ready = self._prepare_call(key)
            if isinstance(ready, ToolResult):
                return ready
            if isinstance(ready, float):
                sleep(min(ready, 0.5))
                continue
            if (result := self._execute_call(key, expert, call, execute)) is not None:
                return result

    def _prepare_call(self, key):
        with session_scope() as session:
            task, actor, version = self.verify(session, lock=True)
            self.check_inputs(session, task, actor, version)
            row = session.get(DiagnosisCall, (self.task_id, key), with_for_update=True)
            if row is None:
                session.add(
                    DiagnosisCall(
                        task_id=self.task_id, call_key=key, attempt=1, dispatched=True, result={}
                    )
                )
            elif row.dispatched:
                # The local result and its side effects commit together.
                return None
            elif row.retry_at is None:
                return ToolResult.model_validate(row.result)
            else:
                delay = (
                    row.retry_at - session.scalar(select(func.clock_timestamp()))
                ).total_seconds()
                if delay > 0:
                    return delay
                row.attempt += 1
                row.dispatched = True
                row.retry_at = None

    def _execute_call(self, key, expert, call, execute):
        with session_scope() as session:
            task, actor, version = self.verify(session)
            try:
                with session.begin_nested():
                    result = execute(session, actor, version)
            except SQLAlchemyError as error:
                result = _failed(transient(error))
            self.check_inputs(session, task, actor, version)
            task = session.get(
                DiagnosisTask, self.task_id, with_for_update=True, populate_existing=True
            )
            if task is None or task.execution_lease != self.lease:
                raise IdentityError("task_state_changed", "诊断执行名额已转交", 409)
            row = session.get(DiagnosisCall, (self.task_id, key), with_for_update=True)
            row.result = result.model_dump(mode="json")
            row.dispatched = False
            if result.retryable and row.attempt < 3:
                seconds = TOOL_BACKOFF[row.attempt - 1] + uniform(0, 1)
                row.retry_at = session.scalar(select(func.clock_timestamp())) + timedelta(
                    seconds=seconds
                )
                if task.state == "running":
                    progress.append(
                        session,
                        task,
                        progress.Retry(attempt=row.attempt + 1, reason="temporary_failure"),
                    )
                return None
            if task.execution_generation == self.generation:
                progress.append(
                    session,
                    task,
                    progress.Tool(
                        expert=expert,
                        tool="assets"
                        if call.tool in {"preview", "catalog"} | EXTRA_TOOLS
                        else call.tool,
                        status=result.status,
                        evidence=[
                            ref
                            for ref in result.evidence_refs
                            if isinstance(ref, progress.ClauseRef)
                        ][:12],
                    ),
                )
            return result
