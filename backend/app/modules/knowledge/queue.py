import logging
import os
from pathlib import PurePosixPath

import httpx2
from sqlalchemy import select
from sqlalchemy.exc import StatementError
from sqlalchemy.orm import Session

from app.database import get_engine, session_scope
from app.modules.knowledge.formats import VISUAL_TYPES, ParseRejected, inspect_payload
from app.modules.knowledge.models import KnowledgeRegion, KnowledgeVersion
from app.modules.knowledge.structure import build_regions
from app.modules.operations.recovery_state import model_available
from app.modules.operations.schema import LOCK_KEY
from app.modules.resources.models import DocumentVersion
from app.modules.resources.service import read_blob
from app.modules.resources.storage import configured_store

PARSE_LOCK = 402
MAX_INTERRUPTED_ATTEMPTS = 2
logger = logging.getLogger(__name__)


class ParserUnavailable(RuntimeError):
    pass


def _parse_visual(version, payload):
    if not model_available("visual_parse"):
        raise ParserUnavailable("恢复后的 Docling 和 RapidOCR 权重须先通过校验")
    base_url = os.environ.get("CXO_MODEL_SERVICE_URL", "http://model-svc:8001")
    with httpx2.Client(timeout=httpx2.Timeout(1800, connect=5), trust_env=False) as client:
        response = client.post(
            f"{base_url.rstrip('/')}/v1/parse/knowledge",
            content=payload,
            headers={"Content-Type": version.media_type},
        )
    if response.status_code == 422:
        raise ParseRejected("文件无法打开或超出格式上限，请核对格式后重新导入")
    if response.status_code == 404:
        raise ParserUnavailable("未启用本地 Docling＋RapidOCR 服务，启用后可重试解析")
    response.raise_for_status()
    result = response.json()["value"]
    if result["source_sha256"] != version.blob_digest:
        raise ValueError("Model service returned mismatched source metadata")
    if not isinstance(result["regions"], list) or not isinstance(result["dependencies"], dict):
        raise ValueError("Model service returned malformed parse data")
    return build_regions(result["regions"], result["dependencies"])


def _parse_version(version, payload):
    if PurePosixPath(version.filename).suffix.lower() in VISUAL_TYPES:
        return _parse_visual(version, payload)
    return build_regions(inspect_payload(version.filename, payload))


def process_next():
    """Process one committed job. PostgreSQL arbitrates across worker replicas."""
    engine = get_engine()
    with engine.begin() as locked:
        if not locked.exec_driver_sql(
            "SELECT pg_try_advisory_xact_lock(%s, %s)", (LOCK_KEY, PARSE_LOCK)
        ).scalar_one():
            return False
        with session_scope(engine) as claim:
            version = claim.scalar(
                select(KnowledgeVersion)
                .where(KnowledgeVersion.parse_state.in_(("queued", "processing")))
                .order_by(
                    (KnowledgeVersion.parse_state == "processing").desc(),
                    KnowledgeVersion.imported_at,
                    KnowledgeVersion.id,
                )
                .limit(1)
                .with_for_update()
            )
            if version is None:
                return False
            if version.attempts >= MAX_INTERRUPTED_ATTEMPTS:
                version.parse_state = "failed"
                version.parse_message = "解析多次中断，请检查原件或解析服务后重试"
                version.revision += 1
                return True
            version.parse_state = "processing"
            version.parse_message = None
            version.attempts += 1
            version_id = version.id

        with Session(locked) as session, session.begin():
            version = session.get(KnowledgeVersion, version_id)
            original = session.get(DocumentVersion, version_id)
            try:
                payload = read_blob(session, configured_store(), original.blob_digest)
                regions = _parse_version(original, payload)
                if any(region["text"].strip() for region in regions):
                    with session.begin_nested():
                        session.add_all(
                            KnowledgeRegion(
                                version_id=version_id,
                                id=region["id"],
                                position=index,
                                source=region,
                            )
                            for index, region in enumerate(regions)
                        )
                        session.flush()
                    version.parse_state = "ready"
                else:
                    version.parse_state = "no_result"
                    version.parse_message = "解析完成，未提取到文字或表格"
            except ParseRejected as error:
                version.parse_state = "rejected"
                version.parse_message = str(error)
            except ParserUnavailable as error:
                version.parse_state = "failed"
                version.parse_message = str(error)
            except StatementError as error:
                if getattr(error, "connection_invalidated", False):
                    raise
                logger.warning("Knowledge result could not be stored for %s", version_id)
                version.parse_state = "failed"
                version.parse_message = "解析结果无法保存，请检查原件或解析服务后重试"
            except Exception as error:
                logger.warning(
                    "Knowledge parsing failed for %s (%s)", version_id, type(error).__name__
                )
                version.parse_state = "failed"
                version.parse_message = "解析服务或原件读取发生故障，请重试"
            version.revision += 1
        return True
