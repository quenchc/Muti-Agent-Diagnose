from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request
from pydantic import Field
from python_multipart.exceptions import MultipartParseError
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser

from app.modules.identity.api import PREFIX, Payload, _operation, require_same_origin
from app.modules.identity.errors import IdentityError, invalid_input, not_found
from app.modules.knowledge import pipeline, search, service, terminology
from app.modules.knowledge.citations import DocumentCitations
from app.modules.knowledge.formats import KNOWLEDGE_BYTES, KNOWLEDGE_FILES, KNOWLEDGE_TOTAL, MIB
from app.modules.knowledge.models import KnowledgeRegion
from app.modules.models.context_budget import MAX_SEGMENTS, MAX_TOKENS
from app.modules.resources.api import ProjectCode, Revision, _download
from app.modules.resources.models import DocumentVersion

router = APIRouter(prefix=PREFIX, dependencies=[Depends(require_same_origin)])
ADMIN = "/admin/knowledge"
RegionId = Annotated[str, Field(pattern=r"^r[1-9][0-9]*$", max_length=16)]
SystemCode = Annotated[str, Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,79}$")]


class Verification(Payload):
    revision: Revision
    text: str | None = None
    targets: dict[str, RegionId | None] = Field(default_factory=dict, max_length=10_000)
    dependencies: Annotated[list[RegionId], Field(max_length=10_000)] = Field(default_factory=list)
    source_origin: SystemCode | None = None


class Publication(Payload):
    revision: Revision
    region_ids: Annotated[list[RegionId], Field(min_length=1, max_length=10_000)]


class Retry(Payload):
    revision: Revision


TermText = Annotated[str, Field(min_length=1, max_length=160)]


class TermEntry(Payload):
    region_id: RegionId
    canonical: TermText
    aliases: Annotated[list[TermText], Field(min_length=1, max_length=24)]
    system_name: TermText
    quote: Annotated[str, Field(min_length=1, max_length=2_000)]
    quote_start: Annotated[int | None, Field(ge=0)] = None


class CandidateQuery(Payload):
    query: Annotated[str, Field(min_length=1, max_length=2_000)]
    project_codes: list[ProjectCode] = Field(default_factory=list, max_length=50)
    context_project_codes: list[ProjectCode] = Field(default_factory=list, max_length=50)
    system_code: SystemCode | None = None
    context_system_code: SystemCode | None = None
    context_project_code: ProjectCode | None = None
    channel: Literal["keyword", "vector", "both"] = "both"


class RetrievalQuery(CandidateQuery):
    channel: Literal["both"] = "both"
    neighbors: bool = True
    max_segments: Annotated[int, Field(ge=1, le=MAX_SEGMENTS)] = MAX_SEGMENTS
    max_tokens: Annotated[int, Field(ge=1, le=MAX_TOKENS)] = MAX_TOKENS


class ImportTooLarge(MultiPartException):
    pass


class BatchParser(MultiPartParser):
    def on_part_begin(self):
        self.part_bytes = 0
        super().on_part_begin()

    def on_part_data(self, data, start, end):
        self.part_bytes += end - start
        if self.part_bytes > KNOWLEDGE_BYTES:
            raise ImportTooLarge("知识库单文件不得超过 50 MiB，请拆分后重新上传")
        super().on_part_data(data, start, end)


async def _bounded_stream(request):
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > KNOWLEDGE_TOTAL + MIB:
            raise ImportTooLarge("知识库单批文件合计不得超过 500 MiB，请分批上传")
        yield chunk


@router.post(ADMIN + "/batches", status_code=201)
async def import_batch(
    request: Request,
    project_code: ProjectCode | None = None,
    document_id: UUID | None = None,
    system_code: SystemCode | None = None,
    required_fields: Annotated[list[ProjectCode] | None, Query(max_length=100)] = None,
):
    def authorize():
        with _operation(request) as (session, actor):
            if project_code is None:
                raise invalid_input("请选择知识资料所属项目")
            service.require_publisher(session, actor.id, project_code, write=True)

    await run_in_threadpool(authorize)
    if request.headers.get("content-type", "").split(";", 1)[0] != "multipart/form-data":
        raise invalid_input("请使用文件批次上传")
    parser = BatchParser(
        request.headers, _bounded_stream(request), max_files=KNOWLEDGE_FILES, max_fields=0
    )
    form = None
    try:
        form = await parser.parse()
    except ImportTooLarge as error:
        raise IdentityError("knowledge_limit", str(error), 413) from None
    except (MultiPartException, MultipartParseError) as error:
        if "Too many files" in str(error):
            raise IdentityError(
                "knowledge_limit", "知识库每批最多 50 个文件，请分批上传", 413
            ) from None
        raise invalid_input("无法读取上传批次，请重新选择文件") from None
    finally:
        # Starlette closes staged files for its multipart exceptions. A client disconnect may
        # interrupt parsing before it has returned a FormData object to manage the files.
        if form is None:
            for staged in parser._files_to_close_on_error:
                staged.close()

    try:
        files = [
            file
            for key, file in form.multi_items()
            if key == "files" and isinstance(file, UploadFile)
        ]
        if not files or len(files) != len(form.multi_items()):
            raise invalid_input("请选择要导入的文件")
        if sum(file.size for file in files) > KNOWLEDGE_TOTAL:
            raise IdentityError(
                "knowledge_limit", "知识库单批文件合计不得超过 500 MiB，请分批上传", 413
            )

        def save():
            with _operation(request, admin_write=True) as (session, actor):
                return service.import_batch(
                    session,
                    actor.id,
                    project_code,
                    files,
                    document_id,
                    system_code=system_code,
                    fields=required_fields,
                )

        return await run_in_threadpool(save)
    finally:
        await form.close()


@router.get(ADMIN + "/versions")
def list_versions(request: Request, project_code: ProjectCode):
    with _operation(request) as (session, actor):
        return service.list_versions(session, actor.id, project_code)


@router.get(ADMIN + "/versions/{version_id}")
def detail(request: Request, version_id: UUID):
    with _operation(request) as (session, actor):
        return service.detail(session, service.get_version(session, actor.id, version_id))


@router.get(ADMIN + "/versions/{version_id}/original")
def original(request: Request, version_id: UUID):
    with _operation(request) as (session, actor):
        version = service.get_version(session, actor.id, version_id).original
        return _download(session, version.blob_digest, version.filename, version.media_type)


@router.patch(ADMIN + "/versions/{version_id}/regions/{region_id}")
def verify(request: Request, version_id: UUID, region_id: RegionId, data: Verification):
    with _operation(request, admin_write=True) as (session, actor):
        return service.verify(session, actor.id, version_id, region_id, data)


@router.post(ADMIN + "/versions/{version_id}/retry")
def retry(request: Request, version_id: UUID, data: Retry):
    with _operation(request, admin_write=True) as (session, actor):
        return service.retry(session, actor.id, version_id, data.revision)


@router.get(ADMIN + "/versions/{version_id}/terms")
def list_terms(request: Request, version_id: UUID):
    with _operation(request) as (session, actor):
        return terminology.list_terms(session, actor.id, version_id)


@router.post(ADMIN + "/versions/{version_id}/terms", status_code=201)
def add_term(request: Request, version_id: UUID, data: TermEntry):
    with _operation(request, admin_write=True) as (session, actor):
        return terminology.add_term(session, actor.id, version_id, data)


@router.delete(ADMIN + "/versions/{version_id}/terms/{term_id}", status_code=204)
def disable_term(request: Request, version_id: UUID, term_id: UUID):
    with _operation(request, admin_write=True) as (session, actor):
        terminology.disable_term(session, actor.id, version_id, term_id)


@router.post(ADMIN + "/versions/{version_id}/{action}")
def change_publication(
    request: Request, version_id: UUID, action: Literal["publish", "disable"], data: Publication
):
    with _operation(request, admin_write=True) as (session, actor):
        return service.change_publication(
            session, actor.id, version_id, data, enabled=action == "publish"
        )


@router.post("/knowledge/search")
def candidates(request: Request, data: CandidateQuery):
    with _operation(request) as (session, actor):
        if not data.query.strip() or "\x00" in data.query:
            raise invalid_input("请提供要检索的问题")
        return search.execute(session, actor.id, data)


@router.post("/knowledge/retrieve")
def retrieve(request: Request, data: RetrievalQuery):
    with _operation(request) as (session, actor):
        if not data.query.strip() or "\x00" in data.query:
            raise invalid_input("请提供要检索的问题")
        return pipeline.execute(session, actor.id, data)


@router.get("/documents/{document_id}/versions/{version_no}/clauses")
@router.get("/documents/{document_id}/versions/{version_no}/clauses/{region_id}")
def read_clauses(
    request: Request, document_id: UUID, version_no: int, region_id: RegionId | None = None
):
    with _operation(request) as (session, actor):
        return service.published_clauses(session, actor.id, document_id, version_no, region_id)


@router.get("/documents/{document_id}/versions/{version_no}/clauses/{region_id}/read")
def read_citation(
    request: Request,
    document_id: UUID,
    version_no: int,
    region_id: RegionId,
    start: Annotated[int, Query(ge=0)] = 0,
    end: Annotated[int | None, Query(ge=1)] = None,
):
    with _operation(request) as (session, actor):
        version_id = session.scalar(
            service.published_scope(actor.id, current=False)
            .with_only_columns(DocumentVersion.id, maintain_column_froms=True)
            .where(
                DocumentVersion.document_id == document_id,
                DocumentVersion.version_no == version_no,
                KnowledgeRegion.id == region_id,
            )
        )
        if version_id is None:
            raise not_found()
        return DocumentCitations(session, actor.id, version_id).read(region_id, start, end)
