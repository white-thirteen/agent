"""Checkpoint writes fenced by the current PostgreSQL session lease."""

import asyncio
from collections.abc import Iterator, Sequence
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import psycopg
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import (
    WRITES_IDX_MAP,
    ChannelVersions,
    Checkpoint,
    CheckpointMetadata,
    get_serializable_checkpoint_metadata,
)
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.checkpoint.serde.types import _DeltaSnapshot
from psycopg.pq import TransactionStatus
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool, PoolTimeout

from app.context.v7_repository import (
    GenerationMismatchError,
    LeaseTriplet,
    StaleFencingTokenError,
    V7RepositoryError,
)
from app.infrastructure.postgres import (
    DatabaseUnavailableError,
    connection_kwargs,
    install_safe_pool_log_filter,
)


class FencingError(V7RepositoryError):
    """Base class for saver fencing failures."""


class MissingFencingContextError(FencingError):
    pass


class FencingThreadMismatchError(FencingError):
    pass


class FencedSaverOperationForbiddenError(FencingError):
    pass


class FencedSaverConfigurationError(FencingError):
    pass


@dataclass(frozen=True, slots=True)
class FencingContext:
    thread_id: UUID
    thread_generation: int
    fencing_token: int
    owner_instance_id: str | None = None
    user_id: str | None = None
    conversation_id: str | None = None

    def __post_init__(self):
        if not isinstance(self.thread_id, UUID):
            raise ValueError("thread_id must be a UUID")
        for value in (self.thread_generation, self.fencing_token):
            if not isinstance(value, int) or isinstance(value, bool) or value < 1:
                raise ValueError("generation and token must be positive integers")
        for value in (self.owner_instance_id, self.user_id, self.conversation_id):
            if value is not None and (not isinstance(value, str) or not value):
                raise ValueError("identity values must be nonempty strings")
        if (self.user_id is None) != (self.conversation_id is None):
            raise ValueError("user and conversation must be bound together")

    @property
    def triplet(self) -> LeaseTriplet:
        return LeaseTriplet(self.thread_id, self.thread_generation, self.fencing_token)

    @classmethod
    def from_triplet(
        cls, triplet: LeaseTriplet, *, owner_instance_id=None, user_id=None, conversation_id=None
    ):
        return cls(
            triplet.thread_id,
            triplet.thread_generation,
            triplet.fencing_token,
            owner_instance_id,
            user_id,
            conversation_id,
        )


_FENCING_CONTEXT: ContextVar[FencingContext | None] = ContextVar("v7_fencing_context", default=None)


def get_fencing_context() -> FencingContext | None:
    return _FENCING_CONTEXT.get()


def parse_canonical_thread_id(raw_thread_id: Any) -> UUID:
    try:
        if not isinstance(raw_thread_id, str):
            raise ValueError
        result = UUID(raw_thread_id)
        if str(result) != raw_thread_id:
            raise ValueError
        return result
    except ValueError:
        raise FencingThreadMismatchError("thread_id must be a canonical UUID string") from None


def require_fencing_context(*, expected_thread_id: str | UUID | None = None) -> FencingContext:
    context = get_fencing_context()
    if context is None:
        raise MissingFencingContextError("fencing context is required")
    if expected_thread_id is not None:
        expected = (
            expected_thread_id
            if isinstance(expected_thread_id, UUID)
            else parse_canonical_thread_id(expected_thread_id)
        )
        if expected != context.thread_id:
            raise FencingThreadMismatchError("thread_id differs from fencing context")
    return context


@contextmanager
def fencing_scope(context: FencingContext) -> Iterator[FencingContext]:
    if not isinstance(context, FencingContext):
        raise TypeError("expected FencingContext")
    token = _FENCING_CONTEXT.set(context)
    try:
        yield context
    finally:
        _FENCING_CONTEXT.reset(token)


CONTROLLED_WRITE_METHODS = frozenset({"aput", "aput_writes"})
ALLOWED_READ_METHODS = frozenset({"aget", "aget_tuple", "alist", "aget_delta_channel_history"})
ALLOWED_HELPER_METHODS = frozenset({"get_next_version"})
CONTROLLED_SYNC_READ_METHODS = frozenset({"get", "get_tuple", "list", "get_delta_channel_history"})
CONTROLLED_CLONE_METHODS = frozenset({"with_allowlist"})
FORBIDDEN_METHODS = frozenset(
    {
        "put",
        "put_writes",
        "delete_thread",
        "adelete_thread",
        "prune",
        "aprune",
        "copy_thread",
        "acopy_thread",
        "delete_for_runs",
        "adelete_for_runs",
        "from_conn_string",
    }
)
RESTRICTED_ADMIN_METHODS = frozenset({"setup"})
PUBLIC_METHOD_POLICY = (
    CONTROLLED_WRITE_METHODS
    | ALLOWED_READ_METHODS
    | ALLOWED_HELPER_METHODS
    | CONTROLLED_SYNC_READ_METHODS
    | CONTROLLED_CLONE_METHODS
    | FORBIDDEN_METHODS
    | RESTRICTED_ADMIN_METHODS
)


def validate_public_method_governance():
    actual = {
        name
        for name in dir(AsyncPostgresSaver)
        if not name.startswith("_") and callable(getattr(AsyncPostgresSaver, name))
    }
    if actual != PUBLIC_METHOD_POLICY:
        raise FencedSaverConfigurationError(
            f"Saver public API changed: {actual ^ PUBLIC_METHOD_POLICY}"
        )


validate_public_method_governance()


class FencedPostgresSaver(AsyncPostgresSaver):
    """A saver whose write and lease verification share a transaction."""

    def __init__(self, conn: AsyncConnectionPool, *, pipe=None, serde=None):
        validate_public_method_governance()
        if pipe is not None or not isinstance(conn, AsyncConnectionPool):
            raise FencedSaverConfigurationError("a non-pipeline connection pool is required")
        if isinstance(conn.kwargs, dict) and conn.kwargs.get("autocommit") is True:
            raise FencedSaverConfigurationError("autocommit is forbidden")
        super().__init__(conn=conn, pipe=None, serde=serde)
        self.pipe = None
        self.supports_pipeline = False

    @staticmethod
    def _assert_fenced_connection(conn):
        if conn.autocommit or conn.info.transaction_status != TransactionStatus.IDLE:
            raise FencedSaverConfigurationError("connection must be idle and non-autocommit")

    @asynccontextmanager
    async def _cursor(self, *, pipeline: bool = False):
        if pipeline:
            raise FencedSaverOperationForbiddenError(
                "Pipeline or unfenced write cursor is forbidden on FencedPostgresSaver"
            )
        async with self.conn.connection() as conn:
            self._assert_fenced_connection(conn)
            async with conn.transaction():
                await conn.execute("SET TRANSACTION READ ONLY")
                async with conn.cursor(binary=True, row_factory=dict_row) as cur:
                    yield cur

    @asynccontextmanager
    async def _fenced_cursor(self, thread_id: str):
        ctx = require_fencing_context(expected_thread_id=thread_id)
        async with self.conn.connection() as conn:
            self._assert_fenced_connection(conn)
            async with conn.transaction(), conn.cursor(binary=True, row_factory=dict_row) as cur:
                await cur.execute(
                    "SELECT current_generation, lifecycle_state FROM thread_lifecycle_generations "
                    "WHERE thread_id = %s FOR UPDATE",
                    (ctx.thread_id,),
                )
                row = await cur.fetchone()
                if (
                    not row
                    or row["lifecycle_state"] != "ACTIVE"
                    or row["current_generation"] != ctx.thread_generation
                ):
                    raise GenerationMismatchError("generation is not active")
                await cur.execute(
                    "SELECT user_id, conversation_id, thread_id FROM sessions WHERE thread_id = %s "
                    "ORDER BY user_id, conversation_id FOR UPDATE",
                    (ctx.thread_id,),
                )
                rows = await cur.fetchall()
                if (
                    len(rows) != 1
                    or rows[0]["thread_id"] != ctx.thread_id
                    or (
                        ctx.user_id is not None
                        and (rows[0]["user_id"], rows[0]["conversation_id"])
                        != (ctx.user_id, ctx.conversation_id)
                    )
                ):
                    raise GenerationMismatchError("session binding mismatch")
                await cur.execute(
                    "SELECT thread_generation, fencing_token, owner_instance_id, status "
                    "FROM session_leases WHERE thread_id = %s FOR UPDATE",
                    (ctx.thread_id,),
                )
                row = await cur.fetchone()
                if (
                    not row
                    or row["thread_generation"] != ctx.thread_generation
                    or row["fencing_token"] != ctx.fencing_token
                    or row["status"] != "ACTIVE"
                    or (
                        ctx.owner_instance_id is not None
                        and row["owner_instance_id"] != ctx.owner_instance_id
                    )
                ):
                    raise StaleFencingTokenError("lease identity is stale")
                await cur.execute(
                    "SELECT lease_expires_at > clock_timestamp() AS lease_valid "
                    "FROM session_leases WHERE thread_id = %s",
                    (ctx.thread_id,),
                )
                row = await cur.fetchone()
                if not row or row["lease_valid"] is not True:
                    raise StaleFencingTokenError("lease has expired")
                yield cur

    async def aput(
        self,
        config: RunnableConfig,
        checkpoint: Checkpoint,
        metadata: CheckpointMetadata,
        new_versions: ChannelVersions,
    ) -> RunnableConfig:
        configurable = config["configurable"].copy()
        thread_id = configurable.pop("thread_id")
        checkpoint_ns = configurable.pop("checkpoint_ns")
        checkpoint_id = configurable.pop("checkpoint_id", None)
        require_fencing_context(expected_thread_id=thread_id)
        copy = checkpoint.copy()
        copy["channel_values"] = copy["channel_values"].copy()
        next_config = {
            "configurable": {
                "thread_id": thread_id,
                "checkpoint_ns": checkpoint_ns,
                "checkpoint_id": checkpoint["id"],
            }
        }
        blob_values = {}
        for key, value in checkpoint["channel_values"].items():
            if isinstance(value, _DeltaSnapshot):
                blob_values[key] = copy["channel_values"].pop(key)
                copy["channel_values"][key] = True
            elif value is not None and not isinstance(value, (str, int, float, bool)):
                blob_values[key] = copy["channel_values"].pop(key)
        blob_versions = {k: v for k, v in new_versions.items() if k in blob_values}
        blob_rows = (
            await asyncio.to_thread(
                self._dump_blobs, thread_id, checkpoint_ns, blob_values, blob_versions
            )
            if blob_versions
            else []
        )
        serialized_metadata = get_serializable_checkpoint_metadata(config, metadata)
        async with self._fenced_cursor(thread_id) as cur:
            if blob_rows:
                await cur.executemany(self.UPSERT_CHECKPOINT_BLOBS_SQL, blob_rows)
            await cur.execute(
                self.UPSERT_CHECKPOINTS_SQL,
                (
                    thread_id,
                    checkpoint_ns,
                    checkpoint["id"],
                    checkpoint_id,
                    Jsonb(copy),
                    Jsonb(serialized_metadata),
                ),
            )
        return next_config

    async def aput_writes(
        self,
        config: RunnableConfig,
        writes: Sequence[tuple[str, Any]],
        task_id: str,
        task_path: str = "",
    ) -> None:
        c = config["configurable"]
        thread_id, checkpoint_ns, checkpoint_id = (
            c["thread_id"],
            c["checkpoint_ns"],
            c["checkpoint_id"],
        )
        require_fencing_context(expected_thread_id=thread_id)
        query = (
            self.UPSERT_CHECKPOINT_WRITES_SQL
            if all(w[0] in WRITES_IDX_MAP for w in writes)
            else self.INSERT_CHECKPOINT_WRITES_SQL
        )
        params = await asyncio.to_thread(
            self._dump_writes, thread_id, checkpoint_ns, checkpoint_id, task_id, task_path, writes
        )
        async with self._fenced_cursor(thread_id) as cur:
            await cur.executemany(query, params)

    def with_allowlist(self, extra_allowlist):
        clone = super().with_allowlist(extra_allowlist)
        if (
            not isinstance(clone, FencedPostgresSaver)
            or clone.conn is not self.conn
            or clone.pipe is not None
            or clone.supports_pipeline is not False
        ):
            raise FencedSaverConfigurationError("unsafe saver clone")
        if clone is not self:
            clone.lock = asyncio.Lock()
        return clone

    def put(self, *args, **kwargs):
        raise FencedSaverOperationForbiddenError("put is forbidden")

    def put_writes(self, *args, **kwargs):
        raise FencedSaverOperationForbiddenError("put_writes is forbidden")

    def delete_thread(self, *args, **kwargs):
        raise FencedSaverOperationForbiddenError("delete_thread is forbidden")

    def prune(self, *args, **kwargs):
        raise FencedSaverOperationForbiddenError("prune is forbidden")

    def copy_thread(self, *args, **kwargs):
        raise FencedSaverOperationForbiddenError("copy_thread is forbidden")

    def delete_for_runs(self, *args, **kwargs):
        raise FencedSaverOperationForbiddenError("delete_for_runs is forbidden")

    @classmethod
    def from_conn_string(cls, *args, **kwargs):
        raise FencedSaverOperationForbiddenError("from_conn_string is forbidden")

    async def adelete_thread(self, *args, **kwargs):
        raise FencedSaverOperationForbiddenError("adelete_thread is forbidden")

    async def aprune(self, *args, **kwargs):
        raise FencedSaverOperationForbiddenError("aprune is forbidden")

    async def acopy_thread(self, *args, **kwargs):
        raise FencedSaverOperationForbiddenError("acopy_thread is forbidden")

    async def adelete_for_runs(self, *args, **kwargs):
        raise FencedSaverOperationForbiddenError("adelete_for_runs is forbidden")

    async def setup(self, *args, **kwargs):
        raise FencedSaverOperationForbiddenError("setup is restricted to migration administration")


async def open_fenced_checkpoint_pool(
    settings, *, verify_setup: bool = False, min_size: int = 1, max_size: int = 5
) -> AsyncConnectionPool:
    install_safe_pool_log_filter()
    if settings.database_url is None:
        raise DatabaseUnavailableError("Checkpoint database is not configured")
    pool = AsyncConnectionPool(
        open=False,
        kwargs={
            **connection_kwargs(settings.database_url, settings.database_connect_timeout_seconds),
            "autocommit": False,
            "row_factory": dict_row,
            "prepare_threshold": 0,
        },
        min_size=min_size,
        max_size=max_size,
        timeout=settings.database_connect_timeout_seconds,
        reconnect_timeout=settings.database_startup_timeout_seconds,
    )
    try:
        async with asyncio.timeout(settings.database_startup_timeout_seconds):
            await pool.open()
            await pool.wait(timeout=settings.database_startup_timeout_seconds)
            if verify_setup:
                async with pool.connection() as conn, conn.transaction():
                    await conn.execute("SET TRANSACTION READ ONLY")
                    cur = await conn.execute("SELECT v FROM checkpoint_migrations ORDER BY v")
                    if [r["v"] for r in await cur.fetchall()] != list(
                        range(len(AsyncPostgresSaver.MIGRATIONS))
                    ):
                        raise DatabaseUnavailableError("Checkpoint setup version mismatch")
    except (psycopg.Error, PoolTimeout, TimeoutError, DatabaseUnavailableError):
        await pool.close()
        raise DatabaseUnavailableError("Checkpoint resource unavailable") from None
    except BaseException:
        await pool.close()
        raise
    return pool
