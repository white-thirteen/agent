"""Lease ownership and durable Run outcome operations for the V7 runtime."""

import asyncio
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import asdict, dataclass
from datetime import timedelta
from typing import Any
from uuid import UUID, uuid4

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import PoolTimeout

from app.context.frontier import (
    HistoryFrontier,
    compute_history_frontier,
    compute_summary_content_hash,
    group_completed_interactions,
)
from app.context.v7_repository import (
    CasConflictError,
    GenerationMismatchError,
    StaleFencingTokenError,
)
from app.graph.contracts import GraphProtocolError
from app.infrastructure.fenced_checkpoint import FencingContext, parse_canonical_thread_id
from app.runtime.model_gateway import ModelCallUsage
from app.runtime.models import RunStatus, RunUsage, RunView, TaskStatus
from app.runtime.pending_writes import pending_output_digest_v1


def compute_checkpoint_frontier(
    values: Mapping[str, Any],
    *,
    summary_text: str | None = None,
    excluded_message_ids: Sequence[str] = (),
) -> tuple[HistoryFrontier, list[str], str | None]:
    interactions = group_completed_interactions(
        values.get("messages", []),
        values.get("public_message_metadata", {}),
        excluded_message_ids=excluded_message_ids,
    )
    ref = values.get("context_ref")
    frontier = compute_history_frontier(
        interactions,
        epoch_id=int(ref["revision"]) if ref else 0,
        summary_id=ref["summary_id"] if ref else None,
        summary_text=summary_text,
    )
    ids = [message.id for group in interactions for message in group]
    return frontier, ids, ids[-1] if ids else None


def resolve_override_state(
    *,
    root_override_id: str | None,
    child_override_id: str | None,
    db_override: Mapping[str, Any] | None,
    task_id: str,
    current_checkpoint_id: str | None,
    current_frontier_hash: str,
) -> dict[str, Any]:
    if root_override_id and child_override_id and root_override_id != child_override_id:
        raise GraphProtocolError("Conflicting override references")
    referenced = root_override_id or child_override_id
    if db_override is None:
        if referenced:
            raise GraphProtocolError("Referenced override missing")
        return {"action": "none", "override_id": None}
    override_id = db_override["override_id"]
    if (referenced and referenced != override_id) or db_override["task_id"] != task_id:
        raise GraphProtocolError("Override identity mismatch")
    status = db_override["status"]
    if status not in ("PREPARED", "CHECKPOINT_BOUND"):
        raise GraphProtocolError("Invalid active override status")
    if root_override_id:
        if status == "PREPARED":
            return {
                "action": "bind",
                "override_id": override_id,
                "bind_checkpoint_id": current_checkpoint_id,
            }
        return {"action": "use", "override_id": override_id}
    if child_override_id:
        return {"action": "bind_child", "override_id": override_id}
    if status == "PREPARED":
        if db_override["base_frontier_hash"] != current_frontier_hash:
            raise GraphProtocolError("Prepared override frontier mismatch")
        return {"action": "reuse_prepared", "override_id": override_id}
    if (
        db_override["legacy_migrated"]
        and db_override["bound_checkpoint_id"] == current_checkpoint_id
    ):
        return {"action": "use_legacy", "override_id": override_id}
    raise GraphProtocolError("Active checkpoint-bound override reference missing")


@dataclass(slots=True)
class LeaseHeartbeat:
    task: asyncio.Task
    lost: asyncio.Event
    error: Exception | None = None


def build_run_view_from_outcome(row: Mapping[str, Any]) -> RunView:
    execution, commit = row["execution_status"], row["context_commit_status"]
    answer, sources, error = row["final_answer"], row["sources"], row["error"]
    if execution == "RUNNING" and commit in ("NONE", "COMMITTED", "PENDING"):
        run_status, task_status = RunStatus.RUNNING, TaskStatus.RUNNING
    elif execution in ("COMMIT_PENDING", "FAILED") and commit == "PENDING":
        run_status, task_status = RunStatus.FAILED, TaskStatus.FAILED
        answer, sources = None, []
        error = {
            "code": "context_commit_pending"
            if execution == "COMMIT_PENDING"
            else "context_commit_rejected",
            "message": (
                "Context commit is pending reconciliation."
                if execution == "COMMIT_PENDING"
                else (error or {}).get("message") or "Context commit recovery is blocked."
            ),
            "context_commit_status": "PENDING",
            "reconcilable": True,
        }
    elif execution == "COMPLETED" and commit == "COMMITTED":
        run_status, task_status = RunStatus.COMPLETED, TaskStatus.COMPLETED
    elif execution == "REJECTED" and commit == "COMMITTED":
        run_status, task_status = RunStatus.COMPLETED, TaskStatus.REJECTED
    elif execution == "FAILED" and commit in ("NONE", "FAILED", "COMMITTED"):
        run_status, task_status = RunStatus.FAILED, TaskStatus.FAILED
        if commit == "COMMITTED":
            error = {
                **(error or {"code": "agent_execution_failed", "message": "Execution failed."}),
                "context_commit_status": "COMMITTED",
            }
            error.pop("reconcilable", None)
        elif commit == "FAILED":
            error = dict(
                error
                or {"code": "context_commit_aborted", "message": "Context commit was aborted."}
            )
            error.pop("reconcilable", None)
    elif execution in ("PAUSED", "WAITING_INPUT", "WAITING_APPROVAL") and commit in (
        "NONE",
        "COMMITTED",
    ):
        run_status = RunStatus[execution]
        task_status = {
            "PAUSED": TaskStatus.PAUSED,
            "WAITING_INPUT": TaskStatus.NEEDS_INPUT,
            "WAITING_APPROVAL": TaskStatus.WAITING_APPROVAL,
        }[execution]
    else:
        raise ValueError(f"Invalid outcome state: {execution}/{commit}")
    return RunView(
        run_id=row["run_id"],
        task_id=row["task_id"],
        workflow_id=row["workflow_id"],
        run_status=run_status,
        task_status=task_status,
        final_answer=answer,
        sources=sources,
        error=error,
        model_call_usage=ModelCallUsage(**row["model_call_usage"]),
        run_usage=RunUsage(**row["run_usage"]),
        usage_complete=row["usage_complete"],
        started_at=row["started_at"],
        ended_at=row["ended_at"],
    )


class V7RuntimeCoordinator:
    def __init__(
        self,
        repository,
        *,
        owner_instance_id=None,
        lease_ttl_seconds=30.0,
        lease_renew_interval_seconds=10.0,
    ):
        if not lease_ttl_seconds > 0 or not 0 < lease_renew_interval_seconds < lease_ttl_seconds:
            raise ValueError("Invalid lease timing")
        self.repo = repository
        self.owner_instance_id = owner_instance_id or f"runtime-{uuid4().hex[:12]}"
        self.lease_ttl_seconds = lease_ttl_seconds
        self.lease_renew_interval_seconds = lease_renew_interval_seconds

    async def ensure_and_acquire_lease(self, *, user_id, conversation_id, thread_id):
        tid = (
            thread_id if isinstance(thread_id, UUID) else parse_canonical_thread_id(str(thread_id))
        )
        generation = await self.repo.ensure_session_and_generation(user_id, conversation_id, tid)
        triplet = await self.repo.acquire_or_takeover_lease(
            user_id=user_id,
            conversation_id=conversation_id,
            thread_id=tid,
            thread_generation=generation,
            owner_instance_id=self.owner_instance_id,
            duration=timedelta(seconds=self.lease_ttl_seconds),
        )
        return FencingContext.from_triplet(
            triplet,
            owner_instance_id=self.owner_instance_id,
            user_id=user_id,
            conversation_id=conversation_id,
        )

    def start_lease_heartbeat(self, ctx, *, on_lost: Callable[[Exception], None] | None = None):
        lost = asyncio.Event()

        async def renew():
            while True:
                await asyncio.sleep(self.lease_renew_interval_seconds)
                try:
                    await self.repo.renew_lease(
                        user_id=ctx.user_id,
                        conversation_id=ctx.conversation_id,
                        triplet=ctx.triplet,
                        owner_instance_id=self.owner_instance_id,
                        duration=timedelta(seconds=self.lease_ttl_seconds),
                    )
                except (
                    StaleFencingTokenError,
                    GenerationMismatchError,
                    CasConflictError,
                    psycopg.Error,
                    PoolTimeout,
                ) as exc:
                    heartbeat.error = exc
                    lost.set()
                    if on_lost is not None:
                        on_lost(exc)
                    return

        heartbeat = LeaseHeartbeat(asyncio.create_task(renew()), lost)
        return heartbeat

    async def stop_lease_heartbeat(self, heartbeat):
        if heartbeat is not None:
            heartbeat.task.cancel()
            with suppress(asyncio.CancelledError):
                await heartbeat.task

    async def release_lease_safely(self, ctx):
        if ctx is not None:
            with suppress(StaleFencingTokenError, GenerationMismatchError, CasConflictError):
                await self.repo.release_lease(
                    user_id=ctx.user_id,
                    conversation_id=ctx.conversation_id,
                    triplet=ctx.triplet,
                    owner_instance_id=self.owner_instance_id,
                )

    async def get_active_override(
        self, *, user_id, conversation_id, thread_id, thread_generation, task_id
    ):
        return await self.repo._read_one(
            "SELECT * FROM context_run_override WHERE user_id=%s AND conversation_id=%s "
            "AND thread_id=%s AND thread_generation=%s AND task_id=%s "
            "AND status IN ('PREPARED','CHECKPOINT_BOUND')",
            (user_id, conversation_id, thread_id, thread_generation, task_id),
            None,
        )

    async def prepare_override(
        self,
        *,
        ctx,
        override_id,
        task_id,
        generation,
        created_by_run_id,
        last_used_run_id,
        base_epoch_id,
        base_frontier_hash,
        base_checkpoint_id,
        summary_id,
        summary_content_hash,
        covered_message_ids,
        remainder_message_ids,
        override_frontier_hash,
        bound_checkpoint_id=None,
        status="PREPARED",
        legacy_migrated=False,
    ):
        async with self.repo.pool.connection() as conn:
            async with conn.transaction():
                await self.repo._lock_and_verify_writer(
                    conn,
                    user_id=ctx.user_id,
                    conversation_id=ctx.conversation_id,
                    triplet=ctx.triplet,
                    owner_instance_id=ctx.owner_instance_id,
                )
                cur = await conn.execute(
                    "INSERT INTO context_run_override (override_id,user_id,conversation_id,"
                    "thread_id,"
                    "thread_generation,task_id,generation,created_by_run_id,last_used_run_id,"
                    "fencing_token,base_epoch_id,base_frontier_hash,base_checkpoint_id,summary_id,"
                    "summary_content_hash,covered_message_ids,remainder_message_ids,"
                    "override_frontier_hash,bound_checkpoint_id,status,legacy_migrated) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                    (
                        override_id,
                        ctx.user_id,
                        ctx.conversation_id,
                        ctx.thread_id,
                        ctx.thread_generation,
                        task_id,
                        generation,
                        created_by_run_id,
                        last_used_run_id,
                        ctx.triplet.fencing_token,
                        base_epoch_id,
                        base_frontier_hash,
                        base_checkpoint_id,
                        summary_id,
                        summary_content_hash,
                        covered_message_ids,
                        remainder_message_ids,
                        override_frontier_hash,
                        bound_checkpoint_id,
                        status,
                        legacy_migrated,
                    ),
                )
                if cur.rowcount != 1:
                    raise CasConflictError("Override insert failed")

    async def _update_override(self, ctx, override_id, task_id, assignments, params):
        async with self.repo.pool.connection() as conn:
            async with conn.transaction():
                await self.repo._lock_and_verify_writer(
                    conn,
                    user_id=ctx.user_id,
                    conversation_id=ctx.conversation_id,
                    triplet=ctx.triplet,
                    owner_instance_id=ctx.owner_instance_id,
                )
                cur = await conn.execute(
                    "UPDATE context_run_override SET " + assignments + ", updated_at=now() "
                    "WHERE override_id=%s AND user_id=%s AND conversation_id=%s AND thread_id=%s "
                    "AND thread_generation=%s AND task_id=%s "
                    "AND status IN ('PREPARED','CHECKPOINT_BOUND')",
                    (
                        *params,
                        override_id,
                        ctx.user_id,
                        ctx.conversation_id,
                        ctx.thread_id,
                        ctx.thread_generation,
                        task_id,
                    ),
                )
                if cur.rowcount != 1:
                    raise CasConflictError("Override transition failed")

    async def bind_override(
        self, *, ctx, override_id, task_id, bound_checkpoint_id, last_used_run_id
    ):
        await self._update_override(
            ctx,
            override_id,
            task_id,
            "status='CHECKPOINT_BOUND', bound_checkpoint_id=%s, "
            "last_used_run_id=%s, fencing_token=%s",
            (bound_checkpoint_id, last_used_run_id, ctx.triplet.fencing_token),
        )

    async def discard_override(self, *, ctx, override_id, task_id):
        await self._update_override(ctx, override_id, task_id, "status='DISCARDED'", ())

    async def bootstrap_legacy_anchor_if_needed(
        self, *, ctx, checkpoint_id, values, summary_loader=None, verify_bound_history=None
    ):
        anchor = await self.repo.get_active_anchor(
            ctx.user_id, ctx.conversation_id, ctx.thread_generation
        )
        if anchor is not None or not checkpoint_id or not values:
            return anchor
        ref = values.get("context_ref")
        history = values.get("context_history", [])
        messages = [m for group in history for m in group]
        legacy = next(
            (
                m
                for m in messages
                if m.id
                and m.id.startswith("summary:")
                and (not ref or m.id[8:] != ref["summary_id"])
            ),
            None,
        )
        if (legacy or ref) and verify_bound_history:
            try:
                verified = await verify_bound_history(ref, history)
                if verified is False:
                    raise GraphProtocolError("Bound history verification failed")
            except GraphProtocolError:
                raise
            except Exception as exc:
                raise GraphProtocolError("Bound history verification failed") from exc

        async def load(sid):
            if summary_loader is None:
                raise GraphProtocolError("Summary loader unavailable")
            summary = await summary_loader(sid)
            if summary is None:
                raise GraphProtocolError("Summary unavailable")
            return summary

        canonical_summary = await load(ref["summary_id"]) if ref else None
        text = getattr(canonical_summary, "text", canonical_summary)
        frontier, hot, last = compute_checkpoint_frontier(values, summary_text=text)
        override = None
        if legacy and TaskStatus(values.get("task_status", "completed")) in (
            TaskStatus.NEEDS_INPUT,
            TaskStatus.WAITING_APPROVAL,
        ):
            sid = legacy.id[8:]
            summary = await load(sid) if summary_loader else legacy.content
            summary_text = getattr(summary, "text", summary)
            remainder = [m.id for m in messages if m.id and not m.id.startswith("summary:")]
            excluded = [mid for mid in hot if mid not in set(remainder)]
            covered = getattr(summary, "message_ids", excluded)
            override_frontier, _, _ = compute_checkpoint_frontier(
                {**values, "context_ref": {"revision": 1, "summary_id": sid}},
                summary_text=summary_text,
                excluded_message_ids=excluded,
            )
            override = dict(
                override_id=f"legacy:{values['task_id']}:{checkpoint_id}",
                task_id=values["task_id"],
                created_by_run_id=values["run_id"],
                last_used_run_id=values["run_id"],
                base_epoch_id=frontier.epoch_id,
                base_frontier_hash=frontier.frontier_hash,
                base_checkpoint_id=checkpoint_id,
                summary_id=sid,
                summary_content_hash=compute_summary_content_hash(summary_text),
                covered_message_ids=list(covered),
                remainder_message_ids=remainder,
                override_frontier_hash=override_frontier.frontier_hash,
                bound_checkpoint_id=checkpoint_id,
            )
        await self.repo.bootstrap_legacy_anchor(
            user_id=ctx.user_id,
            conversation_id=ctx.conversation_id,
            triplet=ctx.triplet,
            checkpoint_id=checkpoint_id,
            epoch_id=frontier.epoch_id,
            frontier_hash=frontier.frontier_hash,
            hot_message_ids=hot,
            last_message_id=last,
            summary_id=frontier.summary_id,
            summary_content_hash=frontier.summary_content_hash,
            legacy_override=override,
            owner_instance_id=ctx.owner_instance_id,
        )
        return await self.repo.get_active_anchor(
            ctx.user_id, ctx.conversation_id, ctx.thread_generation
        )

    async def admit_run(self, *, ctx, run_id, task_id, execution_mode="NORMAL"):
        return await self.repo.admit_run(
            user_id=ctx.user_id,
            conversation_id=ctx.conversation_id,
            triplet=ctx.triplet,
            owner_instance_id=self.owner_instance_id,
            run_id=run_id,
            task_id=task_id,
            execution_mode=execution_mode,
        )

    async def _transition(self, ctx, run_id, assignments, params):
        async with self.repo.pool.connection() as conn:
            async with conn.transaction():
                await self.repo._lock_and_verify_writer(
                    conn,
                    user_id=ctx.user_id,
                    conversation_id=ctx.conversation_id,
                    triplet=ctx.triplet,
                    owner_instance_id=self.owner_instance_id,
                )
                cur = await conn.execute(
                    "UPDATE agent_run_outcomes SET "
                    + assignments
                    + ", ended_at=COALESCE(ended_at, now()), updated_at=now() "
                    "WHERE run_id=%s AND user_id=%s AND conversation_id=%s AND thread_id=%s "
                    "AND thread_generation=%s AND execution_status='RUNNING' "
                    "AND active_commit_id IS NULL",
                    (
                        *params,
                        run_id,
                        ctx.user_id,
                        ctx.conversation_id,
                        ctx.thread_id,
                        ctx.thread_generation,
                    ),
                )
                if cur.rowcount != 1:
                    raise CasConflictError("Outcome transition failed")

    async def mark_outcome_suspended(
        self,
        *,
        ctx,
        run_id,
        execution_status,
        task_status,
        model_call_usage,
        run_usage,
        usage_complete,
        final_answer=None,
        sources=None,
    ):
        if execution_status not in ("WAITING_INPUT", "WAITING_APPROVAL", "PAUSED"):
            raise ValueError("Invalid suspension status")
        await self._transition(
            ctx,
            run_id,
            "execution_status=%s, task_status=%s, model_call_usage=%s, "
            "run_usage=%s, usage_complete=%s, final_answer=%s, sources=%s",
            (
                execution_status,
                task_status,
                Jsonb(model_call_usage),
                Jsonb(run_usage),
                usage_complete,
                final_answer,
                Jsonb(sources if sources is not None else []),
            ),
        )

    async def mark_outcome_failed(
        self, *, ctx, run_id, error, model_call_usage, run_usage, usage_complete
    ):
        await self.mark_outcome_terminal_noncommit(
            ctx=ctx,
            run_id=run_id,
            execution_status="FAILED",
            task_status="failed",
            final_answer=None,
            sources=[],
            error=error,
            model_call_usage=model_call_usage,
            run_usage=run_usage,
            usage_complete=usage_complete,
        )

    async def mark_outcome_terminal_noncommit(
        self,
        *,
        ctx,
        run_id,
        execution_status,
        task_status,
        final_answer,
        sources,
        error,
        model_call_usage,
        run_usage,
        usage_complete,
    ):
        if execution_status != "FAILED":
            raise ValueError("Only non-commit failures are supported")
        await self._transition(
            ctx,
            run_id,
            "execution_status=%s, task_status=%s, final_answer=%s, sources=%s, "
            "error=%s, model_call_usage=%s, run_usage=%s, usage_complete=%s",
            (
                execution_status,
                task_status,
                final_answer,
                Jsonb(sources),
                Jsonb(error) if error is not None else None,
                Jsonb(model_call_usage),
                Jsonb(run_usage),
                usage_complete,
            ),
        )

    async def list_thread_outcomes(self, *, user_id, conversation_id, thread_id, thread_generation):
        async with self.repo.pool.connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    "SELECT * FROM agent_run_outcomes WHERE user_id=%s AND conversation_id=%s "
                    "AND thread_id=%s AND thread_generation=%s "
                    "ORDER BY task_run_seq DESC, started_at DESC",
                    (user_id, conversation_id, thread_id, thread_generation),
                )
                return await cur.fetchall()

    async def get_run_outcome(self, *, user_id, conversation_id, run_id):
        return await self.repo.get_run_outcome(user_id, conversation_id, run_id)

    async def query_run_view(self, *, user_id, conversation_id, run_id):
        row = await self.get_run_outcome(
            user_id=user_id, conversation_id=conversation_id, run_id=run_id
        )
        return build_run_view_from_outcome(row) if row is not None else None


class V7RunCommitHook:
    """Coordinate checkpoint publication with the two durable commit transactions."""

    def __init__(
        self,
        coordinator,
        graph,
        ctx,
        run_id,
        task_id,
        context_manager=None,
        adoption_plan=None,
        active_override_id=None,
        is_reconcile=False,
        on_before_tx1_commit=None,
        on_before_tx2_commit=None,
    ):
        self.coordinator, self.repo, self.graph, self.ctx = (
            coordinator,
            coordinator.repo,
            graph,
            ctx,
        )
        self.run_id, self.task_id = run_id, task_id
        self.context_manager, self.adoption_plan = context_manager, adoption_plan
        self.active_override_id, self.is_reconcile = active_override_id, is_reconcile
        self.on_before_tx1_commit, self.on_before_tx2_commit = (
            on_before_tx1_commit,
            on_before_tx2_commit,
        )
        self.adoption_commit_id = self.completion_commit_id = None

    async def _load_summary_text(self, summary_id):
        if self.context_manager is not None:
            from app.context.models import SessionIdentity

            identity = SessionIdentity(
                user_id=self.ctx.user_id, conversation_id=self.ctx.conversation_id
            )
            summary = await self.context_manager.repository.get_summary(identity, summary_id)
            if summary is not None:
                return summary.text
        if self.adoption_plan and self.adoption_plan.get("summary_id") == summary_id:
            return self.adoption_plan.get("summary_text")
        return None

    async def _saved(self):
        return await self.graph.checkpointer.aget_tuple(
            {"configurable": {"thread_id": str(self.ctx.thread_id)}}
        )

    def _identity(self):
        return dict(
            user_id=self.ctx.user_id,
            conversation_id=self.ctx.conversation_id,
            triplet=self.ctx.triplet,
            owner_instance_id=self.ctx.owner_instance_id,
        )

    async def _prepare(self, state, output, writes, adoption):
        anchor = await self.repo.get_active_anchor(
            self.ctx.user_id, self.ctx.conversation_id, self.ctx.thread_generation
        )
        saved = await self._saved()
        base_cp = saved.config["configurable"]["checkpoint_id"] if saved else None
        ref = output["context_ref"] if adoption else state.get("context_ref")
        messages = state["messages"]
        if adoption:
            removed = {m.id for m in output["messages"]}
            messages = [m for m in messages if m.id not in removed]
        summary = await self._load_summary_text(ref["summary_id"]) if ref else None
        frontier, hot, _ = compute_checkpoint_frontier(
            {
                "messages": messages,
                "public_message_metadata": output["public_message_metadata"],
                "context_ref": ref,
            },
            summary_text=summary,
        )
        commit_id = str(uuid4())
        base_revision = anchor["anchor_revision"] if anchor else None
        epoch = anchor["epoch_id"] if anchor else 0
        await self.repo.execute_tx1_prepare_intent(
            **self._identity(),
            commit_id=commit_id,
            task_id=self.task_id,
            run_id=self.run_id,
            commit_kind="EPOCH_ADOPTION" if adoption else "TASK_COMPLETION",
            source_node="supervisor" if adoption else "run_finish",
            base_checkpoint_id=base_cp,
            base_anchor_revision=base_revision,
            target_anchor_revision=base_revision + 1 if anchor else 1,
            base_epoch_id=epoch,
            target_epoch_id=int(self.adoption_plan["revision"]) if adoption else epoch,
            base_frontier_hash=anchor["frontier_hash"] if anchor else None,
            target_frontier_hash=frontier.frontier_hash,
            expected_output_channels=[c for c, _ in writes],
            expected_output_digest=pending_output_digest_v1(writes),
            target_hot_message_ids=hot,
            target_summary_id=self.adoption_plan["summary_id"]
            if adoption
            else anchor["summary_id"]
            if anchor
            else None,
            source_override_id=self.active_override_id,
            on_before_commit=self.on_before_tx1_commit,
        )
        return commit_id

    async def prepare_adoption_commit(self, state, node_output, expected_writes):
        self.adoption_commit_id = await self._prepare(state, node_output, expected_writes, True)

    async def prepare_completion_commit(self, state, node_output, expected_writes, status):
        self.completion_commit_id = await self._prepare(state, node_output, expected_writes, False)

    async def _frontier_saved(self, label):
        saved = await self._saved()
        if saved is None:
            raise GraphProtocolError(f"Committed {label} checkpoint unavailable")
        values = saved.checkpoint["channel_values"]
        ref = values.get("context_ref")
        summary = await self._load_summary_text(ref["summary_id"]) if ref else None
        frontier, _, last = compute_checkpoint_frontier(values, summary_text=summary)
        return saved.config["configurable"]["checkpoint_id"], frontier, last

    async def confirm_adoption(self, state, runtime):
        intent = await self.repo.get_active_intent(
            self.ctx.user_id, self.ctx.conversation_id, self.ctx.thread_generation
        )
        if intent is None:
            anchor = await self.repo.get_active_anchor(
                self.ctx.user_id, self.ctx.conversation_id, self.ctx.thread_generation
            )
            if (
                anchor
                and anchor["epoch_id"] == int(self.adoption_plan["revision"])
                and anchor["summary_id"] == self.adoption_plan["summary_id"]
            ):
                return
            raise GraphProtocolError("Missing active EPOCH_ADOPTION intent")
        cp, frontier, last = await self._frontier_saved("adoption")
        await self.repo.execute_tx2_finalize_commit(
            **self._identity(),
            commit_id=intent["commit_id"],
            bound_checkpoint_id=cp,
            recomputed_frontier_hash=frontier.frontier_hash,
            last_message_id=last,
            summary_content_hash=frontier.summary_content_hash,
            applied_revision=int(self.adoption_plan["revision"]),
            published_override_id=self.active_override_id,
            on_before_commit=self.on_before_tx2_commit,
        )

    async def finalize_completion_commit(
        self, *, result, scope, status, sources, usage_complete, is_reconcile=False
    ):
        cp, frontier, last = await self._frontier_saved("completion")
        await self.repo.execute_tx2_finalize_commit(
            **self._identity(),
            commit_id=self.completion_commit_id,
            bound_checkpoint_id=cp,
            recomputed_frontier_hash=frontier.frontier_hash,
            last_message_id=last,
            summary_content_hash=frontier.summary_content_hash,
            terminal_execution_status="COMPLETED" if status is TaskStatus.COMPLETED else "REJECTED",
            terminal_task_status=status.value,
            final_answer=result.get("final_answer"),
            sources=sources,
            model_call_usage=asdict(scope.model_usage()),
            run_usage=asdict(scope.run_usage()),
            usage_complete=usage_complete,
            is_reconcile=is_reconcile or self.is_reconcile,
            published_override_id=self.active_override_id,
            on_before_commit=self.on_before_tx2_commit,
        )
