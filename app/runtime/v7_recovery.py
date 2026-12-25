"""Building blocks for fenced V7 recovery.

The recovery engine classifies durable state and reconciles interrupted runs.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID, uuid4

import psycopg
from langgraph.types import StateSnapshot
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import PoolClosed, PoolTimeout

from app.context.models import SessionIdentity
from app.context.v7_repository import (
    CasConflictError,
    CommitIntentConflictError,
    ReconcileBindingConflictError,
    compute_reconcile_binding_digest,
)
from app.domain.refunds import canonical_digest
from app.graph.contracts import GraphProtocolError
from app.infrastructure.fenced_checkpoint import FencingContext, fencing_scope
from app.runtime.context import RefundRecoveryContext
from app.runtime.pending_writes import build_recovery_config, verify_pending_writes_proofs
from app.runtime.selection_reservation import SelectionReservation
from app.runtime.v7_coordinator import V7RuntimeCoordinator, compute_checkpoint_frontier
from app.workflows.approvals import InterruptBindingRequest, application_subject


@dataclass(frozen=True, slots=True)
class RecoveryResult:
    state: str
    action: str
    commit_id: str | None = None
    run_id: str | None = None
    reconcile_run_id: str | None = None
    conflict_block_id: str | None = None
    error_code: str | None = None
    detail: dict[str, Any] = field(default_factory=dict)


class V7RecoveryEngine:
    def __init__(
        self,
        coordinator: V7RuntimeCoordinator,
        graph,
        *,
        approval_service=None,
        refund_service=None,
        context_manager=None,
        inspect_refund_checkpoint=None,
    ):
        self.coordinator = coordinator
        self._graph = graph
        self._approval_service = approval_service
        self._refund_service = refund_service
        self._context_manager = context_manager
        self._inspect_refund_checkpoint = inspect_refund_checkpoint

    async def _load_summary_text(
        self, user_id: str, conversation_id: str, summary_id: str | None
    ) -> str | None:
        if summary_id is None or self._context_manager is None:
            return None
        summary = await self._context_manager.repository.get_summary(
            SessionIdentity(user_id=user_id, conversation_id=conversation_id), summary_id
        )
        return summary.text if summary is not None else None

    async def _has_superseded_anchor(
        self, user_id: str, conversation_id: str, thread_generation: int, frontier_hash: str
    ) -> bool:
        async with self.coordinator.repo.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT 1 FROM context_history_anchor WHERE user_id=%s AND conversation_id=%s "
                "AND thread_generation=%s AND status='SUPERSEDED' AND frontier_hash=%s LIMIT 1",
                (user_id, conversation_id, thread_generation, frontier_hash),
            )
            return await cur.fetchone() is not None

    async def _finalize_intent_tx2(
        self, *, ctx: FencingContext, intent, saved, on_before_tx2_commit=None
    ) -> dict:
        values = saved.checkpoint["channel_values"]
        ref = values.get("context_ref")
        summary = await self._load_summary_text(
            ctx.user_id, ctx.conversation_id, ref["summary_id"] if ref else None
        )
        frontier, _, last = compute_checkpoint_frontier(values, summary_text=summary)
        kwargs = dict(
            user_id=ctx.user_id,
            conversation_id=ctx.conversation_id,
            triplet=ctx.triplet,
            commit_id=intent["commit_id"],
            bound_checkpoint_id=saved.config["configurable"]["checkpoint_id"],
            recomputed_frontier_hash=frontier.frontier_hash,
            last_message_id=last,
            summary_content_hash=frontier.summary_content_hash,
            published_override_id=intent.get("source_override_id"),
            owner_instance_id=ctx.owner_instance_id,
            on_before_commit=on_before_tx2_commit,
        )
        if intent["commit_kind"] == "EPOCH_ADOPTION":
            kwargs["applied_revision"] = intent["target_epoch_id"]
        else:
            from app.runtime.models import TaskStatus

            status = TaskStatus(values["task_status"])
            outcome = await self.coordinator.get_run_outcome(
                user_id=ctx.user_id, conversation_id=ctx.conversation_id, run_id=intent["run_id"]
            )
            kwargs.update(
                terminal_execution_status=(
                    "COMPLETED" if status is TaskStatus.COMPLETED else "REJECTED"
                ),
                terminal_task_status=status.value,
                final_answer=values.get("final_answer"),
                sources=[
                    s.model_dump(mode="json") if hasattr(s, "model_dump") else s
                    for s in values.get("sources", [])
                ],
                model_call_usage=values.get("model_call_usage", {"model_attempts": 0}),
                run_usage=values.get("run_usage", {"tool_calls": 0, "active_elapsed_ms": 0}),
                usage_complete=True,
                is_reconcile=outcome["execution_mode"] == "RECONCILE",
            )
        return await self.coordinator.repo.execute_tx2_finalize_commit(**kwargs)

    async def read_raw_checkpoint_writes(
        self, *, thread_id: str, checkpoint_ns: str, checkpoint_id: str
    ) -> list[dict[str, Any]]:
        async with self.coordinator.repo.pool.connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    "SELECT task_id, task_path, idx, channel, type, blob FROM checkpoint_writes "
                    "WHERE thread_id=%s AND checkpoint_ns=%s AND checkpoint_id=%s "
                    "ORDER BY task_id, idx ASC",
                    (thread_id, checkpoint_ns, checkpoint_id),
                )
                rows = await cur.fetchall()
        for row in rows:
            row["value"] = self._graph.checkpointer.serde.loads_typed(
                (row["type"], bytes(row["blob"]) if row["blob"] is not None else b"")
            )
        return rows

    async def read_task_refund_and_approval_facts(
        self,
        *,
        user_id: str,
        conversation_id: str,
        thread_id: UUID,
        thread_generation: int,
        task_id: str,
        conn=None,
    ) -> tuple[list[dict], list[dict]]:
        async def read(connection):
            async with connection.cursor(row_factory=dict_row) as cur:
                identity = (user_id, conversation_id, thread_id, thread_generation, task_id)
                await cur.execute(
                    "SELECT * FROM refund_requests WHERE user_id=%s AND conversation_id=%s "
                    "AND thread_id=%s AND thread_generation=%s AND task_id=%s",
                    identity,
                )
                refunds = await cur.fetchall()
                await cur.execute(
                    "SELECT * FROM approvals WHERE user_id=%s AND conversation_id=%s "
                    "AND thread_id=%s AND thread_generation=%s "
                    "AND subject_snapshot->>'task_id'=%s",
                    identity,
                )
                return refunds, await cur.fetchall()

        if conn is not None:
            return await read(conn)
        async with self.coordinator.repo.pool.connection() as connection:
            async with connection.transaction():
                await connection.execute(
                    "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"
                )
                return await read(connection)

    async def converge_orphan_outcome(
        self,
        *,
        ctx: FencingContext,
        run_id: str,
        target_execution_status: str,
        target_task_status: str,
        error: dict | None = None,
    ) -> None:
        async with self.coordinator.repo.pool.connection() as conn:
            async with conn.transaction():
                await self.coordinator.repo._lock_and_verify_writer(
                    conn,
                    user_id=ctx.user_id,
                    conversation_id=ctx.conversation_id,
                    triplet=ctx.triplet,
                    owner_instance_id=ctx.owner_instance_id,
                )
                cur = await conn.execute(
                    "UPDATE agent_run_outcomes SET execution_status=%s, task_status=%s, "
                    "error=%s, usage_complete=false, ended_at=COALESCE(ended_at, now()), "
                    "updated_at=now() WHERE run_id=%s AND user_id=%s AND conversation_id=%s "
                    "AND thread_id=%s AND thread_generation=%s AND execution_status='RUNNING' "
                    "AND active_commit_id IS NULL "
                    "AND context_commit_status IN ('NONE','COMMITTED')",
                    (
                        target_execution_status,
                        target_task_status,
                        Jsonb(error) if error else None,
                        run_id,
                        ctx.user_id,
                        ctx.conversation_id,
                        ctx.thread_id,
                        ctx.thread_generation,
                    ),
                )
                if cur.rowcount != 1:
                    raise CasConflictError("Orphan outcome transition failed")

    async def _update_failed_reconcile_error(self, ctx, outcome, error):
        async with self.coordinator.repo.pool.connection() as conn:
            async with conn.transaction():
                await self.coordinator.repo._lock_and_verify_writer(
                    conn,
                    user_id=ctx.user_id,
                    conversation_id=ctx.conversation_id,
                    triplet=ctx.triplet,
                    owner_instance_id=ctx.owner_instance_id,
                )
                cur = await conn.execute(
                    "UPDATE agent_run_outcomes SET error=%s, updated_at=now() "
                    "WHERE run_id=%s AND user_id=%s AND conversation_id=%s AND thread_id=%s "
                    "AND thread_generation=%s AND execution_status='FAILED' "
                    "AND active_commit_id IS NULL "
                    "AND context_commit_status IN ('NONE','COMMITTED','FAILED')",
                    (
                        Jsonb(error),
                        outcome["run_id"],
                        ctx.user_id,
                        ctx.conversation_id,
                        ctx.thread_id,
                        ctx.thread_generation,
                    ),
                )
                if cur.rowcount != 1:
                    raise CasConflictError("Failed outcome error update failed")

    async def transition_conflict_block(
        self, *, ctx: FencingContext, block_id: UUID, expected_version: int, target_status: str
    ) -> None:
        await self.coordinator.repo.transition_approval_conflict_block(
            user_id=ctx.user_id,
            conversation_id=ctx.conversation_id,
            triplet=ctx.triplet,
            block_id=block_id,
            expected_version=expected_version,
            target_status=target_status,
            owner_instance_id=ctx.owner_instance_id,
        )

    async def _frontier(self, ctx, saved):
        values = saved.checkpoint["channel_values"]
        ref = values.get("context_ref")
        summary = await self._load_summary_text(
            ctx.user_id, ctx.conversation_id, ref["summary_id"] if ref else None
        )
        return compute_checkpoint_frontier(values, summary_text=summary)[0]

    @staticmethod
    def _base_matches(anchor, intent):
        return (anchor["anchor_revision"] if anchor else None) == intent[
            "base_anchor_revision"
        ] and (anchor["frontier_hash"] if anchor else None) == intent["base_frontier_hash"]

    async def _proof(self, ctx, intent, saved, outcome):
        rows = await self.read_raw_checkpoint_writes(
            thread_id=str(ctx.thread_id),
            checkpoint_ns="",
            checkpoint_id=intent["base_checkpoint_id"],
        )
        summary = await self._load_summary_text(
            ctx.user_id, ctx.conversation_id, intent.get("target_summary_id")
        )
        return verify_pending_writes_proofs(
            graph=self._graph,
            raw_write_rows=rows,
            saved_tuple=saved,
            intent=intent,
            summary_text=summary,
            is_resume_or_reconcile=bool(
                outcome and outcome["execution_mode"] in ("RESUME", "RECONCILE")
            ),
        )

    async def _conflict(self, ctx, outcome, conflict_type, evidence):
        block_id = uuid4()
        kwargs = dict(
            user_id=ctx.user_id,
            conversation_id=ctx.conversation_id,
            triplet=ctx.triplet,
            block_id=block_id,
            task_id=outcome["task_id"],
            old_run_id=outcome["run_id"],
            conflict_type=conflict_type,
            evidence_summary=evidence,
            adoption_commit_id=outcome["adoption_commit_id"],
            adoption_anchor_revision=outcome["adoption_anchor_revision"],
            owner_instance_id=ctx.owner_instance_id,
        )
        if hasattr(self.coordinator.repo, "pool") and self.coordinator.repo.pool is not None:
            async with self.coordinator.repo.pool.connection() as conn:
                async with conn.transaction():
                    if outcome["execution_status"] == "FAILED":
                        await self.coordinator.repo._lock_and_verify_writer(
                            conn,
                            user_id=ctx.user_id,
                            conversation_id=ctx.conversation_id,
                            triplet=ctx.triplet,
                            owner_instance_id=ctx.owner_instance_id,
                        )
                        cur = await conn.execute(
                            "SELECT 1 FROM agent_run_outcomes WHERE run_id=%s AND user_id=%s "
                            "AND conversation_id=%s AND thread_id=%s AND thread_generation=%s "
                            "AND task_id=%s AND execution_status='FAILED' "
                            "AND active_commit_id IS NULL "
                            "AND context_commit_status IN ('NONE','COMMITTED','FAILED') FOR UPDATE",
                            (
                                outcome["run_id"],
                                ctx.user_id,
                                ctx.conversation_id,
                                ctx.thread_id,
                                ctx.thread_generation,
                                outcome["task_id"],
                            ),
                        )
                        if not await cur.fetchone():
                            raise CasConflictError("Conflict source outcome changed")
                        await conn.execute(
                            "INSERT INTO approval_conflict_blocks "
                            "(block_id,user_id,conversation_id,thread_id,thread_generation,task_id,"
                            "old_run_id,adoption_commit_id,adoption_anchor_revision,conflict_type,"
                            "evidence_summary,status) "
                            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'ACTIVE')",
                            (
                                block_id,
                                ctx.user_id,
                                ctx.conversation_id,
                                ctx.thread_id,
                                ctx.thread_generation,
                                outcome["task_id"],
                                outcome["run_id"],
                                outcome["adoption_commit_id"],
                                outcome["adoption_anchor_revision"],
                                conflict_type,
                                Jsonb(evidence),
                            ),
                        )
                    else:
                        await self.coordinator.repo.create_approval_conflict_block(
                            **kwargs, conn=conn
                        )
                    cur = await conn.execute(
                        "UPDATE agent_run_outcomes SET error=%s, updated_at=now() "
                        "WHERE run_id=%s AND user_id=%s AND conversation_id=%s "
                        "AND thread_id=%s AND thread_generation=%s AND execution_status='FAILED'",
                        (
                            Jsonb(
                                {
                                    "code": "approval_interrupt_conflict",
                                    "message": (
                                        "Approval interrupt conflict detected; "
                                        "manual reconciliation required."
                                    ),
                                }
                            ),
                            outcome["run_id"],
                            ctx.user_id,
                            ctx.conversation_id,
                            ctx.thread_id,
                            ctx.thread_generation,
                        ),
                    )
                    if cur.rowcount != 1:
                        raise CasConflictError("Conflict outcome error update failed")
        else:
            await self.coordinator.repo.create_approval_conflict_block(**kwargs)
        return RecoveryResult(
            state="5a_conflict",
            action="conflict_blocked",
            run_id=outcome["run_id"],
            conflict_block_id=str(block_id),
            error_code="approval_interrupt_conflict",
        )

    async def _classify_state_5a(
        self, *, ctx: FencingContext, outcome: Mapping[str, Any], anchor: Mapping[str, Any] | None
    ) -> RecoveryResult:
        run_id = outcome["run_id"]
        adopted = outcome["adoption_commit_id"] is not None
        if (
            adopted
            and (
                outcome["adoption_anchor_revision"] is None
                or outcome["context_commit_status"] not in ("COMMITTED", "FAILED")
                or anchor is None
            )
            or not adopted
            and (
                outcome["adoption_anchor_revision"] is not None
                or outcome["context_commit_status"] not in ("NONE", "FAILED")
            )
        ):
            return RecoveryResult(
                state="10", action="fail_closed", run_id=run_id, error_code="state_unavailable"
            )
        unknown = RecoveryResult(
            state="5a_unknown", action="keep_running", run_id=run_id, error_code="state_unavailable"
        )
        try:
            refunds, approvals = await self.read_task_refund_and_approval_facts(
                user_id=ctx.user_id,
                conversation_id=ctx.conversation_id,
                thread_id=ctx.thread_id,
                thread_generation=ctx.thread_generation,
                task_id=outcome["task_id"],
            )
        except (psycopg.Error, PoolClosed, PoolTimeout, OSError):
            return unknown
        for refund in refunds:
            if refund["status"] != "SUCCEEDED":
                continue
            matched = [a for a in approvals if a["application_id"] == refund["application_id"]]
            evidence = {
                "operation_id": str(refund["operation_id"]),
                "application_id": str(refund["application_id"]),
            }
            if len(matched) != 1:
                return await self._conflict(ctx, outcome, "operation_conflict", evidence)
            approval = matched[0]
            subject = application_subject(refund)
            result = refund["execution_result"]
            if (
                refund["user_id"] != ctx.user_id
                or refund["conversation_id"] != ctx.conversation_id
                or refund["thread_id"] != ctx.thread_id
                or refund["thread_generation"] != ctx.thread_generation
                or refund["task_id"] != outcome["task_id"]
                or refund["workflow_id"] != outcome["task_id"]
                or refund["args_digest"] != canonical_digest(refund["canonical_args"])
                or approval["user_id"] != ctx.user_id
                or approval["conversation_id"] != ctx.conversation_id
                or approval["thread_id"] != ctx.thread_id
                or approval["thread_generation"] != ctx.thread_generation
                or approval["decision"] != "APPROVED"
                or approval["subject_snapshot"] != subject
                or approval["subject_digest"] != canonical_digest(subject)
                or not isinstance(result, dict)
                or result.get("operation_id") != str(refund["operation_id"])
                or result.get("order_id") != refund["order_id"]
                or result.get("amount") != f"{refund['amount']:.2f}"
                or result.get("currency") != refund["currency"]
                or result.get("simulated") is not True
            ):
                return await self._conflict(ctx, outcome, "operation_conflict", evidence)
            if any(
                not approval.get(key) for key in ("interrupt_id", "checkpoint_ns", "checkpoint_id")
            ):
                return unknown
            error = {
                "code": "run_interrupted_reconcile_required",
                "message": "Refund succeeded; controlled reconciliation required.",
            }
            if outcome["execution_status"] == "FAILED":
                if (outcome.get("error") or {}).get("code") != error["code"]:
                    await self._update_failed_reconcile_error(ctx, outcome, error)
            else:
                await self.converge_orphan_outcome(
                    ctx=ctx,
                    run_id=run_id,
                    target_execution_status="FAILED",
                    target_task_status="failed",
                    error=error,
                )
            return RecoveryResult(
                state="5a_reconcile_required",
                action="reconcile_required",
                run_id=run_id,
                detail={"refund": refund, "approval": approval},
            )
        for refund in refunds:
            if refund["status"] != "PENDING":
                continue
            matched = [a for a in approvals if a["application_id"] == refund["application_id"]]
            if (
                len(matched) != 1
                or matched[0]["decision"] != "PENDING"
                or matched[0]["subject_snapshot"].get("task_id") != outcome["task_id"]
            ):
                return unknown
        try:
            root = await self._graph.aget_state(
                build_recovery_config(ctx.thread_id), subgraphs=True
            )

            async def interrupts(snapshot):
                found = list(snapshot.interrupts)
                for task in snapshot.tasks:
                    found.extend(task.interrupts)
                    child = task.state
                    if isinstance(child, dict):
                        child = await self._graph.aget_state(child, subgraphs=True)
                    if isinstance(child, StateSnapshot):
                        found.extend(await interrupts(child))
                return found

            found = await interrupts(root)
        except Exception:
            return unknown
        pending = [a for a in approvals if a["decision"] == "PENDING"]
        if not found and not pending:
            code = "run_interrupted_after_adoption" if adopted else "run_interrupted"
            await self.converge_orphan_outcome(
                ctx=ctx,
                run_id=run_id,
                target_execution_status="FAILED",
                target_task_status="failed",
                error={"code": code, "message": "Orphan run converged after crash."},
            )
            return RecoveryResult(
                state="5a_absent_failed", action="converged_failed", run_id=run_id, error_code=code
            )
        if self._inspect_refund_checkpoint is not None and len(approvals) == 1:
            approval = approvals[0]
            app = next(
                (r for r in refunds if r["application_id"] == approval["application_id"]), None
            )
            if app is not None:

                def normalize(row):
                    return {k: str(v) if isinstance(v, UUID) else v for k, v in row.items()}

                classified = await self._inspect_refund_checkpoint(
                    normalize(approval), normalize(app)
                )
                if (
                    classified.kind == "pending"
                    and approval["subject_snapshot"].get("task_id") == outcome["task_id"]
                ):
                    try:
                        with fencing_scope(ctx):
                            root_state = await self._graph.aget_state(
                                build_recovery_config(ctx.thread_id)
                            )
                            reservation = SelectionReservation(
                                self._graph.checkpointer,
                                thread_id=str(ctx.thread_id),
                                owner={
                                    "user_id": ctx.user_id,
                                    "conversation_id": ctx.conversation_id,
                                    "task_id": outcome["task_id"],
                                },
                                run_id=run_id,
                                source_checkpoint_id=root_state.config["configurable"][
                                    "checkpoint_id"
                                ],
                            )
                            child_saved = await self._graph.checkpointer.aget_tuple(
                                classified.child.config
                            )
                            if child_saved is None:
                                return unknown
                            # In-flight selection belongs to the child, not the root checkpoint.
                            child_state = root_state._replace(
                                values=child_saved.checkpoint["channel_values"]
                            )
                            await reservation.load(child_state, reconcile_original=True)
                            if reservation.value is not None and reservation.value.get("inflight"):
                                await reservation.confirm_pause(
                                    child_saved.checkpoint["channel_values"],
                                    root_checkpoint_id=root_state.config["configurable"][
                                        "checkpoint_id"
                                    ],
                                )
                    except Exception:
                        return unknown
                    if not classified.bound and self._approval_service is not None:
                        with fencing_scope(ctx):
                            await self._approval_service.bind_interrupt(
                                str(approval["approval_id"]),
                                InterruptBindingRequest(
                                    classified.interrupt_id,
                                    classified.checkpoint_ns,
                                    classified.checkpoint_id,
                                    approval["subject_digest"],
                                    approval["decision"],
                                ),
                            )
                    await self.converge_orphan_outcome(
                        ctx=ctx,
                        run_id=run_id,
                        target_execution_status="WAITING_APPROVAL",
                        target_task_status="waiting_approval",
                        error=None,
                    )
                    return RecoveryResult(
                        state="5a_waiting_approval",
                        action="converged_waiting_approval",
                        run_id=run_id,
                    )
                if classified.kind not in ("conflict", "mismatch", "pending"):
                    return unknown
            return await self._conflict(ctx, outcome, "approval_interrupt_conflict", {})
        if found or len(approvals) > 1:
            return await self._conflict(ctx, outcome, "approval_interrupt_conflict", {})
        return unknown

    async def reconcile_thread(
        self,
        *,
        user_id: str,
        conversation_id: str,
        thread_id: str | UUID,
        ctx: FencingContext | None = None,
        recovery_context_factory=None,
        continuation_context_factory=None,
        continue_after_adoption: bool = False,
        on_before_tx2_commit=None,
        on_after_call1=None,
        on_before_call2=None,
        max_iterations: int = 4,
    ) -> RecoveryResult:
        acquired = ctx is None
        if acquired:
            ctx = await self.coordinator.ensure_and_acquire_lease(
                user_id=user_id, conversation_id=conversation_id, thread_id=thread_id
            )
        try:
            repo = self.coordinator.repo
            for _ in range(max_iterations):
                block = await repo.get_active_conflict_block(ctx.thread_id, ctx.thread_generation)
                if block:
                    return RecoveryResult(
                        state="conflict_blocked",
                        action="blocked",
                        conflict_block_id=str(block["block_id"]),
                        error_code="approval_interrupt_conflict",
                    )
                intent = await repo.get_active_intent(
                    ctx.user_id, ctx.conversation_id, ctx.thread_generation
                )
                anchor = await repo.get_active_anchor(
                    ctx.user_id, ctx.conversation_id, ctx.thread_generation
                )
                outcomes = await self.coordinator.list_thread_outcomes(
                    user_id=ctx.user_id,
                    conversation_id=ctx.conversation_id,
                    thread_id=ctx.thread_id,
                    thread_generation=ctx.thread_generation,
                )
                if intent and intent["recovery_blocked"]:
                    return RecoveryResult(
                        state="7_frozen",
                        action="frozen_reject",
                        commit_id=intent["commit_id"],
                        run_id=intent["run_id"],
                        error_code="context_commit_rejected",
                    )
                if intent and not self._base_matches(anchor, intent):
                    return RecoveryResult(
                        state="9",
                        action="fail_closed",
                        commit_id=intent["commit_id"],
                        error_code="state_unavailable",
                    )
                saved = await self._graph.checkpointer.aget_tuple(
                    build_recovery_config(ctx.thread_id)
                )
                frontier = await self._frontier(ctx, saved) if saved is not None else None
                if intent:
                    cid = intent["commit_id"]
                    rid = intent["run_id"]
                    checkpoint_id = saved.config["configurable"]["checkpoint_id"] if saved else None
                    if (
                        saved
                        and checkpoint_id != intent["base_checkpoint_id"]
                        and frontier.frontier_hash == intent["target_frontier_hash"]
                    ):
                        await self._finalize_intent_tx2(
                            ctx=ctx,
                            intent=intent,
                            saved=saved,
                            on_before_tx2_commit=on_before_tx2_commit,
                        )
                        if intent["commit_kind"] == "TASK_COMPLETION":
                            return RecoveryResult(
                                state="4", action="finalized_completion", commit_id=cid, run_id=rid
                            )
                        continue
                    if (
                        saved
                        and checkpoint_id == intent["base_checkpoint_id"]
                        and (
                            intent["base_frontier_hash"] is None
                            or frontier.frontier_hash == intent["base_frontier_hash"]
                        )
                    ):
                        outcome = await self.coordinator.get_run_outcome(
                            user_id=ctx.user_id, conversation_id=ctx.conversation_id, run_id=rid
                        )
                        proof = await self._proof(ctx, intent, saved, outcome)
                        if (
                            not proof.has_target_regular_writes
                            and proof.null_writes_compliant
                            and proof.reason == "no_target_regular_writes"
                        ):
                            try:
                                await repo.abort_commit_intent(
                                    user_id=ctx.user_id,
                                    conversation_id=ctx.conversation_id,
                                    triplet=ctx.triplet,
                                    commit_id=cid,
                                    error={
                                        "code": "context_commit_aborted",
                                        "message": (
                                            "Commit intent safely aborted before checkpoint writes."
                                        ),
                                    },
                                    owner_instance_id=ctx.owner_instance_id,
                                )
                            except (CommitIntentConflictError, CasConflictError):
                                continue
                            return RecoveryResult(
                                state="2",
                                action="aborted",
                                commit_id=cid,
                                run_id=rid,
                                error_code="context_commit_aborted",
                            )
                        if proof.verified:
                            recovery_ctx = (
                                recovery_context_factory(intent, outcome)
                                if recovery_context_factory
                                else None
                            )
                            with fencing_scope(ctx):
                                await self._graph.ainvoke(
                                    None,
                                    build_recovery_config(ctx.thread_id),
                                    interrupt_after=[intent["source_node"]],
                                    context=recovery_ctx,
                                    durability="sync",
                                )
                            if on_after_call1 is not None:
                                await on_after_call1()
                            committed = await self._graph.checkpointer.aget_tuple(
                                build_recovery_config(ctx.thread_id)
                            )
                            await self._finalize_intent_tx2(
                                ctx=ctx,
                                intent=intent,
                                saved=committed,
                                on_before_tx2_commit=on_before_tx2_commit,
                            )
                            if intent["commit_kind"] == "TASK_COMPLETION":
                                return RecoveryResult(
                                    state="3",
                                    action="recovered_completion",
                                    commit_id=cid,
                                    run_id=rid,
                                )
                            if continue_after_adoption:
                                if on_before_call2 is not None:
                                    await on_before_call2()
                                cont_ctx = (
                                    continuation_context_factory(intent, outcome)
                                    if continuation_context_factory
                                    else recovery_ctx
                                )
                                with fencing_scope(ctx):
                                    await self._graph.ainvoke(
                                        None,
                                        build_recovery_config(ctx.thread_id),
                                        context=cont_ctx,
                                        durability="sync",
                                    )
                                continue
                            return RecoveryResult(
                                state="3", action="recovered_adoption", commit_id=cid, run_id=rid
                            )
                        await repo.freeze_commit_intent(
                            user_id=ctx.user_id,
                            conversation_id=ctx.conversation_id,
                            triplet=ctx.triplet,
                            commit_id=cid,
                            error={
                                "code": "context_commit_rejected",
                                "message": f"Pending writes proof failed: {proof.reason}",
                            },
                            owner_instance_id=ctx.owner_instance_id,
                        )
                        return RecoveryResult(
                            state="7_frozen",
                            action="frozen",
                            commit_id=cid,
                            run_id=rid,
                            error_code="context_commit_rejected",
                            detail={"reason": proof.reason},
                        )
                    return RecoveryResult(
                        state="9",
                        action="fail_closed",
                        commit_id=cid,
                        error_code="state_unavailable",
                    )
                if anchor:
                    if saved is None:
                        return RecoveryResult(
                            state="10", action="fail_closed", error_code="state_unavailable"
                        )
                    if frontier.frontier_hash != anchor["frontier_hash"]:
                        superseded = await self._has_superseded_anchor(
                            ctx.user_id,
                            ctx.conversation_id,
                            ctx.thread_generation,
                            frontier.frontier_hash,
                        )
                        return RecoveryResult(
                            state="8" if superseded else "9",
                            action="fail_closed",
                            error_code="state_unavailable",
                        )
                latest = outcomes[0] if outcomes else None
                if (
                    latest
                    and latest["execution_status"] in ("COMPLETED", "REJECTED")
                    and latest["context_commit_status"] == "COMMITTED"
                ):
                    return RecoveryResult(
                        state="5b", action="terminal_steady", run_id=latest["run_id"]
                    )
                if latest and latest["execution_status"] == "RUNNING":
                    return await self._classify_state_5a(ctx=ctx, outcome=latest, anchor=anchor)
                if (
                    latest
                    and latest["execution_status"] == "FAILED"
                    and latest["context_commit_status"] in ("NONE", "COMMITTED", "FAILED")
                    and latest["active_commit_id"] is None
                    and not any(
                        o["task_id"] == latest["task_id"] and o["execution_status"] == "COMPLETED"
                        for o in outcomes
                    )
                ):
                    try:
                        refunds, approvals = await self.read_task_refund_and_approval_facts(
                            user_id=ctx.user_id,
                            conversation_id=ctx.conversation_id,
                            thread_id=ctx.thread_id,
                            thread_generation=ctx.thread_generation,
                            task_id=latest["task_id"],
                        )
                    except (psycopg.Error, PoolClosed, PoolTimeout, OSError):
                        return RecoveryResult(
                            state="5a_unknown",
                            action="keep_running",
                            run_id=latest["run_id"],
                            error_code="state_unavailable",
                        )
                    if any(r["status"] == "SUCCEEDED" for r in refunds):
                        return await self._classify_state_5a(ctx=ctx, outcome=latest, anchor=anchor)
                    if any(r["status"] == "PENDING" for r in refunds):
                        return RecoveryResult(
                            state="5a_unknown", action="fail_closed", run_id=latest["run_id"],
                            error_code="state_unavailable",
                        )
                return RecoveryResult(state="1", action="steady")
            return RecoveryResult(state="9", action="fail_closed", error_code="state_unavailable")
        finally:
            if acquired:
                await self.coordinator.release_lease_safely(ctx)

    async def manual_reconcile_unfreeze_and_recover(
        self,
        *,
        ctx: FencingContext,
        commit_id: str,
        recovery_context_factory=None,
        continuation_context_factory=None,
        continue_after_adoption: bool = False,
    ) -> RecoveryResult:
        repo = self.coordinator.repo
        intent = await repo.get_active_intent(
            ctx.user_id, ctx.conversation_id, ctx.thread_generation
        )
        if not intent or intent["commit_id"] != commit_id or not intent["recovery_blocked"]:
            raise GraphProtocolError("Manual reconciliation proof failed")
        anchor = await repo.get_active_anchor(
            ctx.user_id, ctx.conversation_id, ctx.thread_generation
        )
        saved = await self._graph.checkpointer.aget_tuple(build_recovery_config(ctx.thread_id))
        outcome = await self.coordinator.get_run_outcome(
            user_id=ctx.user_id, conversation_id=ctx.conversation_id, run_id=intent["run_id"]
        )
        if (
            not self._base_matches(anchor, intent)
            or saved is None
            or saved.config["configurable"]["checkpoint_id"] != intent["base_checkpoint_id"]
            or (
                anchor is not None
                and (await self._frontier(ctx, saved)).frontier_hash != anchor["frontier_hash"]
            )
            or not (await self._proof(ctx, intent, saved, outcome)).verified
        ):
            raise GraphProtocolError("Manual reconciliation proof failed")
        await repo.unfreeze_commit_intent(
            user_id=ctx.user_id,
            conversation_id=ctx.conversation_id,
            triplet=ctx.triplet,
            commit_id=commit_id,
            owner_instance_id=ctx.owner_instance_id,
        )
        return await self.reconcile_thread(
            user_id=ctx.user_id,
            conversation_id=ctx.conversation_id,
            thread_id=ctx.thread_id,
            ctx=ctx,
            recovery_context_factory=recovery_context_factory,
            continuation_context_factory=continuation_context_factory,
            continue_after_adoption=continue_after_adoption,
        )

    async def manual_reconcile_abort(
        self, *, ctx: FencingContext, commit_id: str
    ) -> RecoveryResult:
        repo = self.coordinator.repo
        intent = await repo.get_active_intent(
            ctx.user_id, ctx.conversation_id, ctx.thread_generation
        )
        if not intent or intent["commit_id"] != commit_id:
            raise GraphProtocolError("Manual reconciliation proof failed")
        saved = await self._graph.checkpointer.aget_tuple(build_recovery_config(ctx.thread_id))
        if (
            not saved
            or saved.config["configurable"]["checkpoint_id"] != intent["base_checkpoint_id"]
        ):
            raise GraphProtocolError("Manual reconciliation proof failed")
        outcome = await self.coordinator.get_run_outcome(
            user_id=ctx.user_id, conversation_id=ctx.conversation_id, run_id=intent["run_id"]
        )
        proof = await self._proof(ctx, intent, saved, outcome)
        if proof.has_target_regular_writes:
            raise GraphProtocolError("Cannot abort commit with existing regular writes")
        if not proof.null_writes_compliant or proof.reason != "no_target_regular_writes":
            raise GraphProtocolError("Manual reconciliation proof failed")
        if intent["recovery_blocked"]:
            await repo.unfreeze_commit_intent(
                user_id=ctx.user_id,
                conversation_id=ctx.conversation_id,
                triplet=ctx.triplet,
                commit_id=commit_id,
                owner_instance_id=ctx.owner_instance_id,
            )
        await repo.abort_commit_intent(
            user_id=ctx.user_id,
            conversation_id=ctx.conversation_id,
            triplet=ctx.triplet,
            commit_id=commit_id,
            error={
                "code": "context_commit_aborted",
                "message": "Manually aborted with no target writes.",
            },
            owner_instance_id=ctx.owner_instance_id,
        )
        return RecoveryResult(
            state="2",
            action="manual_aborted",
            commit_id=commit_id,
            run_id=intent["run_id"],
            error_code="context_commit_aborted",
        )

    async def admit_or_takeover_reconcile_run(
        self,
        *,
        ctx: FencingContext,
        source_run_id: str,
        task_id: str,
        operation_id: UUID,
        source_approval_id: UUID,
        source_application_id: UUID,
        source_call_id: str,
        expected_call_digest: str,
        checkpoint_ns: str,
        checkpoint_id: str,
        reconcile_run_id: str | None = None,
    ) -> tuple[str, dict[str, Any], RefundRecoveryContext]:
        repo = self.coordinator.repo

        async def lookup():
            async with repo.pool.connection() as conn:
                async with conn.transaction():
                    await repo._lock_and_verify_writer(
                        conn,
                        user_id=ctx.user_id,
                        conversation_id=ctx.conversation_id,
                        triplet=ctx.triplet,
                        owner_instance_id=ctx.owner_instance_id,
                    )
                    return await repo.get_reconcile_binding(
                        operation_id=operation_id, conn=conn
                    ) or await repo.get_reconcile_binding(source_run_id=source_run_id, conn=conn)

        binding = await lookup()
        if binding is None:
            try:
                await repo.create_reconcile_run_and_binding(
                    user_id=ctx.user_id,
                    conversation_id=ctx.conversation_id,
                    triplet=ctx.triplet,
                    reconcile_run_id=reconcile_run_id or str(uuid4()),
                    source_run_id=source_run_id,
                    task_id=task_id,
                    operation_id=operation_id,
                    source_approval_id=source_approval_id,
                    source_application_id=source_application_id,
                    source_call_id=source_call_id,
                    expected_call_digest=expected_call_digest,
                    checkpoint_ns=checkpoint_ns,
                    checkpoint_id=checkpoint_id,
                    owner_instance_id=ctx.owner_instance_id,
                )
            except ReconcileBindingConflictError:
                pass
            binding = await lookup()
        if binding is None:
            raise GraphProtocolError("Reconcile binding digest or identity mismatch")
        digest_fields = (
            "reconcile_run_id",
            "source_run_id",
            "user_id",
            "conversation_id",
            "thread_id",
            "task_id",
            "operation_id",
            "source_approval_id",
            "source_call_id",
            "expected_call_digest",
            "checkpoint_ns",
            "checkpoint_id",
        )
        digest = compute_reconcile_binding_digest(**{k: binding[k] for k in digest_fields})
        expected = {
            "source_run_id": source_run_id,
            "user_id": ctx.user_id,
            "conversation_id": ctx.conversation_id,
            "thread_id": ctx.thread_id,
            "thread_generation": ctx.thread_generation,
            "task_id": task_id,
            "operation_id": operation_id,
            "source_approval_id": source_approval_id,
            "source_application_id": source_application_id,
            "source_call_id": source_call_id,
            "expected_call_digest": expected_call_digest,
            "checkpoint_ns": checkpoint_ns,
            "checkpoint_id": checkpoint_id,
        }
        if digest != binding["binding_digest"] or any(
            str(binding[k]) != str(v) for k, v in expected.items()
        ):
            raise GraphProtocolError("Reconcile binding digest or identity mismatch")
        refunds, _ = await self.read_task_refund_and_approval_facts(
            user_id=ctx.user_id,
            conversation_id=ctx.conversation_id,
            thread_id=ctx.thread_id,
            thread_generation=ctx.thread_generation,
            task_id=task_id,
        )
        refund = next(
            (
                r
                for r in refunds
                if str(r["operation_id"]) == str(operation_id)
                and str(r["application_id"]) == str(source_application_id)
                and r["status"] == "SUCCEEDED"
            ),
            None,
        )
        if refund is None or not isinstance(refund["execution_result"], dict):
            raise GraphProtocolError("Authoritative succeeded refund fact unavailable")
        return (
            binding["reconcile_run_id"],
            dict(binding),
            RefundRecoveryContext(
                str(ctx.thread_id),
                task_id,
                task_id,
                str(source_application_id),
                str(source_approval_id),
                str(operation_id),
                source_call_id,
                expected_call_digest,
                binding["checkpoint_ns"],
                binding["checkpoint_id"],
                None,
                "succeeded",
                dict(refund["execution_result"]),
                allow_model=False,
            ),
        )
