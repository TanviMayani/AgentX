"""
PostgreSQL-backed LangGraph checkpointer using the existing SQLAlchemy database.

Persists paused LangGraph execution state (including interrupts) in PostgreSQL
so tasks waiting for human approval can survive backend restarts and resume
without repeating already-completed steps.
"""

from collections.abc import Iterator, Sequence
import logging
from typing import Any

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import (
    WRITES_IDX_MAP,
    BaseCheckpointSaver,
    ChannelVersions,
    Checkpoint,
    CheckpointMetadata,
    CheckpointTuple,
    get_checkpoint_id,
    get_checkpoint_metadata,
)
from sqlalchemy import Column, DateTime, Integer, LargeBinary, String, func

from database import Base, SessionLocal

logger = logging.getLogger("google-login-api.checkpointer")


class LangGraphCheckpoint(Base):
    """Stores serialized LangGraph checkpoints per thread_id."""

    __tablename__ = "langgraph_checkpoints"

    thread_id = Column(String(255), primary_key=True)
    checkpoint_ns = Column(String(255), primary_key=True, default="")
    checkpoint_id = Column(String(255), primary_key=True)
    parent_checkpoint_id = Column(String(255), nullable=True)
    checkpoint_type = Column(String(100), nullable=False)
    checkpoint_data = Column(LargeBinary, nullable=False)
    metadata_type = Column(String(100), nullable=False)
    metadata_data = Column(LargeBinary, nullable=False)
    created_at = Column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class LangGraphCheckpointBlob(Base):
    """Stores serialized channel value blobs referenced by checkpoints."""

    __tablename__ = "langgraph_checkpoint_blobs"

    thread_id = Column(String(255), primary_key=True)
    checkpoint_ns = Column(String(255), primary_key=True, default="")
    channel = Column(String(255), primary_key=True)
    version = Column(String(255), primary_key=True)
    blob_type = Column(String(100), nullable=False)
    blob_data = Column(LargeBinary, nullable=False)


class LangGraphCheckpointWrite(Base):
    """Stores pending intermediate writes (including LangGraph interrupt payloads)."""

    __tablename__ = "langgraph_checkpoint_writes"

    thread_id = Column(String(255), primary_key=True)
    checkpoint_ns = Column(String(255), primary_key=True, default="")
    checkpoint_id = Column(String(255), primary_key=True)
    task_id = Column(String(255), primary_key=True)
    idx = Column(Integer, primary_key=True)
    channel = Column(String(255), nullable=False)
    write_type = Column(String(100), nullable=False)
    write_data = Column(LargeBinary, nullable=False)
    task_path = Column(String(500), nullable=False, default="")


class PostgresCheckpointSaver(BaseCheckpointSaver):
    """SQLAlchemy-backed LangGraph checkpointer reusing the existing PostgreSQL engine."""

    def _load_blobs(
        self,
        db,
        thread_id: str,
        checkpoint_ns: str,
        versions: ChannelVersions,
    ) -> dict[str, Any]:
        channel_values: dict[str, Any] = {}
        if not versions:
            return channel_values

        rows = (
            db.query(LangGraphCheckpointBlob)
            .filter(
                LangGraphCheckpointBlob.thread_id == thread_id,
                LangGraphCheckpointBlob.checkpoint_ns == checkpoint_ns,
                LangGraphCheckpointBlob.channel.in_(list(versions.keys())),
            )
            .all()
        )
        blob_map = {(row.channel, row.version): row for row in rows}
        for channel, version in versions.items():
            row = blob_map.get((channel, str(version)))
            if row is not None and row.blob_type != "empty":
                channel_values[channel] = self.serde.loads_typed(
                    (row.blob_type, row.blob_data)
                )
        return channel_values

    def _load_writes(
        self,
        db,
        thread_id: str,
        checkpoint_ns: str,
        checkpoint_id: str,
    ) -> list[tuple[str, str, Any]]:
        rows = (
            db.query(LangGraphCheckpointWrite)
            .filter(
                LangGraphCheckpointWrite.thread_id == thread_id,
                LangGraphCheckpointWrite.checkpoint_ns == checkpoint_ns,
                LangGraphCheckpointWrite.checkpoint_id == checkpoint_id,
            )
            .order_by(LangGraphCheckpointWrite.idx.asc())
            .all()
        )
        return [
            (
                row.task_id,
                row.channel,
                self.serde.loads_typed((row.write_type, row.write_data)),
            )
            for row in rows
        ]

    def clear_thread(self, thread_id: str) -> None:
        """Delete all saved checkpoints and writes for one task thread."""
        db = SessionLocal()
        try:
            for model in (
                LangGraphCheckpointWrite,
                LangGraphCheckpointBlob,
                LangGraphCheckpoint,
            ):
                db.query(model).filter(model.thread_id == thread_id).delete(
                    synchronize_session=False
                )
            db.commit()
        except Exception:
            db.rollback()
            logger.warning("Could not clear checkpoint thread %s.", thread_id)
        finally:
            db.close()

    def get_tuple(self, config: RunnableConfig) -> CheckpointTuple | None:
        thread_id: str = str(config["configurable"]["thread_id"])
        checkpoint_ns: str = str(config["configurable"].get("checkpoint_ns", ""))
        requested_id = get_checkpoint_id(config)

        db = SessionLocal()
        try:
            query = db.query(LangGraphCheckpoint).filter(
                LangGraphCheckpoint.thread_id == thread_id,
                LangGraphCheckpoint.checkpoint_ns == checkpoint_ns,
            )
            if requested_id:
                row = query.filter(
                    LangGraphCheckpoint.checkpoint_id == requested_id
                ).first()
            else:
                row = query.order_by(
                    LangGraphCheckpoint.checkpoint_id.desc()
                ).first()

            if row is None:
                return None

            checkpoint: Checkpoint = self.serde.loads_typed(
                (row.checkpoint_type, row.checkpoint_data)
            )
            metadata: CheckpointMetadata = self.serde.loads_typed(
                (row.metadata_type, row.metadata_data)
            )
            channel_values = self._load_blobs(
                db,
                thread_id,
                checkpoint_ns,
                checkpoint.get("channel_versions", {}),
            )
            pending_writes = self._load_writes(
                db,
                thread_id,
                checkpoint_ns,
                row.checkpoint_id,
            )

            resolved_config: RunnableConfig = {
                "configurable": {
                    "thread_id": thread_id,
                    "checkpoint_ns": checkpoint_ns,
                    "checkpoint_id": row.checkpoint_id,
                }
            }
            parent_config: RunnableConfig | None = (
                {
                    "configurable": {
                        "thread_id": thread_id,
                        "checkpoint_ns": checkpoint_ns,
                        "checkpoint_id": row.parent_checkpoint_id,
                    }
                }
                if row.parent_checkpoint_id
                else None
            )

            return CheckpointTuple(
                config=resolved_config,
                checkpoint={**checkpoint, "channel_values": channel_values},
                metadata=metadata,
                parent_config=parent_config,
                pending_writes=pending_writes,
            )
        finally:
            db.close()

    def list(
        self,
        config: RunnableConfig | None,
        *,
        filter: dict[str, Any] | None = None,
        before: RunnableConfig | None = None,
        limit: int | None = None,
    ) -> Iterator[CheckpointTuple]:
        """List checkpoints with batched blob/write queries (no per-row DB session)."""
        db = SessionLocal()
        try:
            query = db.query(LangGraphCheckpoint)
            if config:
                thread_id = str(config["configurable"]["thread_id"])
                query = query.filter(LangGraphCheckpoint.thread_id == thread_id)
                if "checkpoint_ns" in config["configurable"]:
                    query = query.filter(
                        LangGraphCheckpoint.checkpoint_ns
                        == str(config["configurable"]["checkpoint_ns"])
                    )
            if before:
                before_id = get_checkpoint_id(before)
                if before_id:
                    query = query.filter(LangGraphCheckpoint.checkpoint_id < before_id)

            query = query.order_by(LangGraphCheckpoint.checkpoint_id.desc())
            if limit is not None:
                query = query.limit(limit)

            rows = query.all()
            if not rows:
                return

            thread_ids = {row.thread_id for row in rows}
            ns_values = {row.checkpoint_ns for row in rows}
            checkpoint_ids = {row.checkpoint_id for row in rows}

            write_rows = (
                db.query(LangGraphCheckpointWrite)
                .filter(
                    LangGraphCheckpointWrite.thread_id.in_(thread_ids),
                    LangGraphCheckpointWrite.checkpoint_ns.in_(ns_values),
                    LangGraphCheckpointWrite.checkpoint_id.in_(checkpoint_ids),
                )
                .order_by(LangGraphCheckpointWrite.idx.asc())
                .all()
            )
            writes_by_checkpoint: dict[tuple[str, str, str], list[tuple[str, str, Any]]] = {}
            for wr in write_rows:
                key = (wr.thread_id, wr.checkpoint_ns, wr.checkpoint_id)
                writes_by_checkpoint.setdefault(key, []).append(
                    (
                        wr.task_id,
                        wr.channel,
                        self.serde.loads_typed((wr.write_type, wr.write_data)),
                    )
                )

            blob_rows = (
                db.query(LangGraphCheckpointBlob)
                .filter(
                    LangGraphCheckpointBlob.thread_id.in_(thread_ids),
                    LangGraphCheckpointBlob.checkpoint_ns.in_(ns_values),
                )
                .all()
            )
            blobs_by_thread: dict[tuple[str, str], dict[tuple[str, str], Any]] = {}
            for br in blob_rows:
                blobs_by_thread.setdefault((br.thread_id, br.checkpoint_ns), {})[
                    (br.channel, br.version)
                ] = br

            tuples: list[CheckpointTuple] = []
            for row in rows:
                checkpoint = self.serde.loads_typed(
                    (row.checkpoint_type, row.checkpoint_data)
                )
                metadata = self.serde.loads_typed(
                    (row.metadata_type, row.metadata_data)
                )
                blob_map = blobs_by_thread.get((row.thread_id, row.checkpoint_ns), {})
                channel_values: dict[str, Any] = {}
                for channel, version in (checkpoint.get("channel_versions") or {}).items():
                    br = blob_map.get((channel, str(version)))
                    if br is not None and br.blob_type != "empty":
                        channel_values[channel] = self.serde.loads_typed(
                            (br.blob_type, br.blob_data)
                        )
                resolved_config: RunnableConfig = {
                    "configurable": {
                        "thread_id": row.thread_id,
                        "checkpoint_ns": row.checkpoint_ns,
                        "checkpoint_id": row.checkpoint_id,
                    }
                }
                parent_config: RunnableConfig | None = (
                    {
                        "configurable": {
                            "thread_id": row.thread_id,
                            "checkpoint_ns": row.checkpoint_ns,
                            "checkpoint_id": row.parent_checkpoint_id,
                        }
                    }
                    if row.parent_checkpoint_id
                    else None
                )
                tup = CheckpointTuple(
                    config=resolved_config,
                    checkpoint={**checkpoint, "channel_values": channel_values},
                    metadata=metadata,
                    parent_config=parent_config,
                    pending_writes=writes_by_checkpoint.get(
                        (row.thread_id, row.checkpoint_ns, row.checkpoint_id), []
                    ),
                )
                if filter and not all(
                    tup.metadata.get(k) == v for k, v in filter.items()
                ):
                    continue
                tuples.append(tup)
        finally:
            db.close()

        yield from tuples

    def put(
        self,
        config: RunnableConfig,
        checkpoint: Checkpoint,
        metadata: CheckpointMetadata,
        new_versions: ChannelVersions,
    ) -> RunnableConfig:
        c = checkpoint.copy()
        thread_id = str(config["configurable"]["thread_id"])
        checkpoint_ns = str(config["configurable"].get("checkpoint_ns", ""))
        values: dict[str, Any] = c.pop("channel_values")  # type: ignore[misc]

        checkpoint_type, checkpoint_data = self.serde.dumps_typed(c)
        meta_type, meta_data = self.serde.dumps_typed(
            get_checkpoint_metadata(config, metadata)
        )
        parent_id = config["configurable"].get("checkpoint_id")

        db = SessionLocal()
        try:
            for channel, version in new_versions.items():
                blob_type, blob_data = (
                    self.serde.dumps_typed(values[channel])
                    if channel in values
                    else ("empty", b"")
                )
                db.merge(
                    LangGraphCheckpointBlob(
                        thread_id=thread_id,
                        checkpoint_ns=checkpoint_ns,
                        channel=str(channel),
                        version=str(version),
                        blob_type=blob_type,
                        blob_data=blob_data,
                    )
                )

            db.merge(
                LangGraphCheckpoint(
                    thread_id=thread_id,
                    checkpoint_ns=checkpoint_ns,
                    checkpoint_id=str(checkpoint["id"]),
                    parent_checkpoint_id=str(parent_id) if parent_id else None,
                    checkpoint_type=checkpoint_type,
                    checkpoint_data=checkpoint_data,
                    metadata_type=meta_type,
                    metadata_data=meta_data,
                )
            )
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

        return {
            "configurable": {
                "thread_id": thread_id,
                "checkpoint_ns": checkpoint_ns,
                "checkpoint_id": checkpoint["id"],
            }
        }

    def put_writes(
        self,
        config: RunnableConfig,
        writes: Sequence[tuple[str, Any]],
        task_id: str,
        task_path: str = "",
    ) -> None:
        thread_id = str(config["configurable"]["thread_id"])
        checkpoint_ns = str(config["configurable"].get("checkpoint_ns", ""))
        checkpoint_id = str(config["configurable"]["checkpoint_id"])

        db = SessionLocal()
        try:
            existing_idxs = {
                row[0]
                for row in db.query(LangGraphCheckpointWrite.idx)
                .filter(
                    LangGraphCheckpointWrite.thread_id == thread_id,
                    LangGraphCheckpointWrite.checkpoint_ns == checkpoint_ns,
                    LangGraphCheckpointWrite.checkpoint_id == checkpoint_id,
                    LangGraphCheckpointWrite.task_id == str(task_id),
                )
                .all()
            }
            for idx, (channel, value) in enumerate(writes):
                mapped_idx = WRITES_IDX_MAP.get(channel, idx)
                if mapped_idx >= 0 and mapped_idx in existing_idxs:
                    continue

                write_type, write_data = self.serde.dumps_typed(value)
                db.merge(
                    LangGraphCheckpointWrite(
                        thread_id=thread_id,
                        checkpoint_ns=checkpoint_ns,
                        checkpoint_id=checkpoint_id,
                        task_id=str(task_id),
                        idx=mapped_idx,
                        channel=str(channel),
                        write_type=write_type,
                        write_data=write_data,
                        task_path=task_path or "",
                    )
                )
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    async def aget_tuple(self, config: RunnableConfig) -> CheckpointTuple | None:
        return self.get_tuple(config)

    async def alist(
        self,
        config: RunnableConfig | None,
        *,
        filter: dict[str, Any] | None = None,
        before: RunnableConfig | None = None,
        limit: int | None = None,
    ):
        for item in self.list(config, filter=filter, before=before, limit=limit):
            yield item

    async def aput(
        self,
        config: RunnableConfig,
        checkpoint: Checkpoint,
        metadata: CheckpointMetadata,
        new_versions: ChannelVersions,
    ) -> RunnableConfig:
        return self.put(config, checkpoint, metadata, new_versions)

    async def aput_writes(
        self,
        config: RunnableConfig,
        writes: Sequence[tuple[str, Any]],
        task_id: str,
        task_path: str = "",
    ) -> None:
        self.put_writes(config, writes, task_id, task_path)
