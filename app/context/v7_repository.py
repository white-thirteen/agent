"""V7 single-transaction repository, fencing and reconciliation binding identity."""

import hashlib
import json
import unicodedata
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import timedelta
from uuid import UUID

from psycopg import sql
from psycopg.errors import ForeignKeyViolation, UniqueViolation
from psycopg.pq import TransactionStatus
from psycopg.rows import dict_row, tuple_row
from psycopg.types.json import Jsonb


async def grant_runtime_least_privileges(conn, *, runtime_role: str):
    """Grant the runtime only its table DML and sequence privileges."""
    role = sql.Identifier(runtime_role)
    async with conn.cursor(row_factory=tuple_row) as cur:
        await cur.execute("SELECT current_database()")
        database = (await cur.fetchone())[0]
        await cur.execute("REVOKE CREATE ON SCHEMA public FROM PUBLIC")
        for statement in (
            "REVOKE ALL ON ALL TABLES IN SCHEMA public FROM {}",
            "REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM {}",
            "REVOKE CREATE ON SCHEMA public FROM {}",
        ):
            await cur.execute(sql.SQL(statement).format(role))
        await cur.execute(
            sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(
                sql.Identifier(database),
                role,
            )
        )
        await cur.execute(sql.SQL("GRANT USAGE ON SCHEMA public TO {}").format(role))
        groups = {
            "SELECT, INSERT, UPDATE": (
                "thread_lifecycle_generations",
                "agent_run_outcomes",
                "context_archive",
                "approval_conflict_blocks",
                "context_commit_intent",
                "context_history_anchor",
                "context_run_override",
                "context_summary",
                "context_revision",
                "context_maintenance",
                "context_maintenance_attempt",
                "demo_orders",
                "refund_requests",
                "approvals",
                "preference_command_receipt",
            ),
            "SELECT, INSERT": ("reconcile_run_bindings",),
            "SELECT, INSERT, UPDATE, DELETE": ("sessions", "session_leases"),
        }
        for privileges, tables in groups.items():
            for table in tables:
                await cur.execute(
                    sql.SQL("GRANT {} ON TABLE {} TO {}").format(
                        sql.SQL(privileges),
                        sql.Identifier("public", table),
                        role,
                    )
                )
        for table in ("checkpoints", "checkpoint_blobs", "checkpoint_writes"):
            await cur.execute("SELECT to_regclass(%s)", ("public." + table,))
            if (await cur.fetchone())[0] is not None:
                await cur.execute(
                    sql.SQL("GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE {} TO {}").format(
                        sql.Identifier("public", table), role
                    )
                )
        await cur.execute(
            sql.SQL("GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO {}").format(role)
        )


class V7RepositoryError(Exception):
    """Base error for repository contract failures."""


class StaleFencingTokenError(V7RepositoryError):
    pass


class GenerationMismatchError(V7RepositoryError):
    pass


class LeaseConflictError(V7RepositoryError):
    pass


class ApprovalConflictBlockedError(V7RepositoryError):
    pass


class CommitIntentConflictError(V7RepositoryError):
    pass


class CasConflictError(V7RepositoryError):
    pass


class SessionLifecycleBlockedError(V7RepositoryError):
    pass


class ReconcileBindingConflictError(V7RepositoryError):
    pass


@dataclass(frozen=True)
class LeaseTriplet:
    thread_id: UUID
    thread_generation: int
    fencing_token: int


class V7ContextRepository:
    """Own a single connection and transaction for each repository write."""

    def __init__(self, pool):
        self.pool = pool

    async def create_reconcile_run_and_binding(
        self,
        *,
        user_id,
        conversation_id,
        triplet,
        reconcile_run_id,
        source_run_id,
        task_id,
        operation_id,
        source_approval_id,
        source_application_id,
        source_call_id,
        expected_call_digest,
        checkpoint_ns,
        checkpoint_id,
        owner_instance_id=None,
        conn=None,
    ):
        identity = (user_id, conversation_id, triplet.thread_id, triplet.thread_generation)
        try:
            async with self._transaction(conn) as tx:
                await self._lock_and_verify_writer(
                    tx,
                    user_id=user_id,
                    conversation_id=conversation_id,
                    triplet=triplet,
                    owner_instance_id=owner_instance_id,
                )
                async with tx.cursor(row_factory=dict_row) as cur:
                    await cur.execute(
                        "SELECT block_id FROM approval_conflict_blocks WHERE thread_id=%s "
                        "AND thread_generation=%s AND (status IN ('ACTIVE','RECONCILING') "
                        "OR (status='TERMINATED' AND task_id=%s)) ORDER BY block_id FOR UPDATE",
                        (triplet.thread_id, triplet.thread_generation, task_id),
                    )
                    if await cur.fetchone():
                        raise ApprovalConflictBlockedError("Reconcile is blocked")
                    await cur.execute(
                        "SELECT * FROM context_commit_intent WHERE user_id=%s "
                        "AND conversation_id=%s AND thread_generation=%s AND (status='PREPARED' "
                        "OR (thread_id=%s AND task_id=%s AND commit_kind='EPOCH_ADOPTION' "
                        "AND status='FINALIZED')) "
                        "ORDER BY commit_id FOR UPDATE",
                        (
                            user_id,
                            conversation_id,
                            triplet.thread_generation,
                            triplet.thread_id,
                            task_id,
                        ),
                    )
                    intents = await cur.fetchall()
                    if any(row["status"] == "PREPARED" for row in intents):
                        raise CommitIntentConflictError("A commit is already prepared")
                    await cur.execute(
                        "SELECT anchor_revision FROM context_history_anchor WHERE user_id=%s "
                        "AND conversation_id=%s AND thread_generation=%s "
                        "ORDER BY anchor_revision FOR UPDATE",
                        (user_id, conversation_id, triplet.thread_generation),
                    )
                    anchors = await cur.fetchall()
                    await cur.execute(
                        "SELECT * FROM agent_run_outcomes WHERE user_id=%s AND conversation_id=%s "
                        "AND thread_id=%s AND thread_generation=%s "
                        "ORDER BY run_id FOR UPDATE",
                        identity,
                    )
                    outcomes = await cur.fetchall()
                    await cur.execute(
                        "SELECT reconcile_run_id FROM reconcile_run_bindings "
                        "WHERE source_run_id=%s OR operation_id=%s OR reconcile_run_id=%s "
                        "ORDER BY reconcile_run_id",
                        (source_run_id, operation_id, reconcile_run_id),
                    )
                    if await cur.fetchone():
                        raise ReconcileBindingConflictError("Reconcile identity already exists")
                    if any(
                        row["execution_status"] in ("RUNNING", "COMMIT_PENDING") for row in outcomes
                    ):
                        raise CasConflictError("Thread has an active run")
                    task_outcomes = [row for row in outcomes if row["task_id"] == task_id]
                    source = next(
                        (row for row in task_outcomes if row["run_id"] == source_run_id), None
                    )
                    if (
                        source is None
                        or source["execution_status"] != "FAILED"
                        or any(
                            row["execution_status"]
                            in (
                                "RUNNING",
                                "COMMIT_PENDING",
                                "PAUSED",
                                "WAITING_INPUT",
                                "WAITING_APPROVAL",
                            )
                            or (
                                row["execution_status"] == "COMPLETED"
                                and row["context_commit_status"] == "COMMITTED"
                            )
                            for row in task_outcomes
                        )
                    ):
                        raise CasConflictError("Source task is not eligible for reconciliation")
                    adoption_id = source["adoption_commit_id"]
                    adoption_revision = source["adoption_anchor_revision"]
                    if adoption_id is None:
                        if adoption_revision is not None or source["context_commit_status"] not in (
                            "NONE",
                            "FAILED",
                        ):
                            raise CasConflictError("Invalid source adoption")
                        commit_status = "NONE"
                    else:
                        if (
                            adoption_revision is None
                            or source["context_commit_status"] not in ("COMMITTED", "FAILED")
                            or not any(
                                row["commit_id"] == adoption_id
                                and row["target_anchor_revision"] == adoption_revision
                                for row in intents
                            )
                            or not any(
                                row["anchor_revision"] == adoption_revision for row in anchors
                            )
                        ):
                            raise CasConflictError("Unverified source adoption")
                        commit_status = "COMMITTED"
                    seq = max((row["task_run_seq"] for row in task_outcomes), default=0) + 1
                    await cur.execute(
                        "SELECT application_id,args_digest FROM refund_requests "
                        "WHERE operation_id=%s "
                        "AND application_id=%s AND user_id=%s AND conversation_id=%s "
                        "AND thread_id=%s AND thread_generation=%s AND task_id=%s "
                        "AND call_id=%s AND status='SUCCEEDED' FOR UPDATE",
                        (operation_id, source_application_id, *identity, task_id, source_call_id),
                    )
                    refund = await cur.fetchone()
                    if not refund or refund["args_digest"] != expected_call_digest:
                        raise CasConflictError("Refund identity or status does not match")
                    await cur.execute(
                        "SELECT approval_id FROM approvals WHERE approval_id=%s "
                        "AND application_id=%s "
                        "AND user_id=%s AND conversation_id=%s AND thread_id=%s "
                        "AND thread_generation=%s AND decision='APPROVED' FOR UPDATE",
                        (source_approval_id, source_application_id, *identity),
                    )
                    if not await cur.fetchone():
                        raise CasConflictError("Approval identity or status does not match")
                    digest = compute_reconcile_binding_digest(
                        reconcile_run_id=reconcile_run_id,
                        source_run_id=source_run_id,
                        user_id=user_id,
                        conversation_id=conversation_id,
                        thread_id=triplet.thread_id,
                        task_id=task_id,
                        operation_id=operation_id,
                        source_approval_id=source_approval_id,
                        source_call_id=source_call_id,
                        expected_call_digest=expected_call_digest,
                        checkpoint_ns=checkpoint_ns,
                        checkpoint_id=checkpoint_id,
                    )
                    await cur.execute(
                        "INSERT INTO agent_run_outcomes "
                        "(run_id,user_id,conversation_id,thread_id,thread_generation,task_id,"
                        "execution_mode,task_run_seq,workflow_id,fencing_token,execution_status,"
                        "task_status,context_commit_status,adoption_commit_id,"
                        "adoption_anchor_revision) "
                        "VALUES (%s,%s,%s,%s,%s,%s,'RECONCILE',%s,%s,%s,"
                        "'RUNNING','running',%s,%s,%s)",
                        (
                            reconcile_run_id,
                            *identity,
                            task_id,
                            seq,
                            task_id,
                            triplet.fencing_token,
                            commit_status,
                            adoption_id,
                            adoption_revision,
                        ),
                    )
                    if cur.rowcount != 1:
                        raise CasConflictError("Reconcile outcome insertion failed")
                    await cur.execute(
                        "INSERT INTO reconcile_run_bindings "
                        "(reconcile_run_id,source_run_id,user_id,conversation_id,thread_id,"
                        "thread_generation,task_id,operation_id,source_approval_id,"
                        "source_application_id,source_call_id,expected_call_digest,binding_digest,"
                        "checkpoint_ns,checkpoint_id) VALUES "
                        "(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                        (
                            reconcile_run_id,
                            source_run_id,
                            *identity,
                            task_id,
                            operation_id,
                            source_approval_id,
                            source_application_id,
                            source_call_id,
                            expected_call_digest,
                            digest,
                            checkpoint_ns,
                            checkpoint_id,
                        ),
                    )
                    if cur.rowcount != 1:
                        raise CasConflictError("Reconcile binding insertion failed")
                    return digest
        except UniqueViolation as exc:
            raise ReconcileBindingConflictError("Reconcile identity already exists") from exc

    async def bootstrap_legacy_anchor(
        self,
        *,
        user_id,
        conversation_id,
        triplet,
        checkpoint_id,
        epoch_id,
        frontier_hash,
        hot_message_ids,
        last_message_id=None,
        summary_id=None,
        summary_content_hash=None,
        legacy_override=None,
        owner_instance_id=None,
        on_before_commit=None,
        conn=None,
    ):
        async with self._transaction(conn) as tx:
            await self._lock_and_verify_writer(
                tx,
                user_id=user_id,
                conversation_id=conversation_id,
                triplet=triplet,
                owner_instance_id=owner_instance_id,
            )
            async with tx.cursor(row_factory=tuple_row) as cur:
                await cur.execute(
                    "SELECT anchor_revision FROM context_history_anchor WHERE user_id=%s "
                    "AND conversation_id=%s AND thread_generation=%s "
                    "ORDER BY anchor_revision FOR UPDATE",
                    (user_id, conversation_id, triplet.thread_generation),
                )
                if await cur.fetchone():
                    raise CasConflictError("Anchor history already exists")
                await cur.execute(
                    "INSERT INTO context_history_anchor "
                    "(user_id,conversation_id,thread_id,thread_generation,anchor_revision,"
                    "checkpoint_id,fencing_token,epoch_id,summary_id,summary_content_hash,"
                    "hot_message_ids,last_message_id,frontier_hash,status) "
                    "VALUES (%s,%s,%s,%s,1,%s,%s,%s,%s,%s,%s,%s,%s,'COMMITTED')",
                    (
                        user_id,
                        conversation_id,
                        triplet.thread_id,
                        triplet.thread_generation,
                        checkpoint_id,
                        triplet.fencing_token,
                        epoch_id,
                        summary_id,
                        summary_content_hash,
                        hot_message_ids,
                        last_message_id,
                        frontier_hash,
                    ),
                )
                if legacy_override is not None:
                    if not isinstance(legacy_override, dict):
                        from dataclasses import asdict

                        legacy_override = asdict(legacy_override)
                    names = (
                        "override_id",
                        "task_id",
                        "created_by_run_id",
                        "last_used_run_id",
                        "base_epoch_id",
                        "base_frontier_hash",
                        "base_checkpoint_id",
                        "summary_id",
                        "summary_content_hash",
                        "covered_message_ids",
                        "remainder_message_ids",
                        "override_frontier_hash",
                        "bound_checkpoint_id",
                    )
                    values = [legacy_override[name] for name in names]
                    columns = (
                        "user_id",
                        "conversation_id",
                        "thread_id",
                        "thread_generation",
                        "fencing_token",
                        *names,
                    )
                    await cur.execute(
                        sql.SQL(
                            "INSERT INTO context_run_override "
                            "({},generation,status,legacy_migrated) "
                            "VALUES ({},1,'CHECKPOINT_BOUND',true)"
                        ).format(
                            sql.SQL(",").join(map(sql.Identifier, columns)),
                            sql.SQL(",").join(sql.Placeholder() for _ in columns),
                        ),
                        (
                            user_id,
                            conversation_id,
                            triplet.thread_id,
                            triplet.thread_generation,
                            triplet.fencing_token,
                            *values,
                        ),
                    )
                if on_before_commit is not None:
                    await on_before_commit(tx)

    async def _read_one(self, query, params, conn):
        async with self._transaction(conn) as tx:
            async with tx.cursor(row_factory=dict_row) as cur:
                await cur.execute(query, params)
                return await cur.fetchone()

    async def get_generation_state(self, thread_id, *, conn=None):
        return await self._read_one(
            "SELECT * FROM thread_lifecycle_generations WHERE thread_id=%s",
            (thread_id,),
            conn,
        )

    async def get_run_outcome(
        self,
        user_id,
        conversation_id,
        run_id,
        *,
        thread_generation=None,
        conn=None,
    ):
        return await self._read_one(
            "SELECT o.* FROM agent_run_outcomes o JOIN sessions s "
            "ON (s.user_id,s.conversation_id,s.thread_id)="
            "(o.user_id,o.conversation_id,o.thread_id) "
            "JOIN thread_lifecycle_generations g ON g.thread_id=s.thread_id "
            "WHERE o.user_id=%s AND o.conversation_id=%s AND o.run_id=%s "
            "AND g.lifecycle_state='ACTIVE' "
            "AND o.thread_generation=g.current_generation "
            "AND (%s::bigint IS NULL OR g.current_generation=%s::bigint)",
            (user_id, conversation_id, run_id, thread_generation, thread_generation),
            conn,
        )

    async def get_active_anchor(self, user_id, conversation_id, thread_generation, *, conn=None):
        return await self._read_one(
            "SELECT * FROM context_history_anchor WHERE user_id=%s AND conversation_id=%s "
            "AND thread_generation=%s AND status='COMMITTED'",
            (user_id, conversation_id, thread_generation),
            conn,
        )

    async def get_active_intent(self, user_id, conversation_id, thread_generation, *, conn=None):
        return await self._read_one(
            "SELECT * FROM context_commit_intent WHERE user_id=%s AND conversation_id=%s "
            "AND thread_generation=%s AND status='PREPARED'",
            (user_id, conversation_id, thread_generation),
            conn,
        )

    async def get_active_conflict_block(self, thread_id, thread_generation, *, conn=None):
        return await self._read_one(
            "SELECT * FROM approval_conflict_blocks WHERE thread_id=%s AND thread_generation=%s "
            "AND status IN ('ACTIVE','RECONCILING')",
            (thread_id, thread_generation),
            conn,
        )

    async def get_reconcile_binding(
        self,
        *,
        reconcile_run_id=None,
        source_run_id=None,
        operation_id=None,
        conn=None,
    ):
        identifiers = {
            "reconcile_run_id": reconcile_run_id,
            "source_run_id": source_run_id,
            "operation_id": operation_id,
        }
        supplied = [(k, v) for k, v in identifiers.items() if v is not None]
        if len(supplied) != 1:
            raise ValueError("Exactly one binding identifier is required")
        key, value = supplied[0]
        return await self._read_one(
            sql.SQL("SELECT * FROM reconcile_run_bindings WHERE {}=%s").format(sql.Identifier(key)),
            (value,),
            conn,
        )

    async def _change_intent_recovery(
        self,
        *,
        action,
        user_id,
        conversation_id,
        triplet,
        commit_id,
        error,
        owner_instance_id,
        conn,
    ):
        async with self._transaction(conn) as tx:
            await self._lock_and_verify_writer(
                tx,
                user_id=user_id,
                conversation_id=conversation_id,
                triplet=triplet,
                owner_instance_id=owner_instance_id,
            )
            async with tx.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    "SELECT * FROM context_commit_intent WHERE commit_id=%s FOR UPDATE",
                    (commit_id,),
                )
                intent = await cur.fetchone()
                identity = (user_id, conversation_id, triplet.thread_id, triplet.thread_generation)
                if (
                    not intent
                    or tuple(
                        intent[k]
                        for k in (
                            "user_id",
                            "conversation_id",
                            "thread_id",
                            "thread_generation",
                        )
                    )
                    != identity
                ):
                    raise CommitIntentConflictError("Commit identity does not match")
                if action == "abort" and intent["status"] == "ABORTED":
                    return {"idempotent": True}
                if intent["status"] != "PREPARED" or intent["recovery_blocked"] != (
                    action == "unfreeze"
                ):
                    raise CommitIntentConflictError("Commit recovery state does not match")
                if action == "abort":
                    await cur.execute(
                        "UPDATE context_commit_intent SET status='ABORTED',updated_at=now() "
                        "WHERE commit_id=%s AND status='PREPARED' AND NOT recovery_blocked",
                        (commit_id,),
                    )
                else:
                    await cur.execute(
                        "UPDATE context_commit_intent SET recovery_blocked=%s,updated_at=now() "
                        "WHERE commit_id=%s AND status='PREPARED' AND recovery_blocked=%s",
                        (action == "freeze", commit_id, action == "unfreeze"),
                    )
                if cur.rowcount != 1:
                    raise CasConflictError("Intent recovery update failed")
                if action == "abort":
                    await cur.execute(
                        "SELECT anchor_revision,frontier_hash FROM context_history_anchor "
                        "WHERE user_id=%s AND conversation_id=%s AND thread_generation=%s "
                        "AND status='COMMITTED' FOR UPDATE",
                        (user_id, conversation_id, triplet.thread_generation),
                    )
                    head = await cur.fetchone()
                    base = intent["base_anchor_revision"]
                    if (base is None and head is not None) or (
                        base is not None
                        and (
                            head is None
                            or head["anchor_revision"] != base
                            or head["frontier_hash"] != intent["base_frontier_hash"]
                        )
                    ):
                        raise CasConflictError("Commit base anchor changed")
                await cur.execute(
                    "SELECT execution_status,context_commit_status,active_commit_id "
                    "FROM agent_run_outcomes WHERE run_id=%s AND user_id=%s AND conversation_id=%s "
                    "AND thread_id=%s AND thread_generation=%s AND task_id=%s FOR UPDATE",
                    (intent["run_id"], *identity, intent["task_id"]),
                )
                outcome = await cur.fetchone()
                expected_status = (
                    "RUNNING" if intent["commit_kind"] == "EPOCH_ADOPTION" else "COMMIT_PENDING"
                )
                required_status = "FAILED" if action == "unfreeze" else expected_status
                if (
                    not outcome
                    or outcome["execution_status"] != required_status
                    or outcome["context_commit_status"] != "PENDING"
                    or outcome["active_commit_id"] != commit_id
                ):
                    raise CasConflictError("Run recovery state does not match")
                if action == "unfreeze":
                    execution, task, status = expected_status, "running", "PENDING"
                    error_value, active, ended = None, commit_id, None
                else:
                    execution, task = "FAILED", "failed"
                    status = "FAILED" if action == "abort" else "PENDING"
                    error_value, active, ended = (
                        Jsonb(error) if error is not None else None,
                        (None if action == "abort" else commit_id),
                        True,
                    )
                await cur.execute(
                    "UPDATE agent_run_outcomes SET execution_status=%s,task_status=%s,"
                    "context_commit_status=%s,active_commit_id=%s,error=%s,"
                    "ended_at=CASE WHEN %s THEN COALESCE(ended_at,now()) ELSE NULL END,"
                    "updated_at=now() WHERE run_id=%s AND active_commit_id=%s "
                    "AND execution_status=%s AND context_commit_status='PENDING'",
                    (
                        execution,
                        task,
                        status,
                        active,
                        error_value,
                        ended,
                        intent["run_id"],
                        commit_id,
                        required_status,
                    ),
                )
                if cur.rowcount != 1:
                    raise CasConflictError("Run recovery update failed")
                return {"idempotent": False}

    async def abort_commit_intent(
        self,
        *,
        user_id,
        conversation_id,
        triplet,
        commit_id,
        error=None,
        owner_instance_id=None,
        conn=None,
    ):
        return await self._change_intent_recovery(
            action="abort",
            user_id=user_id,
            conversation_id=conversation_id,
            triplet=triplet,
            commit_id=commit_id,
            error=error,
            owner_instance_id=owner_instance_id,
            conn=conn,
        )

    async def freeze_commit_intent(
        self,
        *,
        user_id,
        conversation_id,
        triplet,
        commit_id,
        error=None,
        owner_instance_id=None,
        conn=None,
    ):
        return await self._change_intent_recovery(
            action="freeze",
            user_id=user_id,
            conversation_id=conversation_id,
            triplet=triplet,
            commit_id=commit_id,
            error=error,
            owner_instance_id=owner_instance_id,
            conn=conn,
        )

    async def unfreeze_commit_intent(
        self,
        *,
        user_id,
        conversation_id,
        triplet,
        commit_id,
        owner_instance_id=None,
        conn=None,
    ):
        return await self._change_intent_recovery(
            action="unfreeze",
            user_id=user_id,
            conversation_id=conversation_id,
            triplet=triplet,
            commit_id=commit_id,
            error=None,
            owner_instance_id=owner_instance_id,
            conn=conn,
        )

    async def update_sse_publish_status(
        self,
        *,
        user_id,
        conversation_id,
        triplet,
        run_id,
        target_status,
        owner_instance_id=None,
        conn=None,
    ):
        previous = {"UNKNOWN": "NOT_ATTEMPTED", "ENQUEUED": "UNKNOWN", "INCOMPLETE": "UNKNOWN"}
        if target_status not in previous:
            raise CasConflictError("Invalid SSE publication transition")
        async with self._transaction(conn) as tx:
            await self._lock_and_verify_writer(
                tx,
                user_id=user_id,
                conversation_id=conversation_id,
                triplet=triplet,
                owner_instance_id=owner_instance_id,
            )
            cur = await tx.execute(
                "UPDATE agent_run_outcomes SET sse_publish_status=%s,updated_at=now() "
                "WHERE run_id=%s AND user_id=%s AND conversation_id=%s AND thread_id=%s "
                "AND thread_generation=%s AND sse_publish_status=%s",
                (
                    target_status,
                    run_id,
                    user_id,
                    conversation_id,
                    triplet.thread_id,
                    triplet.thread_generation,
                    previous[target_status],
                ),
            )
            if cur.rowcount != 1:
                raise CasConflictError("SSE publication state changed")

    async def execute_tx2_finalize_commit(
        self,
        *,
        user_id,
        conversation_id,
        triplet,
        commit_id,
        bound_checkpoint_id,
        recomputed_frontier_hash,
        last_message_id=None,
        summary_content_hash=None,
        terminal_execution_status=None,
        terminal_task_status=None,
        final_answer=None,
        sources=None,
        model_call_usage=None,
        run_usage=None,
        usage_complete=None,
        is_reconcile=False,
        applied_revision=None,
        published_override_id=None,
        owner_instance_id=None,
        on_before_commit=None,
        conn=None,
    ):
        async with self._transaction(conn) as tx:
            await self._lock_and_verify_writer(
                tx,
                user_id=user_id,
                conversation_id=conversation_id,
                triplet=triplet,
                owner_instance_id=owner_instance_id,
            )
            async with tx.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    "SELECT * FROM context_commit_intent WHERE commit_id=%s FOR UPDATE",
                    (commit_id,),
                )
                intent = await cur.fetchone()
                identity = (user_id, conversation_id, triplet.thread_id, triplet.thread_generation)
                if (
                    not intent
                    or tuple(
                        intent[k]
                        for k in (
                            "user_id",
                            "conversation_id",
                            "thread_id",
                            "thread_generation",
                        )
                    )
                    != identity
                ):
                    raise CommitIntentConflictError("Commit identity does not match")
                if intent["target_frontier_hash"] != recomputed_frontier_hash:
                    raise CasConflictError("Frontier hash does not match")
                slot = "adoption" if intent["commit_kind"] == "EPOCH_ADOPTION" else "completion"
                if intent["status"] == "FINALIZED":
                    if intent["bound_checkpoint_id"] != bound_checkpoint_id:
                        raise CommitIntentConflictError("Finalized checkpoint differs")
                    await cur.execute(
                        "SELECT * FROM agent_run_outcomes WHERE run_id=%s FOR UPDATE",
                        (intent["run_id"],),
                    )
                    outcome = await cur.fetchone()
                    if (
                        not outcome
                        or outcome[slot + "_commit_id"] != commit_id
                        or outcome[slot + "_anchor_revision"] != intent["target_anchor_revision"]
                        or outcome["active_commit_id"] is not None
                        or tuple(
                            outcome[k]
                            for k in (
                                "user_id",
                                "conversation_id",
                                "thread_id",
                                "thread_generation",
                                "task_id",
                            )
                        )
                        != (*identity, intent["task_id"])
                    ):
                        raise CasConflictError("Finalized outcome does not match")
                    return {"idempotent": True}
                if intent["status"] != "PREPARED" or intent["recovery_blocked"]:
                    raise CommitIntentConflictError("Commit is not recoverable")
                if slot == "completion" and (
                    terminal_execution_status,
                    terminal_task_status,
                ) not in (
                    ("COMPLETED", "completed"),
                    ("REJECTED", "rejected"),
                ):
                    raise ValueError("Invalid completion status pair")
                await cur.execute(
                    "SELECT * FROM context_history_anchor WHERE user_id=%s AND conversation_id=%s "
                    "AND thread_generation=%s AND status='COMMITTED' FOR UPDATE",
                    (user_id, conversation_id, triplet.thread_generation),
                )
                head = await cur.fetchone()
                base = intent["base_anchor_revision"]
                if base is None:
                    if (
                        head
                        or intent["target_anchor_revision"] != 1
                        or intent["base_frontier_hash"] is not None
                    ):
                        raise CasConflictError("Initial anchor does not match")
                else:
                    if (
                        not head
                        or head["anchor_revision"] != base
                        or head["frontier_hash"] != intent["base_frontier_hash"]
                    ):
                        raise CasConflictError("Anchor head changed")
                    await cur.execute(
                        "UPDATE context_history_anchor SET status='SUPERSEDED' WHERE user_id=%s "
                        "AND conversation_id=%s AND thread_generation=%s AND anchor_revision=%s "
                        "AND status='COMMITTED'",
                        (user_id, conversation_id, triplet.thread_generation, base),
                    )
                    if cur.rowcount != 1:
                        raise CasConflictError("Anchor update failed")
                await cur.execute(
                    "INSERT INTO context_history_anchor "
                    "(user_id,conversation_id,thread_id,thread_generation,anchor_revision,"
                    "parent_anchor_revision,parent_frontier_hash,checkpoint_id,fencing_token,epoch_id,"
                    "summary_id,summary_content_hash,hot_message_ids,last_message_id,frontier_hash,"
                    "status) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'COMMITTED')",
                    (
                        *identity,
                        intent["target_anchor_revision"],
                        base,
                        intent["base_frontier_hash"],
                        bound_checkpoint_id,
                        triplet.fencing_token,
                        intent["target_epoch_id"],
                        intent["target_summary_id"],
                        summary_content_hash,
                        intent["target_hot_message_ids"],
                        last_message_id,
                        recomputed_frontier_hash,
                    ),
                )
                await cur.execute(
                    "SELECT * FROM agent_run_outcomes WHERE run_id=%s FOR UPDATE",
                    (intent["run_id"],),
                )
                outcome = await cur.fetchone()
                expected = "RUNNING" if slot == "adoption" else "COMMIT_PENDING"
                if (
                    not outcome
                    or outcome["execution_status"] != expected
                    or outcome["context_commit_status"] != "PENDING"
                    or outcome["active_commit_id"] != commit_id
                    or outcome[slot + "_commit_id"] is not None
                    or tuple(
                        outcome[k]
                        for k in (
                            "user_id",
                            "conversation_id",
                            "thread_id",
                            "thread_generation",
                            "task_id",
                        )
                    )
                    != (*identity, intent["task_id"])
                ):
                    raise CasConflictError("Run outcome changed")
                if slot == "adoption":
                    await cur.execute(
                        "UPDATE agent_run_outcomes SET context_commit_status='COMMITTED', "
                        "adoption_commit_id=%s,adoption_anchor_revision=%s,active_commit_id=NULL, "
                        "updated_at=now() WHERE run_id=%s AND execution_status='RUNNING' "
                        "AND active_commit_id=%s AND context_commit_status='PENDING'",
                        (commit_id, intent["target_anchor_revision"], intent["run_id"], commit_id),
                    )
                else:
                    await cur.execute(
                        "UPDATE agent_run_outcomes SET context_commit_status='COMMITTED', "
                        "execution_status=%s,task_status=%s,completion_commit_id=%s, "
                        "completion_anchor_revision=%s,active_commit_id=NULL,error=NULL, "
                        "final_answer=%s,sources=%s,model_call_usage=%s,run_usage=%s, "
                        "usage_complete=%s, "
                        "ended_at=COALESCE(ended_at,now()),reconciled_at=CASE WHEN %s THEN now() "
                        "ELSE reconciled_at END,updated_at=now() WHERE run_id=%s AND "
                        "execution_status='COMMIT_PENDING' AND active_commit_id=%s "
                        "AND context_commit_status='PENDING'",
                        (
                            terminal_execution_status,
                            terminal_task_status,
                            commit_id,
                            intent["target_anchor_revision"],
                            final_answer,
                            Jsonb(sources if sources is not None else outcome["sources"]),
                            Jsonb(
                                model_call_usage
                                if model_call_usage is not None
                                else outcome["model_call_usage"]
                            ),
                            Jsonb(run_usage if run_usage is not None else outcome["run_usage"]),
                            usage_complete
                            if usage_complete is not None
                            else outcome["usage_complete"],
                            is_reconcile,
                            intent["run_id"],
                            commit_id,
                        ),
                    )
                if cur.rowcount != 1:
                    raise CasConflictError("Run outcome update failed")
                if applied_revision is not None:
                    await cur.execute(
                        "UPDATE context_revision SET status='APPLIED',applied_checkpoint_id=%s "
                        "WHERE user_id=%s AND conversation_id=%s AND thread_generation=%s "
                        "AND revision=%s AND status='PUBLISHED'",
                        (
                            bound_checkpoint_id,
                            user_id,
                            conversation_id,
                            triplet.thread_generation,
                            applied_revision,
                        ),
                    )
                    if cur.rowcount != 1:
                        raise CasConflictError("Revision update failed")
                if published_override_id is not None:
                    await cur.execute(
                        "UPDATE context_run_override SET status='PUBLISHED',published_revision=%s, "
                        "updated_at=now() WHERE override_id=%s AND user_id=%s "
                        "AND conversation_id=%s "
                        "AND thread_id=%s AND thread_generation=%s AND status='CHECKPOINT_BOUND'",
                        (intent["target_anchor_revision"], published_override_id, *identity),
                    )
                    if cur.rowcount != 1:
                        raise CasConflictError("Override update failed")
                await cur.execute(
                    "UPDATE context_commit_intent SET status='FINALIZED',bound_checkpoint_id=%s, "
                    "updated_at=now() WHERE commit_id=%s AND status='PREPARED'",
                    (bound_checkpoint_id, commit_id),
                )
                if cur.rowcount != 1:
                    raise CasConflictError("Intent finalization failed")
                if on_before_commit is not None:
                    await on_before_commit(tx)
                return {"idempotent": False}

    async def execute_tx1_prepare_intent(
        self,
        *,
        user_id,
        conversation_id,
        triplet,
        commit_id,
        task_id,
        run_id,
        commit_kind,
        source_node,
        base_checkpoint_id,
        base_anchor_revision,
        target_anchor_revision,
        base_epoch_id,
        target_epoch_id,
        base_frontier_hash,
        target_frontier_hash,
        expected_output_channels,
        expected_output_digest,
        target_hot_message_ids,
        target_summary_id=None,
        source_override_id=None,
        output_digest_version="pending-output-v1",
        owner_instance_id=None,
        on_before_commit=None,
        conn=None,
    ):
        if (commit_kind, source_node) not in (
            ("EPOCH_ADOPTION", "supervisor"),
            ("TASK_COMPLETION", "run_finish"),
        ):
            raise ValueError("Invalid commit kind and source node")
        fields = {
            "commit_id": commit_id,
            "user_id": user_id,
            "conversation_id": conversation_id,
            "thread_id": triplet.thread_id,
            "thread_generation": triplet.thread_generation,
            "task_id": task_id,
            "run_id": run_id,
            "commit_kind": commit_kind,
            "source_node": source_node,
            "fencing_token": triplet.fencing_token,
            "base_checkpoint_id": base_checkpoint_id,
            "base_anchor_revision": base_anchor_revision,
            "target_anchor_revision": target_anchor_revision,
            "base_epoch_id": base_epoch_id,
            "target_epoch_id": target_epoch_id,
            "base_frontier_hash": base_frontier_hash,
            "target_frontier_hash": target_frontier_hash,
            "expected_output_channels": list(expected_output_channels),
            "expected_output_digest": expected_output_digest,
            "target_hot_message_ids": list(target_hot_message_ids),
            "target_summary_id": target_summary_id,
            "source_override_id": source_override_id,
            "output_digest_version": output_digest_version,
        }
        async with self._transaction(conn) as tx:
            await self._lock_and_verify_writer(
                tx,
                user_id=user_id,
                conversation_id=conversation_id,
                triplet=triplet,
                owner_instance_id=owner_instance_id,
            )
            async with tx.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    "SELECT block_id FROM approval_conflict_blocks WHERE thread_id=%s "
                    "AND thread_generation=%s AND status IN ('ACTIVE','RECONCILING') "
                    "ORDER BY block_id FOR UPDATE",
                    (triplet.thread_id, triplet.thread_generation),
                )
                if await cur.fetchone():
                    raise ApprovalConflictBlockedError("Thread has an active conflict")
                await cur.execute(
                    "SELECT * FROM context_commit_intent WHERE commit_id=%s OR "
                    "(user_id=%s AND conversation_id=%s AND thread_generation=%s "
                    "AND status='PREPARED') ORDER BY commit_id FOR UPDATE",
                    (commit_id, user_id, conversation_id, triplet.thread_generation),
                )
                existing = await cur.fetchall()
                if existing:
                    if (
                        len(existing) != 1
                        or existing[0]["status"] != "PREPARED"
                        or existing[0]["recovery_blocked"]
                        or any(existing[0][k] != v for k, v in fields.items())
                    ):
                        raise CommitIntentConflictError("Commit intent conflicts")
                    await cur.execute(
                        "SELECT active_commit_id FROM agent_run_outcomes WHERE run_id=%s "
                        "AND user_id=%s AND conversation_id=%s AND thread_id=%s "
                        "AND thread_generation=%s AND task_id=%s FOR UPDATE",
                        (
                            run_id,
                            user_id,
                            conversation_id,
                            triplet.thread_id,
                            triplet.thread_generation,
                            task_id,
                        ),
                    )
                    outcome = await cur.fetchone()
                    if not outcome or outcome["active_commit_id"] != commit_id:
                        raise CasConflictError("Active commit pointer does not match")
                    return True
                columns = list(fields)
                await cur.execute(
                    sql.SQL(
                        "INSERT INTO context_commit_intent ({},status,recovery_blocked) "
                        "VALUES ({},'PREPARED',false)"
                    ).format(
                        sql.SQL(",").join(map(sql.Identifier, columns)),
                        sql.SQL(",").join(sql.Placeholder() for _ in columns),
                    ),
                    tuple(fields.values()),
                )
                if cur.rowcount != 1:
                    raise CasConflictError("Intent insertion failed")
                slot = "adoption" if commit_kind == "EPOCH_ADOPTION" else "completion"
                new_status = "RUNNING" if slot == "adoption" else "COMMIT_PENDING"
                await cur.execute(
                    sql.SQL(
                        "UPDATE agent_run_outcomes SET execution_status=%s, "
                        "context_commit_status='PENDING',active_commit_id=%s,updated_at=now() "
                        "WHERE run_id=%s AND user_id=%s AND conversation_id=%s AND thread_id=%s "
                        "AND thread_generation=%s AND task_id=%s AND execution_status='RUNNING' "
                        "AND active_commit_id IS NULL AND {} IS NULL AND {} IS NULL"
                    ).format(
                        sql.Identifier(slot + "_commit_id"),
                        sql.Identifier(slot + "_anchor_revision"),
                    ),
                    (
                        new_status,
                        commit_id,
                        run_id,
                        user_id,
                        conversation_id,
                        triplet.thread_id,
                        triplet.thread_generation,
                        task_id,
                    ),
                )
                if cur.rowcount != 1:
                    raise CasConflictError("Run cannot prepare intent")
                if on_before_commit is not None:
                    await on_before_commit(tx)
                return False

    async def create_approval_conflict_block(
        self,
        *,
        user_id,
        conversation_id,
        triplet,
        block_id,
        task_id,
        old_run_id,
        conflict_type,
        evidence_summary,
        adoption_commit_id=None,
        adoption_anchor_revision=None,
        owner_instance_id=None,
        conn=None,
    ):
        if (adoption_commit_id is None) != (adoption_anchor_revision is None):
            raise ValueError("Adoption identity must be paired")
        async with self._transaction(conn) as tx:
            await self._lock_and_verify_writer(
                tx,
                user_id=user_id,
                conversation_id=conversation_id,
                triplet=triplet,
                owner_instance_id=owner_instance_id,
            )
            async with tx.cursor(row_factory=tuple_row) as cur:
                ident = (user_id, conversation_id, triplet.thread_id, triplet.thread_generation)
                await cur.execute(
                    "SELECT block_id FROM approval_conflict_blocks WHERE thread_id=%s "
                    "AND thread_generation=%s AND status IN ('ACTIVE','RECONCILING') "
                    "ORDER BY block_id FOR UPDATE",
                    (triplet.thread_id, triplet.thread_generation),
                )
                if await cur.fetchone():
                    raise ApprovalConflictBlockedError("Thread already has an active conflict")
                await cur.execute(
                    "SELECT commit_id,status,commit_kind,target_anchor_revision FROM "
                    "context_commit_intent WHERE user_id=%s AND conversation_id=%s "
                    "AND thread_id=%s "
                    "AND thread_generation=%s AND (status='PREPARED' OR commit_id=%s) "
                    "ORDER BY commit_id FOR UPDATE",
                    (*ident, adoption_commit_id),
                )
                intents = await cur.fetchall()
                if any(row[1] == "PREPARED" for row in intents):
                    raise CommitIntentConflictError("A commit is already prepared")
                if adoption_commit_id is not None:
                    if intents != [
                        (
                            adoption_commit_id,
                            "FINALIZED",
                            "EPOCH_ADOPTION",
                            adoption_anchor_revision,
                        )
                    ]:
                        raise CasConflictError("Adoption intent does not match")
                    await cur.execute(
                        "SELECT 1 FROM context_history_anchor WHERE user_id=%s AND "
                        "conversation_id=%s AND thread_id=%s AND thread_generation=%s "
                        "AND anchor_revision=%s FOR UPDATE",
                        (*ident, adoption_anchor_revision),
                    )
                    if not await cur.fetchone():
                        raise CasConflictError("Adoption anchor does not match")
                await cur.execute(
                    "SELECT execution_status,context_commit_status,adoption_commit_id,"
                    "adoption_anchor_revision FROM agent_run_outcomes WHERE run_id=%s "
                    "AND user_id=%s AND conversation_id=%s AND thread_id=%s "
                    "AND thread_generation=%s AND task_id=%s FOR UPDATE",
                    (old_run_id, *ident, task_id),
                )
                expected_status = "NONE" if adoption_commit_id is None else "COMMITTED"
                if await cur.fetchone() != (
                    "RUNNING",
                    expected_status,
                    adoption_commit_id,
                    adoption_anchor_revision,
                ):
                    raise CasConflictError("Source run does not match")
                await cur.execute(
                    "INSERT INTO approval_conflict_blocks "
                    "(block_id,user_id,conversation_id,thread_id,thread_generation,task_id,"
                    "old_run_id,adoption_commit_id,adoption_anchor_revision,conflict_type,"
                    "evidence_summary,status) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'ACTIVE')",
                    (
                        block_id,
                        *ident,
                        task_id,
                        old_run_id,
                        adoption_commit_id,
                        adoption_anchor_revision,
                        conflict_type,
                        Jsonb(evidence_summary),
                    ),
                )
                await cur.execute(
                    "UPDATE agent_run_outcomes SET execution_status='FAILED', "
                    "task_status='failed', "
                    "ended_at=COALESCE(ended_at,now()),updated_at=now() WHERE run_id=%s "
                    "AND execution_status='RUNNING' AND context_commit_status=%s",
                    (old_run_id, expected_status),
                )
                if cur.rowcount != 1:
                    raise CasConflictError("Source run changed")

    async def rebuild_session_lifecycle(
        self,
        *,
        user_id,
        conversation_id,
        thread_id,
        owner_instance_id,
        lease_ttl_seconds=30,
        conn=None,
    ) -> LeaseTriplet:
        if lease_ttl_seconds <= 0:
            raise ValueError("Lease duration must be positive")
        async with self._transaction(conn) as tx:
            async with tx.cursor(row_factory=tuple_row) as cur:
                await cur.execute(
                    "SELECT current_generation,lifecycle_state FROM thread_lifecycle_generations "
                    "WHERE thread_id=%s FOR UPDATE",
                    (thread_id,),
                )
                row = await cur.fetchone()
                if row is None or row[1] != "DELETED":
                    raise SessionLifecycleBlockedError("Thread is not deleted")
                generation = row[0] + 1
                await cur.execute(
                    "SELECT thread_id FROM sessions WHERE user_id=%s AND conversation_id=%s "
                    "FOR UPDATE",
                    (user_id, conversation_id),
                )
                session = await cur.fetchone()
                if session is not None and session[0] != thread_id:
                    raise GenerationMismatchError("Session does not match thread")
                await cur.execute(
                    "SELECT thread_id FROM session_leases WHERE thread_id=%s FOR UPDATE",
                    (thread_id,),
                )
                if await cur.fetchone():
                    raise SessionLifecycleBlockedError("Deleted thread still has a lease")
                await cur.execute(
                    "SELECT block_id FROM approval_conflict_blocks WHERE thread_id=%s "
                    "AND status IN ('ACTIVE','RECONCILING') ORDER BY block_id FOR UPDATE",
                    (thread_id,),
                )
                if await cur.fetchone():
                    raise SessionLifecycleBlockedError("Thread has an active conflict")
                for table in ("checkpoints", "checkpoint_blobs", "checkpoint_writes"):
                    await cur.execute("SELECT to_regclass(%s)", ("public." + table,))
                    if (await cur.fetchone())[0] is not None:
                        await cur.execute(
                            sql.SQL("SELECT 1 FROM {} WHERE thread_id=%s LIMIT 1").format(
                                sql.Identifier("public", table)
                            ),
                            (str(thread_id),),
                        )
                        if await cur.fetchone():
                            raise SessionLifecycleBlockedError("Thread retains checkpoints")
                await cur.execute(
                    "UPDATE thread_lifecycle_generations SET current_generation=%s, "
                    "lifecycle_state='ACTIVE',updated_at=now() WHERE thread_id=%s "
                    "AND lifecycle_state='DELETED' AND current_generation=%s",
                    (generation, thread_id, generation - 1),
                )
                if cur.rowcount != 1:
                    raise CasConflictError("Thread rebuild failed")
                if session is None:
                    await cur.execute(
                        "INSERT INTO sessions(user_id,conversation_id,thread_id) VALUES (%s,%s,%s)",
                        (user_id, conversation_id, thread_id),
                    )
                await cur.execute(
                    "INSERT INTO session_leases "
                    "(thread_id,thread_generation,owner_instance_id,fencing_token,lease_expires_at,"
                    "status) VALUES (%s,%s,%s,1,clock_timestamp()+make_interval(secs => %s),"
                    "'ACTIVE')",
                    (thread_id, generation, owner_instance_id, lease_ttl_seconds),
                )
                if cur.rowcount != 1:
                    raise CasConflictError("Lease initialization failed")
                return LeaseTriplet(thread_id, generation, 1)

    async def close_session_lifecycle(
        self,
        *,
        user_id,
        conversation_id,
        thread_id,
        expected_generation,
        conn=None,
    ) -> bool:
        triplet = LeaseTriplet(thread_id, expected_generation, 0)
        async with self._transaction(conn) as tx:
            await self._lock_identity(
                tx,
                user_id=user_id,
                conversation_id=conversation_id,
                triplet=triplet,
            )
            async with tx.cursor(row_factory=tuple_row) as cur:
                await cur.execute(
                    "SELECT thread_id FROM session_leases WHERE thread_id=%s FOR UPDATE",
                    (thread_id,),
                )
                checks = (
                    ("approval_conflict_blocks", "block_id", "status IN ('ACTIVE','RECONCILING')"),
                    ("context_commit_intent", "commit_id", "status='PREPARED'"),
                    (
                        "agent_run_outcomes",
                        "run_id",
                        "execution_status IN ('RUNNING','COMMIT_PENDING')",
                    ),
                    ("refund_requests", "application_id", "status='PENDING'"),
                    ("approvals", "approval_id", "decision='PENDING'"),
                )
                for table, key, predicate in checks:
                    query = sql.SQL(
                        "SELECT {} FROM {} WHERE thread_id=%s AND thread_generation=%s AND {} "
                        "ORDER BY {} FOR UPDATE"
                    ).format(
                        sql.Identifier(key),
                        sql.Identifier("public", table),
                        sql.SQL(predicate),
                        sql.Identifier(key),
                    )
                    await cur.execute(query, (thread_id, expected_generation))
                    if await cur.fetchone():
                        raise SessionLifecycleBlockedError(f"Active records in {table}")
                for table in ("checkpoint_writes", "checkpoint_blobs", "checkpoints"):
                    await cur.execute("SELECT to_regclass(%s)", ("public." + table,))
                    if (await cur.fetchone())[0] is not None:
                        await cur.execute(
                            sql.SQL("DELETE FROM {} WHERE thread_id=%s").format(
                                sql.Identifier("public", table)
                            ),
                            (str(thread_id),),
                        )
                await cur.execute("DELETE FROM session_leases WHERE thread_id=%s", (thread_id,))
                await cur.execute(
                    "UPDATE thread_lifecycle_generations SET lifecycle_state='DELETED', "
                    "updated_at=now() WHERE thread_id=%s AND current_generation=%s "
                    "AND lifecycle_state='ACTIVE'",
                    (thread_id, expected_generation),
                )
                if cur.rowcount != 1:
                    raise CasConflictError("Thread lifecycle changed")
                await cur.execute(
                    "SELECT EXISTS(SELECT 1 FROM refund_requests WHERE user_id=%s "
                    "AND conversation_id=%s)",
                    (user_id, conversation_id),
                )
                if (await cur.fetchone())[0]:
                    return False
                try:
                    async with tx.transaction():
                        await cur.execute(
                            "DELETE FROM sessions WHERE user_id=%s AND conversation_id=%s "
                            "AND thread_id=%s",
                            (user_id, conversation_id, thread_id),
                        )
                        if cur.rowcount != 1:
                            raise CasConflictError("Session deletion failed")
                except ForeignKeyViolation:
                    return False
                return True

    async def ensure_session_and_generation(
        self,
        user_id,
        conversation_id,
        thread_id,
        *,
        conn=None,
    ):
        async with self._transaction(conn) as tx:
            await tx.execute(
                "INSERT INTO thread_lifecycle_generations "
                "(thread_id,current_generation,lifecycle_state) "
                "VALUES (%s,1,'ACTIVE') ON CONFLICT (thread_id) DO NOTHING",
                (thread_id,),
            )
            async with tx.cursor(row_factory=tuple_row) as cur:
                await cur.execute(
                    "SELECT current_generation,lifecycle_state FROM thread_lifecycle_generations "
                    "WHERE thread_id=%s FOR UPDATE",
                    (thread_id,),
                )
                generation, state = await cur.fetchone()
                if state != "ACTIVE":
                    raise SessionLifecycleBlockedError("Deleted thread requires explicit rebuild")
                await cur.execute(
                    "INSERT INTO sessions(user_id,conversation_id,thread_id) VALUES (%s,%s,%s) "
                    "ON CONFLICT (user_id,conversation_id) DO NOTHING",
                    (user_id, conversation_id, thread_id),
                )
                await cur.execute(
                    "SELECT thread_id FROM sessions WHERE user_id=%s AND conversation_id=%s "
                    "FOR UPDATE",
                    (user_id, conversation_id),
                )
                if (await cur.fetchone())[0] != thread_id:
                    raise GenerationMismatchError("Session does not match thread")
                return generation

    async def admit_run(
        self,
        *,
        user_id,
        conversation_id,
        triplet,
        run_id,
        task_id,
        execution_mode="NORMAL",
        owner_instance_id=None,
        conn=None,
    ):
        if execution_mode not in ("NORMAL", "RESUME"):
            raise ValueError("Run admission supports NORMAL or RESUME")
        async with self._transaction(conn) as tx:
            await self._lock_and_verify_writer(
                tx,
                user_id=user_id,
                conversation_id=conversation_id,
                triplet=triplet,
                owner_instance_id=owner_instance_id,
            )
            async with tx.cursor(row_factory=tuple_row) as cur:
                identity = (triplet.thread_id, triplet.thread_generation)
                await cur.execute(
                    "SELECT block_id FROM approval_conflict_blocks WHERE thread_id=%s "
                    "AND thread_generation=%s AND (status IN ('ACTIVE','RECONCILING') "
                    "OR (status='TERMINATED' AND task_id=%s)) ORDER BY block_id FOR UPDATE",
                    (*identity, task_id),
                )
                if await cur.fetchone():
                    raise ApprovalConflictBlockedError("Approval conflict blocks run")
                await cur.execute(
                    "SELECT commit_id FROM context_commit_intent WHERE thread_id=%s "
                    "AND thread_generation=%s AND status='PREPARED' ORDER BY commit_id FOR UPDATE",
                    identity,
                )
                if await cur.fetchone():
                    raise CommitIntentConflictError("A commit is already prepared")
                await cur.execute(
                    "SELECT run_id FROM agent_run_outcomes WHERE thread_id=%s AND "
                    "thread_generation=%s AND execution_status IN ('RUNNING','COMMIT_PENDING') "
                    "ORDER BY run_id FOR UPDATE",
                    identity,
                )
                if await cur.fetchone():
                    raise CasConflictError("A run is already in flight")
                await cur.execute(
                    "SELECT COALESCE(MAX(task_run_seq),0)+1 FROM agent_run_outcomes "
                    "WHERE user_id=%s AND conversation_id=%s AND thread_generation=%s "
                    "AND task_id=%s",
                    (user_id, conversation_id, triplet.thread_generation, task_id),
                )
                seq = (await cur.fetchone())[0]
                await cur.execute(
                    "INSERT INTO agent_run_outcomes "
                    "(run_id,user_id,conversation_id,thread_id,thread_generation,task_id,"
                    "execution_mode,task_run_seq,workflow_id,fencing_token,execution_status,"
                    "task_status,context_commit_status) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'RUNNING','running','NONE')",
                    (
                        run_id,
                        user_id,
                        conversation_id,
                        triplet.thread_id,
                        triplet.thread_generation,
                        task_id,
                        execution_mode,
                        seq,
                        task_id,
                        triplet.fencing_token,
                    ),
                )
                if cur.rowcount != 1:
                    raise CasConflictError("Run admission failed")
                return seq

    async def transition_approval_conflict_block(
        self,
        *,
        user_id,
        conversation_id,
        triplet,
        block_id,
        expected_version,
        target_status,
        owner_instance_id=None,
        conn=None,
    ):
        if target_status not in ("RECONCILING", "RESOLVED", "TERMINATED"):
            raise ValueError("Invalid conflict transition")
        async with self._transaction(conn) as tx:
            await self._lock_and_verify_writer(
                tx,
                user_id=user_id,
                conversation_id=conversation_id,
                triplet=triplet,
                owner_instance_id=owner_instance_id,
            )
            cur = await tx.execute(
                "UPDATE approval_conflict_blocks SET status=%s, version=version+1, "
                "closed_at=CASE WHEN %s IN ('RESOLVED','TERMINATED') THEN now() ELSE NULL END "
                "WHERE block_id=%s AND user_id=%s AND conversation_id=%s AND thread_id=%s "
                "AND thread_generation=%s AND version=%s AND "
                "(status='ACTIVE' OR (status='RECONCILING' AND %s IN ('RESOLVED','TERMINATED'))) ",
                (
                    target_status,
                    target_status,
                    block_id,
                    user_id,
                    conversation_id,
                    triplet.thread_id,
                    triplet.thread_generation,
                    expected_version,
                    target_status,
                ),
            )
            if cur.rowcount != 1:
                raise CasConflictError("Conflict block transition failed")

    @asynccontextmanager
    async def _transaction(self, conn=None):
        if conn is not None:
            if conn.info.transaction_status != TransactionStatus.INTRANS:
                raise V7RepositoryError("External connection requires an active transaction")
            async with conn.transaction():
                yield conn
            return
        async with self.pool.connection() as connection:
            async with connection.transaction():
                yield connection

    async def _lock_identity(self, conn, *, user_id, conversation_id, triplet):
        async with conn.cursor(row_factory=tuple_row) as cur:
            await cur.execute(
                "SELECT current_generation, lifecycle_state FROM thread_lifecycle_generations "
                "WHERE thread_id=%s FOR UPDATE",
                (triplet.thread_id,),
            )
            generation = await cur.fetchone()
            if generation != (triplet.thread_generation, "ACTIVE"):
                raise GenerationMismatchError("Thread generation is not active")
            await cur.execute(
                "SELECT thread_id FROM sessions WHERE user_id=%s AND conversation_id=%s FOR UPDATE",
                (user_id, conversation_id),
            )
            session = await cur.fetchone()
            if session is None or session[0] != triplet.thread_id:
                raise GenerationMismatchError("Session does not match thread")

    async def _lock_and_verify_writer(
        self,
        conn,
        *,
        user_id,
        conversation_id,
        triplet,
        owner_instance_id=None,
    ):
        await self._lock_identity(
            conn,
            user_id=user_id,
            conversation_id=conversation_id,
            triplet=triplet,
        )
        async with conn.cursor(row_factory=tuple_row) as cur:
            await cur.execute(
                "SELECT thread_generation, fencing_token, owner_instance_id, status "
                "FROM session_leases WHERE thread_id=%s FOR UPDATE",
                (triplet.thread_id,),
            )
            lease = await cur.fetchone()
            if (
                lease is None
                or lease[0] != triplet.thread_generation
                or lease[1] != triplet.fencing_token
                or lease[3] != "ACTIVE"
                or (owner_instance_id is not None and lease[2] != owner_instance_id)
            ):
                raise StaleFencingTokenError("Lease identity is stale")
            await cur.execute(
                "SELECT lease_expires_at > clock_timestamp() FROM session_leases "
                "WHERE thread_id=%s",
                (triplet.thread_id,),
            )
            if not (await cur.fetchone())[0]:
                raise StaleFencingTokenError("Lease has expired")

    async def renew_lease(
        self,
        *,
        user_id,
        conversation_id,
        triplet,
        owner_instance_id,
        duration: timedelta,
        conn=None,
    ):
        if duration <= timedelta(0):
            raise ValueError("Lease duration must be positive")
        async with self._transaction(conn) as tx:
            await self._lock_and_verify_writer(
                tx,
                user_id=user_id,
                conversation_id=conversation_id,
                triplet=triplet,
                owner_instance_id=owner_instance_id,
            )
            cur = await tx.execute(
                "UPDATE session_leases SET lease_expires_at=clock_timestamp()+%s, "
                "updated_at=clock_timestamp() WHERE thread_id=%s",
                (duration, triplet.thread_id),
            )
            if cur.rowcount != 1:
                raise CasConflictError("Lease renewal failed")

    async def acquire_or_takeover_lease(
        self,
        *,
        user_id,
        conversation_id,
        thread_id: UUID,
        thread_generation: int,
        owner_instance_id: str,
        duration: timedelta,
        conn=None,
    ) -> LeaseTriplet:
        if duration <= timedelta(0):
            raise ValueError("Lease duration must be positive")
        identity = LeaseTriplet(thread_id, thread_generation, 0)
        async with self._transaction(conn) as tx:
            await self._lock_identity(
                tx,
                user_id=user_id,
                conversation_id=conversation_id,
                triplet=identity,
            )
            async with tx.cursor(row_factory=tuple_row) as cur:
                await cur.execute(
                    "SELECT thread_generation, fencing_token, status FROM session_leases "
                    "WHERE thread_id=%s FOR UPDATE",
                    (thread_id,),
                )
                lease = await cur.fetchone()
                if lease is None:
                    await cur.execute(
                        "INSERT INTO session_leases "
                        "(thread_id, thread_generation, owner_instance_id, fencing_token, "
                        "lease_expires_at, status) VALUES "
                        "(%s,%s,%s,1,clock_timestamp()+%s,'ACTIVE')",
                        (thread_id, thread_generation, owner_instance_id, duration),
                    )
                    token = 1
                else:
                    if lease[0] != thread_generation:
                        raise GenerationMismatchError("Lease generation does not match")
                    await cur.execute(
                        "SELECT status='ACTIVE' AND lease_expires_at > clock_timestamp() "
                        "FROM session_leases WHERE thread_id=%s",
                        (thread_id,),
                    )
                    if (await cur.fetchone())[0]:
                        raise LeaseConflictError("Lease is already active")
                    token = lease[1] + 1
                    await cur.execute(
                        "UPDATE session_leases SET owner_instance_id=%s, fencing_token=%s, "
                        "lease_expires_at=clock_timestamp()+%s, status='ACTIVE', "
                        "updated_at=clock_timestamp() WHERE thread_id=%s",
                        (owner_instance_id, token, duration, thread_id),
                    )
                    if cur.rowcount != 1:
                        raise CasConflictError("Lease takeover failed")
                return LeaseTriplet(thread_id, thread_generation, token)

    async def release_lease(
        self,
        *,
        user_id,
        conversation_id,
        triplet,
        owner_instance_id,
        conn=None,
    ):
        async with self._transaction(conn) as tx:
            await self._lock_and_verify_writer(
                tx,
                user_id=user_id,
                conversation_id=conversation_id,
                triplet=triplet,
                owner_instance_id=owner_instance_id,
            )
            cur = await tx.execute(
                "UPDATE session_leases SET status='RELEASED', updated_at=clock_timestamp() "
                "WHERE thread_id=%s",
                (triplet.thread_id,),
            )
            if cur.rowcount != 1:
                raise CasConflictError("Lease release failed")


def compute_reconcile_binding_digest(
    *,
    reconcile_run_id: str,
    source_run_id: str,
    user_id: str,
    conversation_id: str,
    thread_id: UUID,
    task_id: str,
    operation_id: UUID,
    source_approval_id: UUID,
    source_call_id: str,
    expected_call_digest: str,
    checkpoint_ns: str,
    checkpoint_id: str,
) -> str:
    """Hash the versioned, NFC-normalized binding identity."""
    fields = {
        "version": "reconcile-binding-v1",
        "reconcile_run_id": reconcile_run_id,
        "source_run_id": source_run_id,
        "user_id": user_id,
        "conversation_id": conversation_id,
        "thread_id": str(UUID(str(thread_id))),
        "task_id": task_id,
        "operation_id": str(UUID(str(operation_id))),
        "source_approval_id": str(UUID(str(source_approval_id))),
        "source_call_id": source_call_id,
        "expected_call_digest": expected_call_digest,
        "checkpoint_ns": checkpoint_ns,
        "checkpoint_id": checkpoint_id,
    }
    normalized = {key: unicodedata.normalize("NFC", value) for key, value in fields.items()}
    encoded = json.dumps(normalized, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()
