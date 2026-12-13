from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import uuid4

from sqlalchemy import func, select

from app.modules.identity.access import (
    can_access_project,
    has_permission,
    project_scope,
    readable_field_scope,
    readable_fields,
)
from app.modules.identity.audit import record
from app.modules.identity.errors import IdentityError, invalid_input, not_found
from app.modules.identity.models import ProjectGrant
from app.modules.knowledge.formats import KNOWLEDGE_BYTES, ParseRejected, inspect_file
from app.modules.knowledge.models import KnowledgeDocument, KnowledgeRegion, KnowledgeVersion
from app.modules.resources.models import KNOWLEDGE_VISIBILITY, Document, DocumentVersion
from app.modules.resources.service import media_type_for_filename, save_blob
from app.modules.resources.storage import configured_store


@dataclass(frozen=True)
class KnowledgeSource:
    document: Document
    original: DocumentVersion
    version: KnowledgeVersion
    state: KnowledgeDocument


def require_publisher(session, actor_id, project_code=None, *, write=False):
    if not has_permission(session, actor_id, "publish_knowledge") or (
        project_code is not None
        and not can_access_project(session, actor_id, project_code, write=write)
    ):
        raise not_found()


def import_batch(session, actor_id, project, files, document_id, *, system_code=None, fields=None):
    require_publisher(session, actor_id, project, write=True)
    system_code = system_code.lower() if system_code else None
    document = state = None
    if document_id:
        if len(files) != 1:
            raise invalid_input("追加版本时请选择一个文件")
        state = session.get(KnowledgeDocument, document_id, with_for_update=True)
        document = session.get(Document, document_id)
        if state is None or document is None or document.project_code != project:
            raise not_found()
        latest = session.scalar(
            select(DocumentVersion)
            .where(
                DocumentVersion.document_id == document_id,
            )
            .order_by(DocumentVersion.version_no.desc())
            .limit(1)
        )
        require_source_fields(session, actor_id, document, latest)
        if fields is None:
            fields = latest.required_fields
        if system_code is None:
            system_code = session.get(KnowledgeVersion, latest.id).system_code
    required_fields = sorted(set(fields or []))
    if required_fields and not set(required_fields) <= readable_fields(session, actor_id, project):
        raise not_found()

    inputs = []
    for file in files:
        media_type = media_type_for_filename(file.filename or "")
        try:
            inspect_file(file.filename, file.file, knowledge=True, preflight=True)
        except ParseRejected as error:
            raise invalid_input(f"{file.filename}：{error}") from None
        inputs.append((file, media_type))

    store = configured_store()
    batch = uuid4()
    versions = []
    for file, media_type in inputs:
        target = document or Document(owner_id=actor_id, project_code=project)
        if document is None:
            session.add(target)
            session.flush()
            target_state = KnowledgeDocument(id=target.id)
            session.add(target_state)
            version_no = 1
        else:
            target_state = state
            version_no = latest.version_no + 1
        blob = save_blob(session, store, file.file, max_bytes=KNOWLEDGE_BYTES)
        original = DocumentVersion(
            document_id=target.id,
            version_no=version_no,
            filename=file.filename,
            media_type=media_type,
            blob_digest=blob.digest,
            visibility=KNOWLEDGE_VISIBILITY,
            required_fields=required_fields,
        )
        session.add(original)
        session.flush()
        version = KnowledgeVersion(
            id=original.id, batch_id=batch, imported_by=actor_id, system_code=system_code
        )
        session.add(version)
        versions.append(KnowledgeSource(target, original, version, target_state))
    session.flush()
    return [version_view(source) for source in versions]


def version_view(source):
    document, original, version = source.document, source.original, source.version
    return {
        "id": version.id,
        "document_id": document.id,
        "project_code": document.project_code,
        "batch_id": version.batch_id,
        "version_no": original.version_no,
        "filename": original.filename,
        "sha256": original.blob_digest,
        "parse_state": version.parse_state,
        "parse_message": version.parse_message,
        "revision": version.revision,
        "current": original.version_no == source.state.current_version_no,
        "system_code": version.system_code,
    }


def list_versions(session, actor_id, project_code):
    require_publisher(session, actor_id, project_code)
    return [
        version_view(KnowledgeSource(*row))
        for row in session.execute(
            select(Document, DocumentVersion, KnowledgeVersion, KnowledgeDocument)
            .join(KnowledgeDocument, KnowledgeDocument.id == Document.id)
            .join(DocumentVersion, DocumentVersion.document_id == Document.id)
            .join(KnowledgeVersion, KnowledgeVersion.id == DocumentVersion.id)
            .where(Document.project_code == project_code, _readable_source_fields(actor_id))
            .order_by(KnowledgeVersion.imported_at.desc(), KnowledgeVersion.id.desc())
        )
    ]


def get_version(session, actor_id, version_id, *, write=False):
    version = session.get(KnowledgeVersion, version_id)
    if version is None:
        raise not_found()
    original = session.get(DocumentVersion, version_id)
    document = session.get(Document, original.document_id)
    state = session.get(KnowledgeDocument, document.id, with_for_update=write)
    if state is None:
        raise not_found()
    require_publisher(session, actor_id, document.project_code, write=write)
    require_source_fields(session, actor_id, document, original)
    if write:
        session.refresh(version, with_for_update=True)
    return KnowledgeSource(document, original, version, state)


def _regions(session, version_id):
    return list(
        session.scalars(
            select(KnowledgeRegion)
            .where(KnowledgeRegion.version_id == version_id)
            .order_by(KnowledgeRegion.position)
        )
    )


def _published(region):
    return region.published_at is not None and region.disabled_at is None


def detail(session, source):
    regions = _regions(session, source.version.id)
    return version_view(source) | {
        "regions": [
            region.source
            | {
                "verification": region.verification,
                "state": "disabled"
                if region.disabled_at
                else "published"
                if _published(region)
                else "verified"
                if region.verification
                else "needs_review",
            }
            for region in regions
        ]
    }


def _conflict(message):
    return IdentityError("knowledge_conflict", message, 409)


def _check_revision(version, revision):
    if version.revision != revision:
        raise _conflict("资料状态已变化，请刷新后再操作")


def evaluation_index_lock(version_id):
    return func.hashtextextended(f"evaluation-index:{version_id}", 0)


def require_index_editable(session, version_id):
    key = evaluation_index_lock(version_id)
    if not session.scalar(select(func.pg_try_advisory_xact_lock(key))):
        raise _conflict("该版本正在验收窗口内，当前不能修改其索引范围")


def verify(session, actor_id, version_id, region_id, data):
    source = get_version(session, actor_id, version_id, write=True)
    version = source.version
    _check_revision(version, data.revision)
    regions = {region.id: region for region in _regions(session, version.id)}
    region = regions.get(region_id)
    if region is None:
        raise not_found()
    if region.published_at is not None:
        raise _conflict("曾发布的条款需要导入新版本后校正")
    references = {entry["id"]: entry for entry in region.source["references"]}
    if not set(data.targets) <= references.keys():
        raise invalid_input("引用提示已变化，请刷新后核对")
    if data.text is not None and (not data.text.strip() or "\x00" in data.text):
        raise invalid_input("请填写核实后的条款或表格正文")
    if data.text is None and (region.source["issues"] or not region.source["text"].strip()):
        raise invalid_input("请对照原件填写核实后的条款或表格正文")
    dependencies = set(data.dependencies) | set(region.source["parser_dependencies"])
    targets = {}
    for key, reference in references.items():
        if key in data.targets or reference["target_id"] is not None:
            target = data.targets.get(key, reference["target_id"])
            if target == region.id:
                raise invalid_input("请将引用定位到其他区域，或确认该引用无需依赖")
            targets[key] = target
            if target is not None:
                dependencies.add(target)
    if not dependencies <= regions.keys() or region.id in data.dependencies:
        raise invalid_input("必要依赖必须是同一版本的其他条款或附表")
    origin = (region.verification or {}).get("source_origin")
    if "source_origin" in data.model_fields_set:
        origin = data.source_origin.lower() if data.source_origin else None
    require_index_editable(session, version_id)
    region.verification = {
        "text": data.text,
        "targets": targets,
        "dependencies": sorted(dependencies),
        "manual_dependencies": sorted(set(data.dependencies)),
        "unresolved": sorted(references.keys() - targets.keys()),
        **({"source_origin": origin} if origin else {}),
    }
    version.revision += 1
    record(
        session,
        actor_id,
        "knowledge.verify",
        "knowledge_version",
        version.id,
        "对照原件核实",
        after={"region_id": region.id, "revision": version.revision},
    )
    return version_view(source)


def change_publication(session, actor_id, version_id, data, *, enabled):
    source = get_version(session, actor_id, version_id, write=True)
    version = source.version
    _check_revision(version, data.revision)
    if version.parse_state != "ready":
        raise _conflict("只有解析完成并产出内容的资料可以发布")
    regions = {region.id: region for region in _regions(session, version.id)}
    selected = set(data.region_ids)
    if not selected <= regions.keys():
        raise not_found()
    active = {key for key, region in regions.items() if _published(region)}
    if enabled:
        available = active | selected
        for key in selected:
            verified = regions[key].verification
            if (
                not verified
                or verified["unresolved"]
                or not set(verified["dependencies"]) <= available
            ):
                raise _conflict(
                    f"{regions[key].source['label'] or key}仍待核实或有必要依赖尚未发布"
                )
        changed = selected - active
        if changed:
            require_index_editable(session, version_id)
        if (
            source.state.current_version_no is None
            or source.original.version_no > source.state.current_version_no
        ):
            source.state.current_version_no = source.original.version_no
    else:
        changed = selected & active
        while True:
            dependents = {
                key
                for key in active - changed
                if changed.intersection(regions[key].verification["dependencies"])
            }
            if not dependents:
                break
            changed.update(dependents)
    now = datetime.now(UTC)
    for key in changed:
        region = regions[key]
        if enabled:
            region.published_at = region.published_at or now
            region.disabled_at = None
        else:
            region.disabled_at = now
    if changed:
        version.revision += 1
        action = "publish" if enabled else "disable"
        record(
            session,
            actor_id,
            f"knowledge.{action}",
            "knowledge_version",
            version.id,
            "管理条款发布范围",
            after={"region_ids": sorted(changed), "revision": version.revision},
        )
    return version_view(source) | {"changed_region_ids": sorted(changed)}


def retry(session, actor_id, version_id, revision):
    source = get_version(session, actor_id, version_id, write=True)
    version = source.version
    _check_revision(version, revision)
    if version.parse_state not in {"failed", "no_result"}:
        raise _conflict("只有解析故障或无结果的资料可以重试")
    version.parse_state = "queued"
    version.parse_message = None
    version.attempts = 0
    version.revision += 1
    return version_view(source)


def require_source_fields(session, actor_id, document, original):
    if original.required_fields and not set(original.required_fields) <= readable_fields(
        session, actor_id, document.project_code
    ):
        raise not_found()


def _readable_source_fields(actor_id):
    required = func.unnest(DocumentVersion.required_fields).table_valued("code").render_derived()
    readable = readable_field_scope(actor_id, Document.project_code).correlate(Document)
    missing = select(1).select_from(required).where(required.c.code.not_in(readable))
    return ~missing.exists()


def live_sources(*, current=True):
    source = KnowledgeRegion.source
    verification = KnowledgeRegion.verification
    query = (
        select(
            DocumentVersion.id.label("version_id"),
            DocumentVersion.document_id,
            DocumentVersion.version_no,
            DocumentVersion.filename,
            Document.project_code,
            KnowledgeVersion.system_code,
            KnowledgeRegion.id,
            KnowledgeRegion.position,
            source["kind"].astext.label("kind"),
            source["label"].astext.label("label"),
            func.coalesce(verification["text"].astext, source["text"].astext).label("text"),
            source["pages"].label("pages"),
            source["locations"].label("locations"),
            verification["dependencies"].label("dependencies"),
            verification["source_origin"].astext.label("source_origin"),
        )
        .select_from(DocumentVersion)
        .join(Document, Document.id == DocumentVersion.document_id)
        .join(KnowledgeDocument, KnowledgeDocument.id == Document.id)
        .join(KnowledgeVersion, KnowledgeVersion.id == DocumentVersion.id)
        .join(KnowledgeRegion, KnowledgeRegion.version_id == DocumentVersion.id)
        .where(
            DocumentVersion.visibility == KNOWLEDGE_VISIBILITY,
            KnowledgeRegion.published_at.is_not(None),
            KnowledgeRegion.disabled_at.is_(None),
        )
    )
    return (
        query.where(KnowledgeDocument.current_version_no == DocumentVersion.version_no)
        if current
        else query
    )


def published_scope(actor_id, *, current=True, corpus_id=None):
    """Return only authorized, current and verified text for retrieval and citations."""
    projects = project_scope(actor_id).with_only_columns(ProjectGrant.project_code)
    result = live_sources(current=current if corpus_id is None else False).where(
        Document.project_code.in_(projects), _readable_source_fields(actor_id)
    )
    if corpus_id is None:
        return result
    from app.modules.evaluation.corpus import digest
    from app.modules.evaluation.models import Corpus, CorpusRegion
    from app.modules.identity.models import PermissionGrant

    permission = select(PermissionGrant.id).where(
        PermissionGrant.account_id == actor_id,
        PermissionGrant.permission == "start_evaluation",
        PermissionGrant.revoked_at.is_(None),
    )
    required = func.unnest(DocumentVersion.required_fields).table_valued("code").render_derived()
    frozen_fields = Corpus.readable_scope[Document.project_code]["fields"]
    missing_frozen_field = (
        select(1)
        .select_from(required)
        .where(frozen_fields.bool_op("?")(required.c.code).is_not(True))
        .correlate(Corpus, Document, DocumentVersion)
    )
    matches = (
        select(1)
        .select_from(CorpusRegion)
        .join(Corpus, Corpus.id == CorpusRegion.corpus_id)
        .where(
            Corpus.id == corpus_id,
            Corpus.actor_id == actor_id,
            CorpusRegion.version_id == DocumentVersion.id,
            CorpusRegion.region_id == KnowledgeRegion.id,
            CorpusRegion.revision == KnowledgeVersion.revision,
            CorpusRegion.text_hash == digest(result.selected_columns.text),
            Corpus.readable_scope.bool_op("?")(Document.project_code),
            ~missing_frozen_field.exists(),
        )
        .correlate(DocumentVersion, KnowledgeVersion, KnowledgeRegion, Document)
    )
    return result.where(
        permission.exists(),
        matches.exists(),
    )


def published_clauses(session, actor_id, document_id, version_no, region_id=None):
    query = published_scope(actor_id, current=False).where(
        DocumentVersion.document_id == document_id,
        DocumentVersion.version_no == version_no,
    )
    if region_id is not None:
        query = query.where(KnowledgeRegion.id == region_id)
    rows = session.execute(query.order_by(KnowledgeRegion.position)).mappings().all()
    if not rows:
        raise not_found()
    return [dict(row) for row in rows]
