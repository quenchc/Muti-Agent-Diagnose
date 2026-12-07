from collections.abc import Iterator, Sequence
from typing import Any
from uuid import UUID

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import (
    WRITES_IDX_MAP,
    BaseCheckpointSaver,
    ChannelVersions,
    Checkpoint,
    CheckpointMetadata,
    CheckpointTuple,
    get_checkpoint_id,
    get_serializable_checkpoint_metadata,
)
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from sqlalchemy import Engine, Integer, LargeBinary, Text, Uuid, column, delete, select, table
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.engine import RowMapping
from sqlalchemy.orm import Session

from app.database import session_scope
from app.modules.diagnosis.execution_types import (
    DiagnosisInput,
    ExpertPlan,
    ExpertResult,
    Observation,
    RoundResult,
)
from app.modules.diagnosis.lookup import LookupGap

_CHECKPOINT_KEY = ("thread_id", "checkpoint_ns", "checkpoint_id")
_CHECKPOINT = table(
    "diagnosis_checkpoint",
    column("task_id", Uuid),
    column("thread_id", Text),
    column("checkpoint_ns", Text),
    column("checkpoint_id", Text),
    column("parent_checkpoint_id", Text),
    column("payload_type", Text),
    column("payload", LargeBinary),
    column("metadata", JSONB),
)
_WRITE = table(
    "diagnosis_checkpoint_write",
    column("task_id", Uuid),
    column("thread_id", Text),
    column("checkpoint_ns", Text),
    column("checkpoint_id", Text),
    column("write_task_id", Text),
    column("write_index", Integer),
    column("task_path", Text),
    column("channel", Text),
    column("payload_type", Text),
    column("payload", LargeBinary),
)


def _config(thread_id: str, namespace: str, checkpoint_id: str) -> RunnableConfig:
    return {
        "configurable": {
            "thread_id": thread_id,
            "checkpoint_ns": namespace,
            "checkpoint_id": checkpoint_id,
        }
    }


def _diagnosis_id(thread_id: str) -> UUID:
    return UUID(thread_id.partition(":")[0])


class PostgresCheckpointSaver(BaseCheckpointSaver[int]):
    """Persist diagnosis graph checkpoints and task writes in PostgreSQL."""

    def __init__(self, engine: Engine | None = None) -> None:
        super().__init__(
            serde=JsonPlusSerializer(
                pickle_fallback=False,
                allowed_msgpack_modules=(
                    DiagnosisInput,
                    ExpertPlan,
                    ExpertResult,
                    LookupGap,
                    Observation,
                    RoundResult,
                ),
            )
        )
        self.engine = engine

    def _load(self, row: RowMapping) -> Any:
        if row["payload_type"] not in {"msgpack", "null", "bytes", "bytearray"}:
            raise ValueError("Unsupported diagnosis checkpoint payload format")
        return self.serde.loads_typed((row["payload_type"], row["payload"]))

    def _load_tuple(self, session: Session, row: RowMapping) -> CheckpointTuple:
        thread_id, namespace, checkpoint_id = (row[key] for key in _CHECKPOINT_KEY)
        parent = row["parent_checkpoint_id"]
        writes = session.execute(
            select(_WRITE)
            .where(
                _WRITE.c.thread_id == thread_id,
                _WRITE.c.checkpoint_ns == namespace,
                _WRITE.c.checkpoint_id == checkpoint_id,
            )
            .order_by(_WRITE.c.task_path.collate("C"), _WRITE.c.write_task_id, _WRITE.c.write_index)
        ).mappings()
        return CheckpointTuple(
            config=_config(thread_id, namespace, checkpoint_id),
            checkpoint=self._load(row),
            metadata=row["metadata"],
            parent_config=_config(thread_id, namespace, parent) if parent is not None else None,
            pending_writes=[
                (write["write_task_id"], write["channel"], self._load(write)) for write in writes
            ],
        )

    def get_tuple(self, config: RunnableConfig) -> CheckpointTuple | None:
        scope = config["configurable"].copy()
        scope.setdefault("checkpoint_ns", "")
        return next(self.list({"configurable": scope}, limit=1), None)

    def list(
        self,
        config: RunnableConfig | None,
        *,
        filter: dict[str, Any] | None = None,
        before: RunnableConfig | None = None,
        limit: int | None = None,
    ) -> Iterator[CheckpointTuple]:
        statement = select(_CHECKPOINT).order_by(_CHECKPOINT.c.checkpoint_id.desc())
        if config is not None:
            scope = config["configurable"]
            statement = statement.where(_CHECKPOINT.c.thread_id == scope["thread_id"])
            if (namespace := scope.get("checkpoint_ns")) is not None:
                statement = statement.where(_CHECKPOINT.c.checkpoint_ns == namespace)
            if checkpoint_id := get_checkpoint_id(config):
                statement = statement.where(_CHECKPOINT.c.checkpoint_id == checkpoint_id)
        if filter:
            statement = statement.where(_CHECKPOINT.c.metadata.contains(filter))
        if before is not None and (before_id := get_checkpoint_id(before)):
            statement = statement.where(_CHECKPOINT.c.checkpoint_id < before_id)
        if limit is not None:
            statement = statement.limit(limit)

        with session_scope(self.engine) as session:
            rows = session.execute(statement).mappings().all()
            checkpoints = [self._load_tuple(session, row) for row in rows]
        return iter(checkpoints)

    def put(
        self,
        config: RunnableConfig,
        checkpoint: Checkpoint,
        metadata: CheckpointMetadata,
        new_versions: ChannelVersions,
    ) -> RunnableConfig:
        scope = config["configurable"]
        thread_id = scope["thread_id"]
        namespace = scope.get("checkpoint_ns", "")
        payload_type, payload = self.serde.dumps_typed(checkpoint)
        # Every checkpoint stores a complete snapshot of its channel values.
        statement = insert(_CHECKPOINT).values(
            task_id=_diagnosis_id(thread_id),
            thread_id=thread_id,
            checkpoint_ns=namespace,
            checkpoint_id=checkpoint["id"],
            parent_checkpoint_id=get_checkpoint_id(config),
            payload_type=payload_type,
            payload=payload,
            metadata=get_serializable_checkpoint_metadata(config, metadata),
        )
        with session_scope(self.engine) as session:
            session.execute(
                statement.on_conflict_do_update(
                    index_elements=_CHECKPOINT_KEY,
                    set_={
                        "payload_type": statement.excluded.payload_type,
                        "payload": statement.excluded.payload,
                        "metadata": statement.excluded.metadata,
                    },
                )
            )
        return _config(thread_id, namespace, checkpoint["id"])

    def put_writes(
        self,
        config: RunnableConfig,
        writes: Sequence[tuple[str, Any]],
        task_id: str,
        task_path: str = "",
    ) -> None:
        if not writes:
            return
        scope = config["configurable"]
        thread_id = scope["thread_id"]
        key = {
            "task_id": _diagnosis_id(thread_id),
            "thread_id": thread_id,
            "checkpoint_ns": scope.get("checkpoint_ns", ""),
            "checkpoint_id": scope["checkpoint_id"],
            "write_task_id": task_id,
            "task_path": task_path,
        }
        params = []
        for index, (channel, value) in enumerate(writes):
            payload_type, payload = self.serde.dumps_typed(value)
            params.append(
                {
                    **key,
                    "write_index": WRITES_IDX_MAP.get(channel, index),
                    "channel": channel,
                    "payload_type": payload_type,
                    "payload": payload,
                }
            )

        # Replays keep completed node writes. LangGraph's control channels may replace their value.
        statement = insert(_WRITE)
        with session_scope(self.engine) as session:
            session.execute(
                statement.on_conflict_do_update(
                    index_elements=(*_CHECKPOINT_KEY, "write_task_id", "write_index"),
                    set_={
                        "task_path": statement.excluded.task_path,
                        "channel": statement.excluded.channel,
                        "payload_type": statement.excluded.payload_type,
                        "payload": statement.excluded.payload,
                    },
                    where=_WRITE.c.write_index < 0,
                ),
                params,
            )

    def delete_thread(self, thread_id: str) -> None:
        with session_scope(self.engine) as session:
            session.execute(delete(_WRITE).where(_WRITE.c.thread_id == thread_id))
            session.execute(delete(_CHECKPOINT).where(_CHECKPOINT.c.thread_id == thread_id))
