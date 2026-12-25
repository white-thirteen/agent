"""Single-process admission and independent execution, with task-owned checkpoint budgets."""

import asyncio
import logging
import time
from contextlib import nullcontext
from copy import deepcopy
from dataclasses import asdict, replace
from datetime import UTC, datetime
from math import ceil
from uuid import uuid4

import psycopg
from langchain_core.messages import ToolMessage
from langgraph.types import Command, StateSnapshot
from psycopg_pool import PoolClosed, PoolTimeout
from pydantic import ValidationError

from app.context.v7_repository import (
    ApprovalConflictBlockedError,
    CasConflictError,
    CommitIntentConflictError,
    GenerationMismatchError,
    LeaseConflictError,
    SessionLifecycleBlockedError,
    StaleFencingTokenError,
)
from app.core.errors import AgentNotReadyError, RuntimeRequestError
from app.graph.contracts import (
    ExecutionContext,
    GraphProtocolError,
    PendingTask,
    SpecialistInput,
    SpecialistResult,
)
from app.graph.state import create_turn_state
from app.infrastructure.fenced_checkpoint import FencedPostgresSaver, FencingError, fencing_scope
from app.runtime.context import (
    DemoContext,
    RefundRecoveryContext,
    RunExecutionContext,
    SubmitOptions,
)
from app.runtime.model_gateway import ModelCallUsage
from app.runtime.models import (
    ResumeAcceptance,
    RunHandle,
    RunLimits,
    RunRecord,
    RunStatus,
    RunUsage,
    RunView,
    TaskStatus,
    TaskView,
)
from app.runtime.refund_checkpoint import classify_refund_checkpoint
from app.runtime.run_scope import RunScope
from app.runtime.v7_coordinator import (
    V7RunCommitHook,
    V7RuntimeCoordinator,
    compute_checkpoint_frontier,
    resolve_override_state,
)
from app.runtime.v7_recovery import V7RecoveryEngine
from app.streaming.events import RuntimeEvent
from app.streaming.subscription import EventSubscription, SubscriptionOwner

logger = logging.getLogger(__name__)


def _pending_contradicts(snapshot, call_id):
    values = snapshot.values
    result = values.get("tool_result")
    result_status = (
        result.get("status") if isinstance(result, dict) else getattr(result, "status", None)
    )
    return (
        bool(values.get("execution_result"))
        or values.get("outcome") == "completed"
        or result_status == "success"
        or any(
            isinstance(message, ToolMessage)
            and message.tool_call_id == call_id
            and message.status == "success"
            for message in values.get("messages", [])
        )
        or snapshot.next[0] not in {"recheck_execution", "prepare_refund_attempt", "execute_refund"}
    )


class AgentRuntime:
    def __init__(
        self,
        graph=None,
        *,
        run_limits: RunLimits,
        queue_capacity: int = 64,
        max_active_runs: int = 8,
        retained_runs: int = 100,
        result_ttl_seconds: float = 1800,
        shutdown_grace_seconds: float = 5,
        approval_service=None,
        refund_service=None,
        scope_resolver=None,
        context_manager=None,
        context_read_bytes=1048576,
        context_settings=None,
        context_gateway=None,
        v7_repository=None,
        owner_instance_id: str | None = None,
        lease_ttl_seconds: float = 30.0,
        lease_renew_interval_seconds: float = 10.0,
    ):
        self._v7 = None
        if v7_repository is not None:
            self._v7 = V7RuntimeCoordinator(
                v7_repository,
                owner_instance_id=owner_instance_id,
                lease_ttl_seconds=lease_ttl_seconds,
                lease_renew_interval_seconds=lease_renew_interval_seconds,
            )
            if graph is not None and not isinstance(
                getattr(graph, "checkpointer", None), FencedPostgresSaver
            ):
                raise ValueError("V7 runtime requires a graph compiled with FencedPostgresSaver")
        self._v7_recovery = (
            V7RecoveryEngine(
                self._v7,
                graph,
                approval_service=approval_service,
                refund_service=refund_service,
                context_manager=context_manager,
                inspect_refund_checkpoint=self._inspect_refund_checkpoint,
            )
            if self._v7 is not None
            else None
        )
        self._graph = graph
        self._limits = run_limits
        self._queue_capacity = queue_capacity
        self._max_active = max_active_runs
        self._retained = retained_runs
        self._ttl = result_ttl_seconds
        self._grace = shutdown_grace_seconds
        self._approval_service = approval_service
        self._refund_service = refund_service
        self._scope_resolver = scope_resolver
        self._context_manager = context_manager
        self._context_read_bytes = context_read_bytes
        self._context_settings = context_settings
        self._records: dict[str, RunRecord] = {}
        self._requests: dict[tuple, str] = {}
        self._claims: dict[str, object] = {}
        self._uncertain: set[str] = set()
        self._stopping = False
        self._maintenance = None
        if context_manager and graph and context_settings:
            from app.context.maintenance import ContextMaintenance

            self._maintenance = ContextMaintenance(
                self, context_manager, graph, context_gateway, context_settings
            )

    async def _v7_acquire(self, user_id, conversation_id, thread):
        try:
            return await self._v7.ensure_and_acquire_lease(
                user_id=user_id, conversation_id=conversation_id, thread_id=thread
            )
        except LeaseConflictError:
            raise RuntimeRequestError("thread_busy") from None
        except ApprovalConflictBlockedError:
            raise self._v7_admission_error("approval_interrupt_conflict") from None
        except CommitIntentConflictError:
            raise RuntimeRequestError("execution_uncertain") from None
        except (
            SessionLifecycleBlockedError,
            GenerationMismatchError,
            StaleFencingTokenError,
            FencingError,
            CasConflictError,
            psycopg.Error,
            PoolClosed,
            PoolTimeout,
        ):
            raise RuntimeRequestError("state_unavailable") from None

    async def _v7_check_admission_gates(self, ctx, *, check_outcomes=False):
        try:
            block = await self._v7.repo.get_active_conflict_block(
                ctx.thread_id, ctx.thread_generation
            )
            if block is not None:
                raise self._v7_admission_error("approval_interrupt_conflict")
            intent = await self._v7.repo.get_active_intent(
                ctx.user_id, ctx.conversation_id, ctx.thread_generation
            )
            if intent is not None:
                code = (
                    "context_commit_rejected"
                    if intent["recovery_blocked"]
                    else "context_commit_pending"
                )
                raise self._v7_admission_error(code)
            if check_outcomes:
                outcomes = await self._v7.list_thread_outcomes(
                    user_id=ctx.user_id,
                    conversation_id=ctx.conversation_id,
                    thread_id=ctx.thread_id,
                    thread_generation=ctx.thread_generation,
                )
                if outcomes:
                    latest = outcomes[0]
                    completed_task = any(
                        o["task_id"] == latest["task_id"] and o["execution_status"] == "COMPLETED"
                        for o in outcomes
                    )
                    if latest["execution_status"] == "RUNNING":
                        raise RuntimeRequestError("execution_uncertain")
                    if not completed_task:
                        if (latest["error"] or {}).get(
                            "code"
                        ) == "run_interrupted_reconcile_required":
                            raise RuntimeRequestError("execution_uncertain")
                        if self._v7_recovery is not None and latest["execution_status"] == "FAILED":
                            (
                                refunds,
                                approvals,
                            ) = await self._v7_recovery.read_task_refund_and_approval_facts(
                                user_id=ctx.user_id,
                                conversation_id=ctx.conversation_id,
                                thread_id=ctx.thread_id,
                                thread_generation=ctx.thread_generation,
                                task_id=latest["task_id"],
                            )
                            if any(r["status"] in ("SUCCEEDED", "PENDING") for r in refunds):
                                raise RuntimeRequestError("execution_uncertain")
        except (psycopg.Error, PoolClosed, PoolTimeout, OSError):
            raise RuntimeRequestError("state_unavailable") from None

    async def _v7_admit(self, ctx, run_id, task_id, mode):
        try:
            await self._v7_check_admission_gates(ctx)
            await self._v7.admit_run(ctx=ctx, run_id=run_id, task_id=task_id, execution_mode=mode)
        except LeaseConflictError:
            raise RuntimeRequestError("thread_busy") from None
        except ApprovalConflictBlockedError:
            raise self._v7_admission_error("approval_interrupt_conflict") from None
        except CommitIntentConflictError:
            raise RuntimeRequestError("execution_uncertain") from None
        except (
            SessionLifecycleBlockedError,
            GenerationMismatchError,
            StaleFencingTokenError,
            FencingError,
            CasConflictError,
            psycopg.Error,
            PoolClosed,
            PoolTimeout,
        ):
            raise RuntimeRequestError("state_unavailable") from None

    @staticmethod
    def _v7_admission_error(code):
        return RuntimeRequestError(code)

    async def _v7_suspend(self, record, status, task_status):
        await self._v7.mark_outcome_suspended(
            ctx=record.fencing_context,
            run_id=record.context.run_id,
            execution_status=status,
            task_status=task_status,
            model_call_usage=asdict(record.execution.scope.model_usage()),
            run_usage=asdict(record.execution.scope.run_usage()),
            usage_complete=record.usage_complete,
            final_answer=record.final_answer if status == "WAITING_INPUT" else None,
            sources=record.sources if status == "WAITING_INPUT" else [],
        )

    async def _bind_active_override(self, record, checkpoint_id=None):
        scope = record.execution.scope
        override_id = getattr(scope, "active_override_id", None)
        ctx = record.fencing_context
        if self._v7 is None or ctx is None or override_id is None:
            return
        if checkpoint_id is None:
            snapshot = await self._graph.aget_state(
                {"configurable": {"thread_id": record.context.thread_id}}
            )
            checkpoint_id = snapshot.config["configurable"]["checkpoint_id"]
        await self._v7.bind_override(
            ctx=ctx,
            override_id=override_id,
            task_id=record.execution.context.task_id,
            bound_checkpoint_id=checkpoint_id,
            last_used_run_id=record.context.run_id,
        )

    @property
    def is_ready(self) -> bool:
        return self._graph is not None and not self._stopping

    async def reconcile_thread(self, **kwargs):
        if self._v7_recovery is None:
            raise AgentNotReadyError()
        return await self._v7_recovery.reconcile_thread(**kwargs)

    async def manual_reconcile_unfreeze_and_recover(self, **kwargs):
        if self._v7_recovery is None:
            raise AgentNotReadyError()
        return await self._v7_recovery.manual_reconcile_unfreeze_and_recover(**kwargs)

    async def manual_reconcile_abort(self, **kwargs):
        if self._v7_recovery is None:
            raise AgentNotReadyError()
        return await self._v7_recovery.manual_reconcile_abort(**kwargs)

    async def transition_conflict_block(self, **kwargs):
        if self._v7_recovery is None:
            raise AgentNotReadyError()
        return await self._v7_recovery.transition_conflict_block(**kwargs)

    async def admit_or_takeover_reconcile_run(self, **kwargs):
        if self._v7_recovery is None:
            raise AgentNotReadyError()
        return await self._v7_recovery.admit_or_takeover_reconcile_run(**kwargs)

    async def _inspect_refund_checkpoint(self, approval, application, *, audit=False):
        """Read the current nested snapshot; classification itself never advances a run."""
        if self._graph is None:
            raise AgentNotReadyError()
        try:
            thread_id = approval["subject_snapshot"]["thread_id"]
            root = await self._graph.aget_state(
                {"configurable": {"thread_id": thread_id}}, subgraphs=True
            )

            async def expand(snapshot, visited):
                tasks = []
                for task in snapshot.tasks:
                    child = task.state
                    if isinstance(child, dict):
                        config = child.get("configurable", {})
                        key = (
                            config.get("thread_id"),
                            config.get("checkpoint_ns"),
                            config.get("checkpoint_id"),
                        )
                        if key in visited or not key[1]:
                            child = None
                        else:
                            visited.add(key)
                            child = await self._graph.aget_state(child, subgraphs=True)
                    if isinstance(child, StateSnapshot):
                        child = await expand(child, visited)
                    tasks.append(task._replace(state=child))
                return snapshot._replace(tasks=tuple(tasks))

            root = await expand(root, set())
            if audit:
                # The original audit pointer must resolve exactly. A latest snapshot
                # in the same namespace cannot prove that historical association.
                child = await self._graph.aget_state(
                    {
                        "configurable": {
                            "thread_id": thread_id,
                            "checkpoint_ns": approval["checkpoint_ns"],
                            "checkpoint_id": approval["checkpoint_id"],
                        }
                    },
                    subgraphs=True,
                )
                if (
                    child.config is None
                    or child.config["configurable"].get("checkpoint_id")
                    != approval["checkpoint_id"]
                    or len(root.tasks) != 1
                ):
                    raise RuntimeRequestError("approval_binding_conflict")
                root = root._replace(tasks=(root.tasks[0]._replace(state=child),))
        except RuntimeRequestError:
            raise
        except (KeyError, TypeError):
            raise RuntimeRequestError("state_unavailable") from None
        except Exception as error:
            logger.warning("State read failed category=%s", type(error).__name__)
            raise RuntimeRequestError("state_unavailable") from None
        return classify_refund_checkpoint(root, approval, application)

    async def decide_approval(
        self, reference, *, actor, decision, expected_subject_digest, service=None
    ):
        from app.workflows.approvals import ApprovalActor, ApprovalError

        approval_service = service or self._approval_service
        if not isinstance(actor, ApprovalActor):
            raise RuntimeRequestError("approval_binding_conflict")
        if self._stopping:
            raise RuntimeRequestError("runtime_stopping")
        if approval_service is None:
            raise RuntimeRequestError("approval_unavailable")
        if self._v7 is None:
            return await approval_service.decide(
                reference.approval_id,
                actor=actor,
                decision=decision,
                expected_subject_digest=expected_subject_digest,
            )
        approval, _ = await approval_service.get_application(reference.approval_id)
        subject = approval["subject_snapshot"]
        thread = subject["thread_id"]
        if thread in self._claims:
            raise RuntimeRequestError("thread_busy")
        token = object()
        self._claims[thread] = token
        ctx = None
        try:
            ctx = await self._v7_acquire(subject["user_id"], subject["conversation_id"], thread)
            await self._v7_check_admission_gates(ctx)
            approval, _ = await approval_service.get_application(reference.approval_id)
            subject = approval["subject_snapshot"]
            if (subject["thread_id"], subject["user_id"], subject["conversation_id"]) != (
                thread,
                ctx.user_id,
                ctx.conversation_id,
            ) or (
                "thread_generation" in approval
                and (
                    approval["user_id"],
                    approval["conversation_id"],
                    str(approval["thread_id"]),
                    approval["thread_generation"],
                )
                != (ctx.user_id, ctx.conversation_id, str(ctx.thread_id), ctx.thread_generation)
            ):
                raise ApprovalError("approval_subject_mismatch")
            with fencing_scope(ctx):
                return await approval_service.decide(
                    reference.approval_id,
                    actor=actor,
                    decision=decision,
                    expected_subject_digest=expected_subject_digest,
                )
        except (FencingError, StaleFencingTokenError, GenerationMismatchError):
            raise RuntimeRequestError("state_unavailable") from None
        finally:
            try:
                if ctx is not None:
                    release = asyncio.create_task(self._v7.release_lease_safely(ctx))
                    try:
                        await asyncio.shield(release)
                    except asyncio.CancelledError:
                        release.add_done_callback(self._log_cleanup_failure)
                        raise
            finally:
                self._release(thread, token)

    async def repair_approval_binding(self, reference, *, actor):
        """Bind an existing, uniquely verified interrupt without starting a new Run."""
        import psycopg
        from psycopg_pool import PoolClosed, PoolTimeout

        from app.workflows.approvals import ApprovalActor, ApprovalError, InterruptBindingRequest

        if not isinstance(actor, ApprovalActor):
            raise RuntimeRequestError("approval_binding_conflict")
        if self._stopping:
            raise RuntimeRequestError("runtime_stopping")
        if self._graph is None or self._approval_service is None:
            raise RuntimeRequestError("approval_binding_unavailable")
        try:
            approval, application = await self._approval_service.get_application(
                reference.approval_id
            )
        except ApprovalError as error:
            code = (
                "approval_not_found"
                if error.code == "approval_not_found"
                else "approval_binding_conflict"
            )
            raise RuntimeRequestError(code) from None
        except (psycopg.Error, PoolClosed, PoolTimeout):
            raise RuntimeRequestError("approval_binding_unavailable") from None
        thread = approval["subject_snapshot"]["thread_id"]
        if thread in self._claims:
            raise RuntimeRequestError("thread_busy")
        token = object()
        self._claims[thread] = token
        ctx = None
        try:
            if self._v7 is not None:
                subject = approval["subject_snapshot"]
                ctx = await self._v7_acquire(subject["user_id"], subject["conversation_id"], thread)
                await self._v7_check_admission_gates(ctx)
            try:
                approval, application = await self._approval_service.get_application(
                    reference.approval_id
                )
            except ApprovalError as error:
                code = (
                    "approval_not_found"
                    if error.code == "approval_not_found"
                    else "approval_binding_conflict"
                )
                raise RuntimeRequestError(code) from None
            except (psycopg.Error, PoolClosed, PoolTimeout):
                raise RuntimeRequestError("approval_binding_unavailable") from None
            if approval["subject_snapshot"]["thread_id"] != thread:
                raise RuntimeRequestError("approval_binding_conflict")
            if ctx is not None:
                subject = approval["subject_snapshot"]
                if (subject["user_id"], subject["conversation_id"]) != (
                    ctx.user_id,
                    ctx.conversation_id,
                ):
                    raise RuntimeRequestError("approval_binding_conflict")
                if "thread_generation" in approval and (
                    approval["user_id"],
                    approval["conversation_id"],
                    str(approval["thread_id"]),
                    approval["thread_generation"],
                ) != (
                    ctx.user_id,
                    ctx.conversation_id,
                    str(ctx.thread_id),
                    ctx.thread_generation,
                ):
                    raise RuntimeRequestError("approval_binding_conflict")
            inspected = await self._inspect_refund_checkpoint(approval, application)
            if inspected.kind != "pending":
                raise RuntimeRequestError("approval_binding_conflict")
            if inspected.bound:
                audit = await self._inspect_refund_checkpoint(approval, application, audit=True)
                if audit.kind != "pending" or not audit.bound:
                    raise RuntimeRequestError("approval_binding_conflict")
            elif approval["decision"] != "PENDING":
                raise RuntimeRequestError("approval_binding_conflict")
            binding = InterruptBindingRequest(
                inspected.interrupt_id,
                inspected.checkpoint_ns,
                approval["checkpoint_id"] if inspected.bound else inspected.checkpoint_id,
                approval["subject_digest"],
                approval["decision"],
            )
            try:
                with fencing_scope(ctx) if ctx is not None else nullcontext():
                    await self._approval_service.bind_interrupt(reference.approval_id, binding)
            except (FencingError, StaleFencingTokenError, GenerationMismatchError):
                raise RuntimeRequestError("state_unavailable") from None
            except ApprovalError:
                raise RuntimeRequestError("approval_binding_conflict") from None
            except (psycopg.Error, PoolClosed, PoolTimeout):
                raise RuntimeRequestError("approval_binding_unavailable") from None
            return {
                "approval_id": reference.approval_id,
                "binding_status": "bound",
                "repaired": not inspected.bound,
            }
        finally:
            try:
                if ctx is not None and self._v7 is not None:
                    release = asyncio.create_task(self._v7.release_lease_safely(ctx))
                    try:
                        await asyncio.shield(release)
                    except asyncio.CancelledError:
                        release.add_done_callback(self._log_cleanup_failure)
                        raise
            finally:
                self._release(thread, token)

    async def resume_approval(self, reference, *, actor):
        """Admit an original approval continuation under the existing thread gate."""
        import psycopg
        from psycopg_pool import PoolClosed, PoolTimeout

        from app.domain.refunds import OriginalRefundCall, RefundRejected, canonical_digest
        from app.tools.models import PreparedToolAttempt
        from app.workflows.approvals import ApprovalActor, ApprovalError

        if not isinstance(actor, ApprovalActor):
            raise RuntimeRequestError("approval_binding_conflict")
        if self._stopping:
            raise RuntimeRequestError("runtime_stopping")
        if self._graph is None or self._approval_service is None or self._scope_resolver is None:
            raise RuntimeRequestError("approval_resume_unavailable")
        try:
            approval, application = await self._approval_service.get_application(
                reference.approval_id
            )
        except ApprovalError as error:
            code = (
                "approval_not_found"
                if error.code == "approval_not_found"
                else "approval_binding_conflict"
            )
            raise RuntimeRequestError(code) from None
        except (psycopg.Error, PoolClosed, PoolTimeout):
            raise RuntimeRequestError("approval_resume_unavailable") from None
        subject = approval["subject_snapshot"]
        thread = subject["thread_id"]
        if thread in self._claims:
            active = next(
                (
                    item
                    for item in self._records.values()
                    if item.context.thread_id == thread
                    and item.context.user_id == subject["user_id"]
                    and item.context.conversation_id == subject["conversation_id"]
                    and item.execution.context.task_id == subject["task_id"]
                    and item.run_status is RunStatus.RUNNING
                ),
                None,
            )
            if active:
                return ResumeAcceptance(
                    False,
                    active.context.run_id,
                    subject["task_id"],
                    subject["operation_id"],
                    "running",
                )
            raise RuntimeRequestError("thread_busy")
        if len(self._claims) >= self._max_active:
            raise RuntimeRequestError("runtime_busy")
        token = object()
        self._claims[thread] = token
        accepted = False
        ctx = None
        try:
            if self._v7 is not None:
                ctx = await self._v7_acquire(subject["user_id"], subject["conversation_id"], thread)
            try:
                approval, application = await self._approval_service.get_application(
                    reference.approval_id
                )
            except ApprovalError:
                raise RuntimeRequestError("approval_binding_conflict") from None
            except (psycopg.Error, PoolClosed, PoolTimeout):
                raise RuntimeRequestError("approval_resume_unavailable") from None
            if (
                ctx is not None
                and "thread_generation" in approval
                and (
                    approval["user_id"],
                    approval["conversation_id"],
                    str(approval["thread_id"]),
                    approval["thread_generation"],
                )
                != (ctx.user_id, ctx.conversation_id, str(ctx.thread_id), ctx.thread_generation)
            ):
                raise RuntimeRequestError("approval_binding_conflict")
            subject = approval["subject_snapshot"]
            if subject["thread_id"] != thread:
                raise RuntimeRequestError("approval_binding_conflict")
            state = await self._inspect_refund_checkpoint(approval, application)
            if state.kind == "ended":
                return ResumeAcceptance(
                    False,
                    None,
                    subject["task_id"],
                    subject["operation_id"],
                    state.result.status,
                    state.result,
                )
            if state.kind not in ("pending", "post_gate") or not state.bound:
                raise RuntimeRequestError("execution_uncertain")
            child = state.child.values
            try:
                model_usage = ModelCallUsage(**child["model_call_usage"])
                run_usage = RunUsage(**child["run_usage"])
                if (
                    type(model_usage.model_attempts) is not int
                    or model_usage.model_attempts < 0
                    or type(run_usage.tool_calls) is not int
                    or run_usage.tool_calls < 0
                    or type(run_usage.active_elapsed_ms) is not int
                    or run_usage.active_elapsed_ms < 0
                ):
                    raise ValueError("Invalid child usage")
            except (KeyError, TypeError, ValueError):
                raise RuntimeRequestError("execution_uncertain") from None
            recovery = None
            complete_usage = True
            if state.kind == "post_gate":
                if self._refund_service is None:
                    raise RuntimeRequestError("execution_uncertain")
                try:
                    operation = await self._refund_service.get_operation(
                        user_id=subject["user_id"], operation_id=subject["operation_id"]
                    )
                except (psycopg.Error, PoolClosed, PoolTimeout, RefundRejected):
                    raise RuntimeRequestError("execution_uncertain") from None
                if (
                    not operation
                    or operation["application_id"] != subject["application_id"]
                    or operation["status"] not in ("SUCCEEDED", "PENDING")
                ):
                    raise RuntimeRequestError("execution_uncertain")
                marker = child.get("prepared_attempt")
                if marker is None and operation["status"] == "SUCCEEDED":
                    complete_usage = False
                if marker is not None:
                    try:
                        if (
                            not isinstance(marker, PreparedToolAttempt)
                            or marker.task_id != subject["task_id"]
                            or marker.call.call_id != subject["call_id"]
                            or marker.call.name != subject["tool_name"]
                            or marker.call.raw_args != application["raw_args"]
                            or marker.tool_version != subject["tool_version"]
                            or marker.normalized_args != subject["canonical_args"]
                            or marker.args_digest != canonical_digest(subject["canonical_args"])
                            or marker.operation_id != subject["operation_id"]
                            or marker.origin != "model"
                            or marker.prepared_by_node_name is not None
                            or marker.execution_node_name is not None
                            or marker.attempted_tool_calls != marker.baseline_tool_calls + 1
                            or marker.business_snapshot.get("user_id") != subject["user_id"]
                            or marker.business_snapshot.get("conversation_id")
                            != subject["conversation_id"]
                            or marker.business_snapshot.get("thread_id") != thread
                            or marker.business_snapshot.get("task_id") != subject["task_id"]
                            or marker.business_snapshot.get("workflow_id") != subject["workflow_id"]
                            or marker.business_snapshot.get("operation_id")
                            != subject["operation_id"]
                            or marker.business_snapshot.get("application_id")
                            != subject["application_id"]
                            or marker.business_snapshot.get("approval_id") != reference.approval_id
                            or marker.business_snapshot.get("run_id") != marker.run_id
                            or marker.business_snapshot.get("expected_call_digest")
                            != canonical_digest(
                                {
                                    "call_id": subject["call_id"],
                                    "name": subject["tool_name"],
                                    "version": subject["tool_version"],
                                    "args": subject["canonical_args"],
                                }
                            )
                            or marker.binding_snapshot.get("interrupt_id")
                            != approval["interrupt_id"]
                            or marker.binding_snapshot.get("checkpoint_ns")
                            != approval["checkpoint_ns"]
                            or marker.binding_snapshot.get("checkpoint_id")
                            != approval["checkpoint_id"]
                        ):
                            raise ValueError("Invalid marker association")
                        attempts = marker.attempted_tool_calls
                        timeout = marker.timeout_seconds
                        if (
                            type(attempts) is not int
                            or attempts < 0
                            or not 0 < timeout <= self._limits.active_timeout_seconds
                        ):
                            raise ValueError("Invalid marker budget")
                        run_usage = RunUsage(
                            max(run_usage.tool_calls, attempts),
                            run_usage.active_elapsed_ms + ceil(timeout * 1000),
                        )
                        complete_usage = False
                    except (AttributeError, TypeError, ValueError):
                        raise RuntimeRequestError("execution_uncertain") from None
                disposition = "succeeded" if operation["status"] == "SUCCEEDED" else "not_executed"
                if disposition == "not_executed" and _pending_contradicts(
                    state.child, subject["call_id"]
                ):
                    raise RuntimeRequestError("execution_uncertain")
                # Only the saved execute boundary bounds the possibly active handler window.
                if disposition == "not_executed" and (
                    marker is None or state.child.next != ("execute_refund",)
                ):
                    raise RuntimeRequestError("execution_uncertain")
                if disposition == "not_executed" and (
                    run_usage.tool_calls >= self._limits.max_tool_calls
                    or run_usage.active_elapsed_ms >= self._limits.active_timeout_seconds * 1000
                ):
                    raise RuntimeRequestError("execution_uncertain")
                original = OriginalRefundCall(
                    application["call_id"],
                    application["tool_name"],
                    application["tool_version"],
                    application["raw_args"],
                    application["canonical_args"],
                )
                recovery = RefundRecoveryContext(
                    thread,
                    subject["task_id"],
                    subject["workflow_id"],
                    subject["application_id"],
                    reference.approval_id,
                    subject["operation_id"],
                    subject["call_id"],
                    original.call_digest(),
                    state.checkpoint_ns,
                    state.checkpoint_id,
                    marker.attempt_id if marker else None,
                    disposition,
                    operation["execution_result"] if disposition == "succeeded" else None,
                    marker is not None
                    and state.child.next in (("execute_refund",), ("record_tool_outcome",)),
                )
            try:
                with fencing_scope(ctx) if ctx is not None else nullcontext():
                    await self._approval_service.prepare_resume(
                        reference.approval_id,
                        interrupt_id=approval["interrupt_id"],
                        checkpoint_ns=approval["checkpoint_ns"],
                    )
            except (FencingError, StaleFencingTokenError, GenerationMismatchError):
                raise RuntimeRequestError("state_unavailable") from None
            except ApprovalError as error:
                code = (
                    "approval_pending"
                    if error.code == "approval_pending"
                    else "approval_binding_conflict"
                )
                raise RuntimeRequestError(code) from None
            except (psycopg.Error, PoolClosed, PoolTimeout):
                raise RuntimeRequestError("approval_resume_unavailable") from None
            if self._stopping:
                raise RuntimeRequestError("runtime_stopping")
            try:
                previous_run_id = SpecialistInput.model_validate(child["request"]).context.run_id
            except (KeyError, TypeError, ValueError):
                raise RuntimeRequestError("execution_uncertain") from None
            run_id = str(uuid4())
            trusted = ExecutionContext(
                user_id=subject["user_id"],
                conversation_id=subject["conversation_id"],
                task_id=subject["task_id"],
                workflow_id=subject["workflow_id"],
                run_id=run_id,
            )
            scopes = self._scope_resolver(subject["user_id"])
            context = DemoContext(
                subject["user_id"], subject["conversation_id"], thread, run_id, "", scopes
            )
            record = None
            scope = RunScope(
                limits=self._limits,
                model_usage=model_usage,
                run_usage=run_usage,
                emit=lambda code: self._progress(record, code),
            )
            scope.record_context_view(child.get("context_view"))
            scope.adopt_selector_receipts(child.get("selector_receipts", []))
            child_history = child.get("context_history")
            if child_history is None:
                child_history = SpecialistInput.model_validate(child["request"]).history
            scope.context_history_override = child_history
            if self._context_manager:
                try:
                    root = await self._graph.aget_state(
                        {"configurable": {"thread_id": thread}}, subgraphs=True
                    )
                    if (
                        self._context_settings is not None
                        and not self._context_settings.context_model_window_tokens
                        and (root.values.get("context_ref") or child_history)
                    ):
                        raise RuntimeRequestError("state_unavailable")
                    await self._verify_bound_history(
                        subject["user_id"],
                        subject["conversation_id"],
                        root.values.get("context_ref"),
                        child_history,
                    )
                except (GraphProtocolError, OSError, psycopg.Error, PoolClosed, PoolTimeout):
                    raise RuntimeRequestError("state_unavailable") from None
            else:
                root = await self._graph.aget_state(
                    {"configurable": {"thread_id": thread}}, subgraphs=True
                )
                if root.values.get("context_ref") or any(
                    m.id and m.id.startswith("summary:") for i in child_history for m in i
                ):
                    raise RuntimeRequestError("state_unavailable")
            if ctx is not None:
                if state.kind != "pending":
                    raise RuntimeRequestError("execution_uncertain")
                await self._v7_admit(ctx, run_id, subject["task_id"], "RESUME")
            effective_ref = root.values.get("context_ref") if root and root.values else None
            execution = RunExecutionContext(
                trusted,
                thread,
                scopes,
                scope,
                "resume" if state.kind == "pending" else "reconcile",
                recovery,
                fencing_context=ctx,
                context_ref=effective_ref,
                context_epoch=(int(effective_ref["revision"]) if effective_ref else 0)
                if ctx is not None
                else None,
            )
            record = RunRecord(
                context,
                execution,
                None,
                ("", "approval_resume"),
                datetime.now(UTC),
                fencing_context=ctx,
            )
            record.usage_complete = complete_usage
            self._records[run_id] = record
            graph_input = (
                Command(resume={state.interrupt_id: {"approval_id": reference.approval_id}})
                if state.kind == "pending"
                else None
            )
            coroutine = self._execute(record, graph_input, token)
            try:
                record.task = asyncio.create_task(coroutine, name=f"agent-run:{run_id}")
            except BaseException:
                coroutine.close()
                self._records.pop(run_id, None)
                raise
            record.task.add_done_callback(lambda task: self._task_done(record, token, task))
            self._publish(record, "workflow_resumed", {"previous_run_id": previous_run_id})
            accepted = True
            return ResumeAcceptance(
                True, run_id, subject["task_id"], subject["operation_id"], "running"
            )
        finally:
            if not accepted:
                try:
                    if ctx is not None:
                        await self._v7.release_lease_safely(ctx)
                finally:
                    self._release(thread, token)

    async def can_resume_approval(self, reference):
        """Read-only current eligibility; admission rechecks everything under the gate."""
        import psycopg
        from psycopg_pool import PoolClosed, PoolTimeout

        from app.domain.refunds import RefundRejected, canonical_digest
        from app.tools.models import PreparedToolAttempt
        from app.workflows.approvals import ApprovalError

        if (
            self._stopping
            or self._graph is None
            or self._approval_service is None
            or self._scope_resolver is None
        ):
            return False
        try:
            approval, application = await self._approval_service.get_application(
                reference.approval_id
            )
            thread = approval["subject_snapshot"]["thread_id"]
            if thread in self._claims or len(self._claims) >= self._max_active:
                return False
            self._scope_resolver(approval["subject_snapshot"]["user_id"])
            inspected = await self._inspect_refund_checkpoint(approval, application)
            if not inspected.bound or inspected.kind not in ("pending", "post_gate"):
                return False
            child_values = inspected.child.values
            model_usage = ModelCallUsage(**child_values["model_call_usage"])
            run_usage = RunUsage(**child_values["run_usage"])
            SpecialistInput.model_validate(child_values["request"])
            if (
                type(model_usage.model_attempts) is not int
                or model_usage.model_attempts < 0
                or type(run_usage.tool_calls) is not int
                or run_usage.tool_calls < 0
                or type(run_usage.active_elapsed_ms) is not int
                or run_usage.active_elapsed_ms < 0
            ):
                return False
            if approval["decision"] == "PENDING" and approval["expires_at"] > approval["db_now"]:
                return False
            if inspected.kind == "post_gate":
                if self._refund_service is None:
                    return False
                subject = approval["subject_snapshot"]
                operation = await self._refund_service.get_operation(
                    user_id=subject["user_id"], operation_id=subject["operation_id"]
                )
                if (
                    not operation
                    or operation["application_id"] != subject["application_id"]
                    or operation["status"] not in ("SUCCEEDED", "PENDING")
                ):
                    return False
                marker = inspected.child.values.get("prepared_attempt")
                if marker is not None and (
                    not isinstance(marker, PreparedToolAttempt)
                    or marker.task_id != subject["task_id"]
                    or marker.call.call_id != subject["call_id"]
                    or marker.call.name != subject["tool_name"]
                    or marker.call.raw_args != application["raw_args"]
                    or marker.tool_version != subject["tool_version"]
                    or marker.normalized_args != subject["canonical_args"]
                    or marker.args_digest != canonical_digest(subject["canonical_args"])
                    or marker.operation_id != subject["operation_id"]
                    or marker.origin != "model"
                    or marker.prepared_by_node_name is not None
                    or marker.execution_node_name is not None
                    or marker.attempted_tool_calls != marker.baseline_tool_calls + 1
                    or marker.business_snapshot.get("user_id") != subject["user_id"]
                    or marker.business_snapshot.get("conversation_id") != subject["conversation_id"]
                    or marker.business_snapshot.get("thread_id") != thread
                    or marker.business_snapshot.get("task_id") != subject["task_id"]
                    or marker.business_snapshot.get("workflow_id") != subject["workflow_id"]
                    or marker.business_snapshot.get("operation_id") != subject["operation_id"]
                    or marker.business_snapshot.get("application_id") != subject["application_id"]
                    or marker.business_snapshot.get("approval_id") != reference.approval_id
                    or marker.business_snapshot.get("run_id") != marker.run_id
                    or marker.business_snapshot.get("expected_call_digest")
                    != canonical_digest(
                        {
                            "call_id": subject["call_id"],
                            "name": subject["tool_name"],
                            "version": subject["tool_version"],
                            "args": subject["canonical_args"],
                        }
                    )
                    or marker.binding_snapshot.get("interrupt_id") != approval["interrupt_id"]
                    or marker.binding_snapshot.get("checkpoint_ns") != approval["checkpoint_ns"]
                    or marker.binding_snapshot.get("checkpoint_id") != approval["checkpoint_id"]
                    or type(marker.attempted_tool_calls) is not int
                    or marker.attempted_tool_calls < 0
                    or not 0 < marker.timeout_seconds <= self._limits.active_timeout_seconds
                ):
                    return False
                if operation["status"] == "PENDING":
                    if _pending_contradicts(inspected.child, subject["call_id"]):
                        return False
                    if marker is None or inspected.child.next != ("execute_refund",):
                        return False
                    usage = inspected.child.values["run_usage"]
                    count = usage["tool_calls"]
                    elapsed = usage["active_elapsed_ms"]
                    if marker is not None:
                        if (
                            not isinstance(marker, PreparedToolAttempt)
                            or marker.operation_id != subject["operation_id"]
                            or marker.task_id != subject["task_id"]
                            or marker.call.call_id != subject["call_id"]
                            or marker.normalized_args != subject["canonical_args"]
                            or not 0 < marker.timeout_seconds <= self._limits.active_timeout_seconds
                        ):
                            return False
                        count = max(count, marker.attempted_tool_calls)
                        elapsed += ceil(marker.timeout_seconds * 1000)
                    if (
                        count >= self._limits.max_tool_calls
                        or elapsed >= self._limits.active_timeout_seconds * 1000
                    ):
                        return False
            return True
        except ApprovalError:
            raise RuntimeRequestError("approval_binding_conflict") from None
        except (psycopg.Error, PoolClosed, PoolTimeout):
            raise RuntimeRequestError("approval_resume_unavailable") from None
        except (KeyError, TypeError, ValueError, AttributeError):
            return False
        except RefundRejected:
            return False

    async def submit(
        self,
        context: DemoContext,
        *,
        options: SubmitOptions,
        subscription_owner: SubscriptionOwner | None = None,
    ) -> RunHandle:
        import psycopg
        from psycopg_pool import PoolClosed, PoolTimeout

        self._prune()
        if self._stopping:
            raise RuntimeRequestError("runtime_stopping")
        if self._graph is None:
            raise AgentNotReadyError()
        key = (context.user_id, context.conversation_id, options.request_id)
        fingerprint = (context.message, options.input_mode)
        previous = self._requests.get(key) if options.request_id is not None else None
        if previous is not None:
            record = self._records[previous]
            if record.context.thread_id != context.thread_id:
                raise RuntimeRequestError("run_not_found")
            if record.fingerprint != fingerprint:
                raise RuntimeRequestError("request_id_conflict")
            subscription = self._attach(record, subscription_owner) if subscription_owner else None
            return self._handle(record, subscription)
        thread = context.thread_id
        if thread in self._uncertain:
            raise RuntimeRequestError("execution_uncertain")
        if thread in self._claims:
            raise RuntimeRequestError("thread_busy")
        if len(self._claims) >= self._max_active:
            raise RuntimeRequestError("runtime_busy")
        token = object()
        self._claims[thread] = token
        accepted = False
        record = None
        ctx = None
        try:
            if self._v7 is not None:
                ctx = await self._v7_acquire(context.user_id, context.conversation_id, thread)
                await self._v7_check_admission_gates(ctx, check_outcomes=True)
            saved = await self._load_state(
                user_id=context.user_id, conversation_id=context.conversation_id, thread_id=thread
            )
            if self._stopping:
                raise RuntimeRequestError("runtime_stopping")
            mode = self._input_mode(saved, options)
            migration_status = None
            if (
                saved
                and mode == "new"
                and saved["task_status"] in (TaskStatus.COMPLETED, TaskStatus.REJECTED)
                and self._context_manager
            ):
                from app.context.migration import recover_public_metadata

                try:
                    metadata, migration_status = await recover_public_metadata(
                        self._graph, thread, context.user_id, context.conversation_id, saved
                    )
                except Exception as error:
                    logger.warning(
                        "Checkpoint history read failed category=%s", type(error).__name__
                    )
                    raise RuntimeRequestError("state_unavailable") from None
                saved = {**saved, "public_message_metadata": metadata}
            plan = None
            stale_revision = None
            context_enabled = self._context_settings is None or bool(
                self._context_settings.context_model_window_tokens
                and self._context_settings.context_model_output_tokens
            )
            if (
                not context_enabled
                and saved
                and (
                    saved.get("context_ref") or mode == "continue" and saved.get("context_history")
                )
            ):
                raise RuntimeRequestError("state_unavailable")
            if self._context_manager and saved:
                await self._confirm_context(
                    context.thread_id,
                    context.user_id,
                    context.conversation_id,
                    record_receipt=False,
                )
                if (
                    context_enabled
                    and mode == "new"
                    and saved["task_status"]
                    in (
                        TaskStatus.COMPLETED,
                        TaskStatus.REJECTED,
                    )
                ):
                    plan, stale_revision = await self._context_candidate(context, saved)
            task_id = saved["task_id"] if mode == "continue" else str(uuid4())
            trusted = ExecutionContext(
                user_id=context.user_id,
                conversation_id=context.conversation_id,
                task_id=task_id,
                workflow_id=task_id,
                run_id=context.run_id,
            )
            prepared = create_turn_state(trusted, context.message, task_mode=mode, saved_task=saved)
            if migration_status is not None:
                prepared["context_migration_status"] = migration_status
            try:
                prepared["context_history"] = (
                    (
                        await self._context_history(context, saved, plan)
                        if mode == "new"
                        else deepcopy(saved.get("context_history", []))
                    )
                    if context_enabled
                    else []
                )
                if self._context_manager and saved and mode == "continue":
                    await self._verify_bound_history(
                        context.user_id,
                        context.conversation_id,
                        saved.get("context_ref"),
                        prepared["context_history"],
                    )
            except (GraphProtocolError, OSError, psycopg.Error, PoolClosed, PoolTimeout):
                raise RuntimeRequestError("state_unavailable") from None
            scope = RunScope(
                limits=self._limits,
                model_usage=ModelCallUsage(**prepared["model_call_usage"]),
                run_usage=RunUsage(**prepared["run_usage"]),
                emit=lambda code: self._progress(record, code),
            )
            if mode == "continue":
                scope.record_context_view(saved.get("context_view"))
                scope.adopt_selector_receipts(saved.get("selector_receipts", []))
            compactor = None
            if (
                self._maintenance
                and self._maintenance.enabled
                and mode == "new"
                and saved
                and plan is None
                and saved["task_status"] in (TaskStatus.COMPLETED, TaskStatus.REJECTED)
            ):
                source_snapshot = await self._graph.aget_state(
                    {"configurable": {"thread_id": thread}}
                )
                compactor = self._run_compactor(context, source_snapshot, scope)
            if ctx is not None:
                await self._v7_admit(ctx, context.run_id, task_id, "NORMAL")
            effective_ref = (
                {"revision": int(plan["revision"]), "summary_id": str(plan["summary_id"])}
                if plan
                else (saved.get("context_ref") if saved else None)
            )
            execution = RunExecutionContext(
                trusted,
                thread,
                context.permission_scopes,
                scope,
                context_adoption=plan,
                stale_context_revision=stale_revision,
                allow_context_receipt=(
                    mode == "new"
                    and (
                        saved is None
                        or saved["task_status"] in (TaskStatus.COMPLETED, TaskStatus.REJECTED)
                    )
                ),
                context_compactor=compactor,
                fencing_context=ctx,
                context_ref=effective_ref,
                context_epoch=(int(effective_ref["revision"]) if effective_ref else 0)
                if ctx is not None
                else None,
            )
            record = RunRecord(
                context,
                execution,
                options.request_id,
                fingerprint,
                datetime.now(UTC),
                fencing_context=ctx,
            )
            # No awaits from registration through owner adoption, task creation and return.
            self._records[context.run_id] = record
            if options.request_id is not None:
                self._requests[key] = context.run_id
            subscription = self._attach(record, subscription_owner) if subscription_owner else None
            coroutine = self._execute(record, prepared, token)
            try:
                record.task = asyncio.create_task(coroutine, name=f"agent-run:{context.run_id}")
            except BaseException:
                coroutine.close()
                raise
            record.task.add_done_callback(lambda task: self._task_done(record, token, task))
            accepted = True
            return self._handle(record, subscription)
        finally:
            if not accepted:
                if record is not None:
                    if record.subscription is not None:
                        record.subscription.close()
                    self._records.pop(context.run_id, None)
                    if options.request_id is not None:
                        self._requests.pop(key, None)
                try:
                    if ctx is not None:
                        await self._v7.release_lease_safely(ctx)
                finally:
                    self._release(thread, token)

    async def _confirm_context(self, thread_id, user_id, conversation_id, *, record_receipt=True):
        """Receipt only follows a real Saver read; it never advances or resumes the graph."""
        from app.context.models import SessionIdentity

        snapshot = await self._graph.aget_state({"configurable": {"thread_id": thread_id}})
        saved = await self._graph.checkpointer.aget_tuple(snapshot.config)
        values = saved.checkpoint["channel_values"] if saved else {}
        ref = values.get("context_ref") if values else None
        if not ref:
            return
        if values.get("user_id") != user_id or values.get("conversation_id") != conversation_id:
            raise GraphProtocolError("Context checkpoint owner mismatch")
        identity = SessionIdentity(user_id=user_id, conversation_id=conversation_id)
        revision = await self._context_manager.repository.get_revision(identity, ref["revision"])
        if (
            revision is None
            or revision.summary_id != ref["summary_id"]
            or revision.status not in {"PUBLISHED", "APPLIED"}
            or any(m.id in revision.message_ids for m in values.get("messages", []))
        ):
            raise GraphProtocolError("Context checkpoint reference mismatch")
        if revision.status == "PUBLISHED" and record_receipt:
            await self._context_manager.repository.mark_revision(
                identity,
                revision.revision,
                "APPLIED",
                snapshot.config["configurable"]["checkpoint_id"],
            )

    async def reconcile_context_receipt(self, *, thread_id, user_id, conversation_id):
        """Repair only a receipt while owning the session; never resume its execution."""
        if self._stopping:
            raise RuntimeRequestError("runtime_stopping")
        if thread_id in self._claims:
            raise RuntimeRequestError("thread_busy")
        token = object()
        self._claims[thread_id] = token
        try:
            if self._context_manager is not None:
                await self._confirm_context(thread_id, user_id, conversation_id)
        finally:
            self._release(thread_id, token)

    async def _context_candidate(self, context, saved):
        from app.context.models import SessionIdentity

        identity = SessionIdentity(user_id=context.user_id, conversation_id=context.conversation_id)
        ref = saved.get("context_ref")
        base = ref.get("revision") if ref else None
        repo = self._context_manager.repository
        candidate = await repo.candidate_revision(identity, base)
        if candidate is None:
            return None, None
        current = await self._graph.aget_state({"configurable": {"thread_id": context.thread_id}})
        source = await self._graph.aget_state(
            {
                "configurable": {
                    "thread_id": context.thread_id,
                    "checkpoint_id": candidate.source_checkpoint_id,
                }
            }
        )
        plan = await self._context_manager.adoption_plan(
            identity, current, source, candidate, max_bytes=self._context_read_bytes
        )
        return plan, candidate.revision if plan is None else None

    async def _context_history(self, context, saved, plan):
        """Read only the checkpoint-bound summary and complete public hot tasks."""
        from langchain_core.messages import AIMessage, HumanMessage

        from app.context.models import SessionIdentity

        if not saved:
            return []
        history = []
        ref = (
            {"revision": plan["revision"], "summary_id": plan["summary_id"]}
            if plan
            else saved.get("context_ref")
        )
        if ref:
            if self._context_manager is None:
                raise GraphProtocolError("Context manager unavailable")
            identity = SessionIdentity(
                user_id=context.user_id, conversation_id=context.conversation_id
            )
            revision = await self._context_manager.repository.get_revision(
                identity, ref["revision"]
            )
            summary = await self._context_manager.repository.get_summary(
                identity, ref["summary_id"]
            )
            if (
                revision is None
                or revision.summary_id != ref["summary_id"]
                or revision.status not in {"PUBLISHED", "APPLIED"}
                or summary is None
            ):
                raise GraphProtocolError("Context reference unavailable")
            await self._verify_bound_history(context.user_id, context.conversation_id, ref, [])
            history.append([HumanMessage(content=summary.text, id="summary:" + summary.summary_id)])
        removed = set(plan["message_ids"]) if plan else set()
        metadata = saved.get("public_message_metadata", {})
        groups = []
        for message in saved.get("messages", []):
            if message.id in removed:
                continue
            item = metadata.get(message.id)
            if (
                not item
                or item.get("task_status") not in ("completed", "rejected")
                or type(message) not in (HumanMessage, AIMessage)
                or not isinstance(message.content, str)
                or isinstance(message, AIMessage)
                and (message.tool_calls or message.invalid_tool_calls)
            ):
                continue
            task_id = item.get("task_id")
            if not task_id:
                continue
            if not groups or groups[-1][0] != task_id:
                groups.append((task_id, []))
            groups[-1][1].append(type(message)(content=message.content, id=message.id))
        for _, messages in groups:
            if (
                messages
                and isinstance(messages[0], HumanMessage)
                and isinstance(messages[-1], AIMessage)
            ):
                history.append(messages)
        return history

    async def _verify_bound_history(self, user_id, conversation_id, ref, history):
        """Verify the immutable original summaries and all archive dependencies."""
        from app.context.models import SessionIdentity

        identity = SessionIdentity(user_id=user_id, conversation_id=conversation_id)
        required = {}
        if ref:
            revision = await self._context_manager.repository.get_revision(
                identity, ref["revision"]
            )
            if (
                revision is None
                or revision.summary_id != ref["summary_id"]
                or revision.status not in {"PUBLISHED", "APPLIED"}
            ):
                raise GraphProtocolError("Context revision unavailable")
            required[ref["summary_id"]] = None
        for interaction in history:
            for message in interaction:
                if message.id and message.id.startswith("summary:"):
                    required[message.id.removeprefix("summary:")] = message.content
        for summary_id, expected in required.items():
            summary = await self._context_manager.repository.get_summary(identity, summary_id)
            if summary is None or (expected is not None and expected != summary.text):
                raise GraphProtocolError("Context summary unavailable")
            remaining = self._context_read_bytes
            messages = []
            for archive_ref in summary.archive_refs:
                archive = await self._context_manager.repository.get(identity, archive_ref)
                if archive is None:
                    raise GraphProtocolError("Context archive unavailable")
                try:
                    size = self._context_manager.store._path(archive.relative_path).stat().st_size
                    if size > remaining:
                        raise GraphProtocolError("Context archive exceeds read budget")
                    messages.extend(self._context_manager.store.read(archive, remaining))
                except (OSError, ValueError):
                    raise GraphProtocolError("Context archive integrity failure") from None
                remaining -= size
            if tuple(m.message_id for m in messages) != summary.message_ids:
                raise GraphProtocolError("Context summary coverage mismatch")

    def _run_compactor(self, context, snapshot, scope):
        """Compress only already-completed checkpoint history using this Run's budget."""
        from dataclasses import replace

        from langchain_core.messages import HumanMessage
        from langchain_core.messages.utils import count_tokens_approximately

        from app.context.compaction import SUMMARY_PROMPT_VERSION
        from app.context.models import SessionIdentity
        from app.runtime.model_gateway import ModelCallError, UsageReport

        used = False

        async def compact(model_context):
            nonlocal used
            if used or self._stopping or scope.finished:
                raise ModelCallError(
                    "context_budget_exceeded",
                    model_usage=scope.model_usage(),
                    usage=UsageReport(None, None, None, "unknown"),
                )
            # The summary is an additional model call; retain the business calls
            # and their configured time before publishing or invoking it.
            reserved = 1 + model_context.reserved_attempts
            limits = self._maintenance.gateway.limits
            available = scope.remaining_active_seconds() - reserved * limits.timeout_seconds
            if (
                limits.max_attempts - scope.model_usage().model_attempts <= reserved
                or available <= 0
            ):
                raise ModelCallError(
                    "model_limit_exceeded",
                    model_usage=scope.model_usage(),
                    usage=UsageReport(None, None, None, "unknown"),
                )
            summary_deadline = time.monotonic() + available
            used = True
            identity = SessionIdentity(
                user_id=context.user_id, conversation_id=context.conversation_id
            )
            try:
                source = await self._maintenance._source(identity, snapshot, retain_recent=0)
                if source is None:
                    raise ValueError("No completed history available")
                archive = await self._context_manager.publish(
                    identity,
                    source["checkpoint"],
                    source["parts"],
                    retain_recent=0,
                    max_messages=self._context_settings.context_archive_segment_messages,
                    session_status="RUNNING",
                    run_scope=scope,
                    execution_mode="normal",
                )
                if archive.archive_ref != source["archive_ref"]:
                    raise ValueError("Compaction archive source mismatch")
                base, parent = source["base"], source["parent"]
                summary, _ = await self._context_manager.compact(
                    identity,
                    archive_refs=source["refs"],
                    parent_summary_id=parent.summary_id if parent else None,
                    source_checkpoint_id=source["checkpoint"],
                    version=base["revision"] + 1 if base else 1,
                    policy_version="context-run-v2-231",
                    model_version=self._context_settings.model_name,
                    prompt_version=SUMMARY_PROMPT_VERSION,
                    max_bytes=self._context_settings.context_archive_read_bytes,
                    gateway=self._maintenance.gateway,
                    token_counter=count_tokens_approximately,
                    max_input_tokens=self._context_settings.context_archive_read_tokens,
                    max_output_tokens=self._context_settings.context_summary_output_tokens,
                    settings=self._context_settings,
                    run_scope=scope,
                    run_context=replace(
                        model_context,
                        history=(),
                        on_compact=None,
                        on_context_view=None,
                        on_context_usage=None,
                        prevalidated_summary=True,
                        reserved_attempts=reserved,
                        deadline_monotonic=summary_deadline,
                    ),
                    execution_mode="normal",
                )
                selected = {m.message_id for m in source["selected"]}
                remainder = []
                for interaction in model_context.history:
                    ids = {m.id for m in interaction}
                    if parent and ids == {"summary:" + parent.summary_id}:
                        continue
                    if ids & selected:
                        if not ids <= selected:
                            raise ValueError("Compaction cannot split an interaction")
                        continue
                    remainder.append(list(interaction))
                result = [
                    [HumanMessage(content=summary.text, id="summary:" + summary.summary_id)],
                    *remainder,
                ]
                ctx = getattr(scope, "v7_fencing_context", None)
                if getattr(self, "_v7", None) is not None and ctx is not None:
                    from app.context.frontier import compute_summary_content_hash

                    task_id = scope.v7_task_id
                    old = await self._v7.get_active_override(
                        user_id=ctx.user_id,
                        conversation_id=ctx.conversation_id,
                        thread_id=ctx.thread_id,
                        thread_generation=ctx.thread_generation,
                        task_id=task_id,
                    )
                    anchor = await self._v7.repo.get_active_anchor(
                        ctx.user_id, ctx.conversation_id, ctx.thread_generation
                    )
                    if anchor is None:
                        raise GraphProtocolError("Compaction anchor unavailable")
                    remainder_ids = [m.id for group in remainder for m in group if m.id]
                    _, hot, _ = compute_checkpoint_frontier(snapshot.values)
                    frontier, _, _ = compute_checkpoint_frontier(
                        {
                            **snapshot.values,
                            "context_ref": {
                                "revision": 1,
                                "summary_id": summary.summary_id,
                            },
                        },
                        summary_text=summary.text,
                        excluded_message_ids=[mid for mid in hot if mid not in set(remainder_ids)],
                    )
                    if old:
                        await self._v7.discard_override(
                            ctx=ctx, override_id=old["override_id"], task_id=task_id
                        )
                    override_id = str(uuid4())
                    await self._v7.prepare_override(
                        ctx=ctx,
                        override_id=override_id,
                        task_id=task_id,
                        generation=old["generation"] + 1 if old else 1,
                        created_by_run_id=context.run_id,
                        last_used_run_id=context.run_id,
                        base_epoch_id=anchor["epoch_id"],
                        base_frontier_hash=anchor["frontier_hash"],
                        base_checkpoint_id=source["checkpoint"],
                        summary_id=summary.summary_id,
                        summary_content_hash=compute_summary_content_hash(summary.text),
                        covered_message_ids=sorted(selected),
                        remainder_message_ids=remainder_ids,
                        override_frontier_hash=frontier.frontier_hash,
                    )
                    scope.active_override_id = override_id
                    hook = getattr(scope, "v7_commit_hook", None)
                    if hook is not None:
                        hook.active_override_id = override_id
                scope.context_history_override = result
                return tuple(tuple(i) for i in result)
            except ModelCallError:
                raise
            except Exception as error:
                logger.warning("Run context compaction failed category=%s", type(error).__name__)
                raise ModelCallError(
                    "context_compaction_failed",
                    model_usage=scope.model_usage(),
                    usage=UsageReport(None, None, None, "unknown"),
                ) from None

        return compact

    def _input_mode(self, saved, options):
        if not saved:
            return "new"
        status = TaskStatus(saved["task_status"])
        if status in (TaskStatus.WAITING_APPROVAL, TaskStatus.PAUSED):
            raise RuntimeRequestError("task_blocked")
        if status is TaskStatus.FAILED and options.input_mode == "auto":
            raise RuntimeRequestError("explicit_new_task_required")
        if status is TaskStatus.NEEDS_INPUT and options.input_mode == "auto":
            return "continue"
        return "new"

    async def _load_state(self, *, user_id, conversation_id, thread_id):
        try:
            snapshot = await self._graph.aget_state({"configurable": {"thread_id": thread_id}})
        except Exception as error:
            logger.warning("State read failed category=%s", type(error).__name__)
            raise RuntimeRequestError("state_unavailable") from None
        saved = snapshot.values
        interrupted = getattr(snapshot, "interrupts", ())
        if (
            interrupted
            or snapshot.next
            or (
                self._v7 is not None
                and saved
                and saved.get("task_status") in (TaskStatus.RUNNING, TaskStatus.FAILED)
            )
        ):
            if self._v7 is not None and saved:
                try:
                    generation = await self._v7.repo.get_generation_state(thread_id)
                    if generation and generation["lifecycle_state"] == "ACTIVE":
                        revision = generation["current_generation"]
                        block = await self._v7.repo.get_active_conflict_block(thread_id, revision)
                        intent = await self._v7.repo.get_active_intent(
                            user_id, conversation_id, revision
                        )
                        outcomes = await self._v7.list_thread_outcomes(
                            user_id=user_id,
                            conversation_id=conversation_id,
                            thread_id=thread_id,
                            thread_generation=revision,
                        )
                        if block is None and intent is None and outcomes:
                            outcome = outcomes[0]
                            if interrupted and (
                                saved.get("user_id") == user_id
                                and saved.get("conversation_id") == conversation_id
                                and outcome["execution_status"] == "FAILED"
                                and (outcome["error"] or {}).get("code")
                                == "approval_interrupt_conflict"
                                and outcome["active_commit_id"] is None
                            ):
                                async with self._v7.repo.pool.connection() as conn:
                                    cursor = await conn.execute(
                                        "SELECT 1 FROM approval_conflict_blocks "
                                        "WHERE user_id=%s AND conversation_id=%s AND thread_id=%s "
                                        "AND thread_generation=%s AND old_run_id=%s "
                                        "AND status='TERMINATED' LIMIT 1",
                                        (
                                            user_id,
                                            conversation_id,
                                            thread_id,
                                            revision,
                                            outcome["run_id"],
                                        ),
                                    )
                                    if await cursor.fetchone():
                                        return {**saved, "task_status": TaskStatus.FAILED}
                            if not interrupted and (
                                saved.get("user_id") == user_id
                                and saved.get("conversation_id") == conversation_id
                                and outcome["execution_status"] == "FAILED"
                                and outcome["context_commit_status"]
                                in ("NONE", "COMMITTED", "FAILED")
                                and outcome["active_commit_id"] is None
                                and (outcome["error"] or {}).get("code")
                                != "run_interrupted_reconcile_required"
                            ):
                                if self._v7_recovery is not None and not any(
                                    item["task_id"] == outcome["task_id"]
                                    and item["execution_status"] == "COMPLETED"
                                    for item in outcomes
                                ):
                                    (
                                        refunds,
                                        approvals,
                                    ) = await self._v7_recovery.read_task_refund_and_approval_facts(
                                        user_id=user_id,
                                        conversation_id=conversation_id,
                                        thread_id=thread_id,
                                        thread_generation=revision,
                                        task_id=outcome["task_id"],
                                    )
                                    if any(
                                        r["status"] in ("SUCCEEDED", "PENDING") for r in refunds
                                    ):
                                        raise RuntimeRequestError("execution_uncertain")
                                return {**saved, "task_status": TaskStatus.FAILED}
                except Exception as error:
                    logger.warning("Outcome read failed category=%s", type(error).__name__)
            self._uncertain.add(thread_id)
            raise RuntimeRequestError("execution_uncertain")
        if not saved:
            return None
        try:
            trusted = ExecutionContext(**{key: saved[key] for key in ExecutionContext.model_fields})
            if trusted.user_id != user_id or trusted.conversation_id != conversation_id:
                raise ValueError("State owner mismatch")
            status = TaskStatus(saved["task_status"])
            if status is TaskStatus.RUNNING:
                self._uncertain.add(thread_id)
                raise RuntimeRequestError("execution_uncertain")
            for name, fields in (
                ("model_call_usage", ("model_attempts",)),
                ("run_usage", ("tool_calls", "active_elapsed_ms")),
            ):
                values = saved[name]
                if set(values) != set(fields) or any(
                    type(values[key]) is not int or values[key] < 0 for key in fields
                ):
                    raise ValueError("Invalid usage snapshot")
            if status is TaskStatus.NEEDS_INPUT:
                pending = PendingTask.model_validate(saved["pending_task"])
                for key in ("user_id", "conversation_id", "task_id", "workflow_id"):
                    if getattr(pending, key) != getattr(trusted, key):
                        raise ValueError("Invalid pending association")
                if not isinstance(saved["task_message_ids"], list):
                    raise ValueError("Invalid task message scope")
        except (KeyError, TypeError, ValueError, ValidationError):
            raise RuntimeRequestError("state_unavailable") from None
        return saved

    async def _execute(self, record, prepared, token):
        scope = record.execution.scope
        work = None
        scope.start_active_period()
        ctx = record.fencing_context
        lease_lost = False
        skip_failure_write = False

        async def failure_code(code):
            nonlocal skip_failure_write
            if ctx is None or self._v7_recovery is None:
                return code
            try:
                refunds, _ = await self._v7_recovery.read_task_refund_and_approval_facts(
                    user_id=ctx.user_id,
                    conversation_id=ctx.conversation_id,
                    thread_id=ctx.thread_id,
                    thread_generation=ctx.thread_generation,
                    task_id=record.execution.context.task_id,
                )
                uncertain = any(r["status"] in ("PENDING", "SUCCEEDED") for r in refunds)
            except (psycopg.Error, PoolClosed, PoolTimeout, OSError):
                uncertain = True
            if uncertain:
                skip_failure_write = True
                return "execution_uncertain"
            return code

        if ctx is not None and self._v7 is not None:
            current_task = asyncio.current_task()

            def on_lease_lost(error):
                nonlocal lease_lost
                lease_lost = True
                current_task.cancel()

            record.lease_heartbeat = self._v7.start_lease_heartbeat(ctx, on_lost=on_lease_lost)
        try:
            from app.runtime.selection_reservation import SelectionReservation

            source = await self._graph.aget_state(
                {"configurable": {"thread_id": record.context.thread_id}},
                subgraphs=record.execution.execution_mode != "normal",
            )
            owner = {
                key: getattr(record.execution.context, key)
                for key in ("user_id", "conversation_id", "task_id")
            }
            reservation = SelectionReservation(
                self._graph.checkpointer,
                thread_id=record.context.thread_id,
                owner=owner,
                run_id=record.execution.context.run_id,
                source_checkpoint_id=source.config.get("configurable", {}).get("checkpoint_id"),
            )
            if source.config.get("configurable", {}).get("checkpoint_id"):
                saved_source = await self._graph.checkpointer.aget_tuple(source.config)
                if saved_source is None:
                    raise GraphProtocolError("Selection source checkpoint unavailable")
                source = source._replace(values=saved_source.checkpoint["channel_values"])
            commit_hook = None
            if self._v7 is not None and ctx is not None:
                summary_loader = verify = None
                if self._context_manager is not None:
                    from app.context.models import SessionIdentity

                    identity = SessionIdentity(
                        user_id=ctx.user_id, conversation_id=ctx.conversation_id
                    )

                    async def summary_loader(summary_id):
                        return await self._context_manager.repository.get_summary(
                            identity, summary_id
                        )

                    async def verify(ref, history):
                        return await self._verify_bound_history(
                            ctx.user_id, ctx.conversation_id, ref, history
                        )

                await self._v7.bootstrap_legacy_anchor_if_needed(
                    ctx=ctx,
                    checkpoint_id=source.config.get("configurable", {}).get("checkpoint_id"),
                    values=source.values,
                    summary_loader=summary_loader,
                    verify_bound_history=verify,
                )
                checkpoint_id = source.config.get("configurable", {}).get("checkpoint_id")
                db_override = await self._v7.get_active_override(
                    user_id=ctx.user_id,
                    conversation_id=ctx.conversation_id,
                    thread_id=ctx.thread_id,
                    thread_generation=ctx.thread_generation,
                    task_id=record.execution.context.task_id,
                )
                child_override_id = None
                if source.tasks:
                    nested = await self._graph.aget_state(
                        {"configurable": {"thread_id": record.context.thread_id}},
                        subgraphs=True,
                    )
                    pending = list(nested.tasks)
                    while pending:
                        child = pending.pop().state
                        if child is not None and hasattr(child, "values"):
                            found = child.values.get("active_override_id")
                            if found and child_override_id and found != child_override_id:
                                raise GraphProtocolError("Conflicting child override references")
                            child_override_id = found or child_override_id
                            pending.extend(child.tasks)
                anchor = await self._v7.repo.get_active_anchor(
                    ctx.user_id, ctx.conversation_id, ctx.thread_generation
                )
                frontier_hash = anchor["frontier_hash"] if anchor else None
                root_override_id = source.values.get("active_override_id")
                if source.values.get("task_id") not in (None, record.execution.context.task_id):
                    root_override_id = None
                decision = resolve_override_state(
                    root_override_id=root_override_id,
                    child_override_id=child_override_id,
                    db_override=db_override,
                    task_id=record.execution.context.task_id,
                    current_checkpoint_id=checkpoint_id,
                    current_frontier_hash=frontier_hash,
                )
                scope.active_override_id = decision["override_id"]
                scope.v7_fencing_context = ctx
                scope.v7_task_id = record.execution.context.task_id
                if decision["action"] in ("bind", "bind_child"):
                    await self._bind_active_override(record, checkpoint_id)
                if isinstance(prepared, dict) and decision["override_id"] is not None:
                    prepared["active_override_id"] = decision["override_id"]
                commit_hook = V7RunCommitHook(
                    self._v7,
                    self._graph,
                    ctx,
                    record.context.run_id,
                    record.execution.context.task_id,
                    context_manager=self._context_manager,
                    adoption_plan=record.execution.context_adoption,
                    active_override_id=decision["override_id"],
                    is_reconcile=record.execution.execution_mode == "reconcile",
                )
                scope.v7_commit_hook = commit_hook
                record.execution = replace(record.execution, v7_commit_hook=commit_hook)
            if record.execution.execution_mode != "normal" and source.tasks:
                child = source.tasks[0].state
                if child is not None and hasattr(child, "config"):
                    saved_child = await self._graph.checkpointer.aget_tuple(child.config)
                    if saved_child is None:
                        raise GraphProtocolError("Selection child checkpoint unavailable")
                    child_values = saved_child.checkpoint["channel_values"]
                    source = source._replace(
                        values={
                            **source.values,
                            "model_call_usage": child_values["model_call_usage"],
                            "tool_selection_record": child_values.get("tool_selection_record"),
                        }
                    )
            is_reconcile = record.execution.execution_mode == "reconcile"
            with fencing_scope(ctx) if ctx is not None else nullcontext():
                await reservation.load(source, reconcile_original=is_reconcile)
            if reservation.value is not None:
                scope.adopt_selector_receipts(reservation.value.get("selector_receipts", []))
            scope.selection_reservation = reservation
            if record.execution.execution_mode != "normal" and reservation.value is not None:
                scope.adopt_model_usage(
                    ModelCallUsage(
                        max(scope.model_usage().model_attempts, reservation.value["attempts"])
                    )
                )
                with fencing_scope(ctx) if ctx is not None else nullcontext():
                    await reservation.begin_existing(
                        scope.model_usage().model_attempts, reconcile_original=is_reconcile
                    )
            if record.execution.stale_context_revision is not None:
                from app.context.models import SessionIdentity

                identity = SessionIdentity(
                    user_id=record.context.user_id, conversation_id=record.context.conversation_id
                )
                await self._context_manager.repository.mark_revision(
                    identity, record.execution.stale_context_revision, "STALE"
                )
            if (
                scope.remaining_active_seconds() <= 0
                and record.execution.execution_mode == "normal"
            ):
                raise TimeoutError
            async with asyncio.timeout(None) as deadline:
                remaining = scope.remaining_active_seconds()
                # Exhausted recovery may only perform guarded reconciliation and closure.
                # Its wall-clock cleanup bound grants no additional execution budget.
                deadline.reschedule(
                    asyncio.get_running_loop().time()
                    + (remaining if remaining > 0 else self._limits.active_timeout_seconds)
                )
                scope.bind_deadline(deadline)
                with fencing_scope(ctx) if ctx is not None else nullcontext():
                    result = await self._graph.ainvoke(
                        prepared,
                        {"configurable": {"thread_id": record.context.thread_id}},
                        context=record.execution,
                        durability="sync",
                    )
                if result.get("__interrupt__"):
                    await self._finalize_approval_pause(record, result["__interrupt__"])
                    return
                actual = ExecutionContext(
                    **{key: result[key] for key in ExecutionContext.model_fields}
                )
                if actual != record.execution.context or not scope.finished:
                    raise GraphProtocolError("Graph did not commit an ordinary run finish")
                if result["model_call_usage"] != asdict(scope.model_usage()) or result[
                    "run_usage"
                ] != asdict(scope.run_usage()):
                    raise GraphProtocolError("Graph returned inconsistent budget settlement")
                committed = await self._graph.aget_state(
                    {"configurable": {"thread_id": record.context.thread_id}}
                )
                saved_committed = await self._graph.checkpointer.aget_tuple(committed.config)
                if saved_committed is None:
                    raise GraphProtocolError("Selection result checkpoint unavailable")
                committed = committed._replace(values=saved_committed.checkpoint["channel_values"])
                with fencing_scope(ctx) if ctx is not None else nullcontext():
                    await reservation.confirm(committed)
                status = TaskStatus(result["task_status"])
                if status not in (
                    TaskStatus.COMPLETED,
                    TaskStatus.REJECTED,
                    TaskStatus.NEEDS_INPUT,
                    TaskStatus.FAILED,
                ):
                    raise GraphProtocolError("Graph returned a nonordinary result")
                record.task_status = status
                record.run_status = {
                    TaskStatus.NEEDS_INPUT: RunStatus.WAITING_INPUT,
                    TaskStatus.FAILED: RunStatus.FAILED,
                }.get(status, RunStatus.COMPLETED)
                record.final_answer = result.get("final_answer")
                record.sources = [
                    source.model_dump(mode="json") for source in result.get("sources", [])
                ]
                record.error = result.get("error")
                if record.execution.execution_mode in ("resume", "reconcile"):
                    self._uncertain.discard(record.context.thread_id)
                if ctx is not None and status == TaskStatus.NEEDS_INPUT:
                    await self._bind_active_override(
                        record, committed.config["configurable"]["checkpoint_id"]
                    )
                    await self._v7_suspend(record, "WAITING_INPUT", "needs_input")
                if commit_hook is not None and status in (
                    TaskStatus.COMPLETED,
                    TaskStatus.REJECTED,
                ):
                    try:
                        commit_hook.active_override_id = scope.active_override_id
                        if commit_hook.active_override_id is not None:
                            override = await self._v7.get_active_override(
                                user_id=ctx.user_id,
                                conversation_id=ctx.conversation_id,
                                thread_id=ctx.thread_id,
                                thread_generation=ctx.thread_generation,
                                task_id=record.execution.context.task_id,
                            )
                            if override and override["status"] == "PREPARED":
                                await self._bind_active_override(
                                    record, committed.config["configurable"]["checkpoint_id"]
                                )
                        await commit_hook.finalize_completion_commit(
                            result=result,
                            scope=scope,
                            status=status,
                            sources=record.sources,
                            usage_complete=record.usage_complete,
                        )
                    except Exception:
                        await self._fail_uncertain_v7(
                            record, "context_commit_pending", reconcilable=True
                        )
                        return
                await self._finalize_v7(record)
        except (StaleFencingTokenError, GenerationMismatchError, FencingError):
            lease_lost = True
            await self._fail_uncertain_v7(record, "run_interrupted")
        except asyncio.CancelledError:
            skip_failure_write = True
            await self._fail_uncertain_v7(
                record, "execution_uncertain" if ctx else "run_interrupted"
            )
        except TimeoutError:
            await self._fail_uncertain_v7(record, await failure_code("budget_exceeded"))
        except Exception as error:
            logger.error(
                "Run failed run_id=%s task_id=%s category=%s",
                record.context.run_id,
                record.execution.context.task_id,
                type(error).__name__,
            )
            await self._fail_uncertain_v7(record, await failure_code("agent_execution_failed"))
        finally:
            if (
                ctx is not None
                and record.run_status == RunStatus.FAILED
                and not lease_lost
                and not skip_failure_write
                and not getattr(record, "reconcilable_failure", False)
            ):
                try:
                    await self._v7.mark_outcome_failed(
                        ctx=ctx,
                        run_id=record.context.run_id,
                        error=record.error,
                        model_call_usage=asdict(scope.model_usage()),
                        run_usage=asdict(scope.run_usage()),
                        usage_complete=record.usage_complete,
                    )
                    if getattr(scope, "active_override_id", None) is not None:
                        intent = await self._v7.repo.get_active_intent(
                            ctx.user_id, ctx.conversation_id, ctx.thread_generation
                        )
                        if intent is None:
                            await self._v7.discard_override(
                                ctx=ctx,
                                override_id=scope.active_override_id,
                                task_id=record.execution.context.task_id,
                            )
                except (
                    StaleFencingTokenError,
                    GenerationMismatchError,
                    CasConflictError,
                    psycopg.Error,
                    PoolClosed,
                    PoolTimeout,
                    OSError,
                ):
                    self._uncertain.add(record.context.thread_id)
            if (
                self._context_manager
                and self._v7 is None
                and record.execution.execution_mode == "normal"
                and record.execution.allow_context_receipt
            ):
                try:
                    await self._confirm_context(
                        record.context.thread_id,
                        record.context.user_id,
                        record.context.conversation_id,
                    )
                except Exception as error:
                    logger.warning("Context receipt pending category=%s", type(error).__name__)
            if (
                self._maintenance
                and not self._stopping
                and record.ended_at is not None
                and record.task_status in (TaskStatus.COMPLETED, TaskStatus.REJECTED)
                and record.context.thread_id not in self._uncertain
            ):
                try:
                    with fencing_scope(ctx) if ctx is not None else nullcontext():
                        work = await self._maintenance.register(record)
                except Exception as error:
                    logger.warning(
                        "Context maintenance registration failed category=%s", type(error).__name__
                    )
            if ctx is not None:
                cleanup = asyncio.create_task(self._cleanup_v7_lease(record, token))
                try:
                    await asyncio.shield(cleanup)
                except asyncio.CancelledError:
                    cleanup.add_done_callback(self._log_cleanup_failure)
                    raise
            else:
                self._release(record.context.thread_id, token)
            if work is not None:
                self._maintenance.schedule(*work)

    async def _finalize_approval_pause(self, record, interrupts):
        """Publish waiting only after reading and binding the real child interrupt."""
        from app.workflows.approvals import InterruptBindingRequest

        if (
            self._approval_service is None
            or len(interrupts) != 1
            or not record.execution.scope.finished
        ):
            await self._fail_uncertain_v7(record, "pause_binding_unavailable")
            return
        interrupt = interrupts[0]
        payload = interrupt.value
        try:
            if not isinstance(payload, dict) or payload.get("kind") != "refund_approval":
                raise ValueError("Unexpected interrupt")
            approval_id = payload["approval_id"]
            approval, application = await self._approval_service.get_application(approval_id)
            subject = approval["subject_snapshot"]
            if (
                subject["thread_id"] != record.context.thread_id
                or subject["user_id"] != record.context.user_id
                or subject["conversation_id"] != record.context.conversation_id
                or subject["task_id"] != record.execution.context.task_id
            ):
                raise ValueError("Interrupt association mismatch")
            inspected = await self._inspect_refund_checkpoint(approval, application)
            if inspected.kind != "pending" or inspected.interrupt_id != interrupt.id:
                raise ValueError("Interrupt checkpoint mismatch")
            reservation = record.execution.scope.selection_reservation
            if (
                reservation is not None
                and reservation.value is not None
                and reservation.value["inflight"]
            ):
                child_saved = await self._graph.checkpointer.aget_tuple(inspected.child.config)
                root_saved = await self._graph.aget_state(
                    {"configurable": {"thread_id": record.context.thread_id}}
                )
                if child_saved is None:
                    raise ValueError("Approval child checkpoint unavailable")
                ctx = record.fencing_context
                with fencing_scope(ctx) if ctx is not None else nullcontext():
                    await reservation.confirm_pause(
                        child_saved.checkpoint["channel_values"],
                        root_checkpoint_id=root_saved.config["configurable"]["checkpoint_id"],
                    )
            if not inspected.bound:
                with (
                    fencing_scope(record.fencing_context)
                    if record.fencing_context is not None
                    else nullcontext()
                ):
                    await self._approval_service.bind_interrupt(
                        approval_id,
                        InterruptBindingRequest(
                            inspected.interrupt_id,
                            inspected.checkpoint_ns,
                            inspected.checkpoint_id,
                            approval["subject_digest"],
                            approval["decision"],
                        ),
                    )
        except Exception as error:
            logger.warning("Approval pause binding failed category=%s", type(error).__name__)
            await self._fail_uncertain_v7(record, "pause_binding_unavailable")
            return
        if record.fencing_context is not None:
            await self._bind_active_override(record)
            await self._v7_suspend(record, "WAITING_APPROVAL", "waiting_approval")
        record.task_status = TaskStatus.WAITING_APPROVAL
        record.run_status = RunStatus.WAITING_APPROVAL
        self._publish(
            record,
            "workflow_paused",
            {
                "application_id": subject["application_id"],
                "approval_id": approval_id,
                "reason": "waiting_approval",
            },
        )
        await self._finalize_v7(record)

    async def _fail_uncertain_v7(self, record, code, *, reconcilable=False):
        if self._v7 is None:
            self._fail_uncertain(record, code)
            return
        if record.ended_at is not None:
            return
        self._uncertain.add(record.context.thread_id)
        record.execution.scope.abort_active_period()
        record.usage_complete = False
        record.task_status = TaskStatus.FAILED
        record.run_status = RunStatus.FAILED
        record.final_answer = None
        record.sources = []
        record.error = {"code": code, "message": "Execution requires reconciliation."}
        record.reconcilable_failure = reconcilable
        await self._finalize_v7(record)

    async def _finalize_v7(self, record):
        if self._v7 is None:
            self._finalize(record)
            return
        if record.ended_at is not None:
            return
        ctx = record.fencing_context
        if ctx is not None:
            try:
                await self._v7.repo.update_sse_publish_status(
                    user_id=record.context.user_id,
                    conversation_id=record.context.conversation_id,
                    triplet=ctx.triplet,
                    run_id=record.context.run_id,
                    target_status="UNKNOWN",
                    owner_instance_id=ctx.owner_instance_id,
                )
            except Exception:
                record.ended_at = datetime.now(UTC)
                record.finished_at = time.monotonic()
                self._prune()
                return
            record.sse_publish_status = "UNKNOWN"
        record.ended_at = datetime.now(UTC)
        record.finished_at = time.monotonic()
        self._publish(
            record, "status", {"run_status": record.run_status, "task_status": record.task_status}
        )
        if record.final_answer:
            self._publish(
                record, "token", {"content": record.final_answer, "sources": record.sources}
            )
        markers = (
            {"context_commit_status": "PENDING", "reconcilable": True}
            if record.reconcilable_failure
            else {}
        )
        results = []
        if record.error:
            results.append(
                self._publish(
                    record,
                    "error",
                    {**record.error, "usage_complete": record.usage_complete, **markers},
                )
            )
        results.append(
            self._publish(
                record,
                "done",
                {"run_status": record.run_status, "task_status": record.task_status, **markers},
            )
        )
        sub = record.subscription
        final_status = (
            "ENQUEUED"
            if results and all(results) and sub is not None and not sub.closed and not sub.slow
            else "INCOMPLETE"
        )
        if ctx is not None:
            try:
                await self._v7.repo.update_sse_publish_status(
                    user_id=record.context.user_id,
                    conversation_id=record.context.conversation_id,
                    triplet=ctx.triplet,
                    run_id=record.context.run_id,
                    target_status=final_status,
                    owner_instance_id=ctx.owner_instance_id,
                )
                record.sse_publish_status = final_status
            except Exception:
                pass
        self._prune()

    def _fail_uncertain(self, record, code):
        if record.ended_at is not None:
            return
        self._uncertain.add(record.context.thread_id)
        record.execution.scope.abort_active_period()
        record.usage_complete = False
        record.task_status = TaskStatus.FAILED
        record.run_status = RunStatus.FAILED
        record.final_answer = None
        record.sources = []
        record.error = {"code": code, "message": "Execution requires reconciliation."}
        self._finalize(record)

    def _finalize(self, record):
        if record.ended_at is not None:
            return
        record.ended_at = datetime.now(UTC)
        record.finished_at = time.monotonic()
        self._publish(
            record, "status", {"run_status": record.run_status, "task_status": record.task_status}
        )
        if record.final_answer:
            self._publish(
                record, "token", {"content": record.final_answer, "sources": record.sources}
            )
        if record.error:
            self._publish(
                record, "error", {**record.error, "usage_complete": record.usage_complete}
            )
        self._publish(
            record, "done", {"run_status": record.run_status, "task_status": record.task_status}
        )
        self._prune()

    async def _cleanup_v7_lease(self, record, token):
        if record.lease_released:
            return
        record.lease_released = True
        try:
            try:
                await self._v7.stop_lease_heartbeat(record.lease_heartbeat)
            finally:
                await self._v7.release_lease_safely(record.fencing_context)
        finally:
            self._release(record.context.thread_id, token)

    @staticmethod
    def _log_cleanup_failure(task):
        if not task.cancelled() and task.exception() is not None:
            logger.error("Lease cleanup failed category=%s", type(task.exception()).__name__)

    def _task_done(self, record, token, task):
        if task.cancelled() and record.ended_at is None:
            if self._v7 is not None:

                async def finalize_and_cleanup():
                    try:
                        await self._fail_uncertain_v7(record, "run_interrupted")
                    finally:
                        await self._cleanup_v7_lease(record, token)

                cleanup = asyncio.create_task(finalize_and_cleanup())
                cleanup.add_done_callback(self._log_cleanup_failure)
                return
            self._fail_uncertain(record, "run_interrupted")
        if self._v7 is not None and record.fencing_context is not None:
            if not record.lease_released:
                cleanup = asyncio.create_task(self._cleanup_v7_lease(record, token))
                cleanup.add_done_callback(self._log_cleanup_failure)
        else:
            self._release(record.context.thread_id, token)
        if not task.cancelled() and task.exception() is not None:
            logger.error("Run cleanup failure category=%s", type(task.exception()).__name__)

    def _release(self, thread, token):
        if self._claims.get(thread) is token:
            del self._claims[thread]

    def _handle(self, record, subscription):
        task_id = record.execution.context.task_id
        return RunHandle(record.context.run_id, task_id, task_id, subscription)

    def _event(self, record, kind, data):
        record.sequence += 1
        return RuntimeEvent(
            kind, record.context.run_id, record.execution.context.task_id, record.sequence, data
        )

    def _publish(self, record, kind, data):
        event = self._event(record, kind, data)
        if record.subscription is None:
            return False
        return bool(record.subscription.publish(event))

    def _progress(self, record, code):
        if code in ("routing",):
            self._publish(
                record,
                "status",
                {"code": code, "run_status": record.run_status, "task_status": record.task_status},
            )

    def _attach(self, record, owner):
        if record.subscription is not None:
            raise RuntimeRequestError(
                "subscription_exists", status_url=f"/agent/runs/{record.context.run_id}/status"
            )

        def detach(subscription_id):
            if (
                record.subscription is not None
                and record.subscription.subscription_id == subscription_id
            ):
                if record.subscription.slow:
                    logger.warning(
                        "Subscription closed code=subscriber_slow run_id=%s task_id=%s",
                        record.context.run_id,
                        record.execution.context.task_id,
                    )
                record.subscription = None

        subscription = EventSubscription(self._queue_capacity, detach)
        record.subscription = subscription
        owner.adopt(subscription)
        view = self._view(record)
        payload = asdict(view)
        payload["started_at"] = view.started_at.isoformat()
        payload["ended_at"] = view.ended_at.isoformat() if view.ended_at else None
        subscription.publish(
            self._event(
                record,
                "status",
                {
                    "snapshot": True,
                    "view": payload,
                    "run_status": record.run_status,
                    "task_status": record.task_status,
                },
            )
        )
        if record.ended_at is not None:
            subscription.publish(
                self._event(
                    record,
                    "done",
                    {"run_status": record.run_status, "task_status": record.task_status},
                )
            )
        return subscription

    def _view(self, record):
        task_id = record.execution.context.task_id
        return RunView(
            record.context.run_id,
            task_id,
            task_id,
            record.run_status,
            record.task_status,
            record.final_answer,
            deepcopy(record.sources),
            deepcopy(record.error),
            record.execution.scope.model_usage(),
            record.execution.scope.run_usage(),
            record.usage_complete,
            record.started_at,
            record.ended_at,
        )

    def _find(self, *, user_id, conversation_id, run_id):
        self._prune()
        record = self._records.get(run_id)
        if record is None or (record.context.user_id, record.context.conversation_id) != (
            user_id,
            conversation_id,
        ):
            raise RuntimeRequestError("run_not_found")
        return record

    async def get_run(self, *, user_id, conversation_id, run_id) -> RunView:
        if self._v7 is not None:
            record = self._records.get(run_id)
            if record is not None:
                if (record.context.user_id, record.context.conversation_id) != (
                    user_id,
                    conversation_id,
                ):
                    raise RuntimeRequestError("run_not_found")
                if (
                    record.task is not None
                    and not record.task.done()
                    and record.ended_at is None
                    and record.context.thread_id not in self._uncertain
                    and not record.bypass_memory_cache
                ):
                    return self._view(record)
            try:
                view = await self._v7.query_run_view(
                    user_id=user_id, conversation_id=conversation_id, run_id=run_id
                )
            except (psycopg.Error, PoolClosed, PoolTimeout):
                raise RuntimeRequestError("state_unavailable") from None
            if view is None:
                raise RuntimeRequestError("run_not_found")
            return view
        return self._view(
            self._find(user_id=user_id, conversation_id=conversation_id, run_id=run_id)
        )

    async def subscribe(
        self, *, user_id, conversation_id, run_id, subscription_owner: SubscriptionOwner
    ) -> EventSubscription:
        if self._v7 is not None:
            record = self._records.get(run_id)
            if record is None or (record.context.user_id, record.context.conversation_id) != (
                user_id,
                conversation_id,
            ):
                try:
                    outcome = await self._v7.get_run_outcome(
                        user_id=user_id, conversation_id=conversation_id, run_id=run_id
                    )
                except (psycopg.Error, PoolClosed, PoolTimeout):
                    raise RuntimeRequestError("state_unavailable") from None
                if outcome is None:
                    raise RuntimeRequestError("run_not_found")
                raise RuntimeRequestError(
                    "subscription_unavailable", status_url=f"/agent/runs/{run_id}/status"
                )
            if (
                record.ended_at is not None
                or record.reconcilable_failure
                or record.context.thread_id in self._uncertain
            ):
                raise RuntimeRequestError(
                    "subscription_unavailable", status_url=f"/agent/runs/{run_id}/status"
                )
            return self._attach(record, subscription_owner)
        return self._attach(
            self._find(user_id=user_id, conversation_id=conversation_id, run_id=run_id),
            subscription_owner,
        )

    async def get_state(self, *, user_id, conversation_id, thread_id) -> TaskView | None:
        for record in self._records.values():
            if record.context.thread_id == thread_id and record.run_status is RunStatus.RUNNING:
                if (record.context.user_id, record.context.conversation_id) != (
                    user_id,
                    conversation_id,
                ):
                    raise RuntimeRequestError("run_not_found")
                view = self._view(record)
                return TaskView(
                    view.task_id,
                    view.workflow_id,
                    view.task_status,
                    view.run_id,
                    view.model_call_usage,
                    view.run_usage,
                )
        saved = await self._load_state(
            user_id=user_id, conversation_id=conversation_id, thread_id=thread_id
        )
        if saved is None:
            return None
        return TaskView(
            saved["task_id"],
            saved["workflow_id"],
            TaskStatus(saved["task_status"]),
            saved["run_id"],
            ModelCallUsage(**saved["model_call_usage"]),
            RunUsage(**saved["run_usage"]),
            "execution_uncertain" if thread_id in self._uncertain else None,
        )

    async def _query_checkpoint(self, *, user_id, conversation_id, thread_id):
        if self._graph is None:
            raise AgentNotReadyError()
        try:
            snapshot = await self._graph.aget_state(
                {"configurable": {"thread_id": thread_id}}, subgraphs=True
            )
        except Exception as error:
            logger.warning("State read failed category=%s", type(error).__name__)
            raise RuntimeRequestError("state_unavailable") from None
        values = snapshot.values
        if values:
            try:
                trusted = ExecutionContext(
                    **{key: values[key] for key in ExecutionContext.model_fields}
                )
            except (KeyError, TypeError, ValueError, ValidationError):
                raise RuntimeRequestError("state_unavailable") from None
            if (trusted.user_id, trusted.conversation_id) != (user_id, conversation_id):
                raise RuntimeRequestError("run_not_found")
        return snapshot

    async def current_task(self, *, user_id, conversation_id, thread_id):
        snapshot = await self._query_checkpoint(
            user_id=user_id, conversation_id=conversation_id, thread_id=thread_id
        )
        values = snapshot.values
        active = next(
            (
                record
                for record in self._records.values()
                if record.context.thread_id == thread_id and record.run_status is RunStatus.RUNNING
            ),
            None,
        )
        if active and (active.context.user_id, active.context.conversation_id) != (
            user_id,
            conversation_id,
        ):
            raise RuntimeRequestError("run_not_found")
        if active:
            # Admission owns the new Task before its first checkpoint replaces
            # the previous Task on this thread. Never mix those identities.
            return {
                "task_id": active.execution.context.task_id,
                "workflow_id": active.execution.context.workflow_id,
                "task_status": active.task_status,
                "run_id": active.context.run_id,
                "refund": None,
                "blocking_reason": None,
            }
        if not values:
            return None
        status = values.get("task_status")
        refund = None
        blocking_reason = None
        if not active and snapshot.next:
            status = "paused"
            blocking_reason = "execution_uncertain"
            child = next(
                (task.state for task in snapshot.tasks if isinstance(task.state, StateSnapshot)),
                None,
            )
            if child is None and len(snapshot.tasks) == 1:
                child_config = snapshot.tasks[0].state
                if isinstance(child_config, dict):
                    try:
                        child = await self._graph.aget_state(child_config, subgraphs=True)
                    except Exception as error:
                        logger.warning("State read failed category=%s", type(error).__name__)
                        raise RuntimeRequestError("state_unavailable") from None
            if child and child.interrupts and self._approval_service:
                import psycopg
                from psycopg_pool import PoolClosed, PoolTimeout

                from app.workflows.approvals import ApprovalError

                try:
                    approval, application = await self._approval_service.get_application(
                        child.values["approval_id"]
                    )
                    classified = await self._inspect_refund_checkpoint(approval, application)
                    if classified.kind == "pending" and classified.bound:
                        status = "waiting_approval"
                        blocking_reason = None
                        subject = approval["subject_snapshot"]
                        refund = {
                            "application_id": subject["application_id"],
                            "operation_id": subject["operation_id"],
                            "approval_id": str(approval["approval_id"]),
                            "amount": subject["amount"],
                            "currency": subject["currency"],
                            "approval_decision": approval["decision"],
                        }
                    else:
                        blocking_reason = "execution_uncertain"
                except (ApprovalError, KeyError):
                    blocking_reason = "execution_uncertain"
                except (psycopg.Error, PoolClosed, PoolTimeout):
                    raise RuntimeRequestError("state_unavailable") from None
        elif not active and status == "running":
            status = "paused"
            blocking_reason = "execution_uncertain"
        elif not active and values.get("specialist_result"):
            try:
                result = SpecialistResult.model_validate(values["specialist_result"])
            except ValidationError:
                raise RuntimeRequestError("state_unavailable") from None
            if result.agent_type.value == "refund":
                refund = {
                    "application_id": None,
                    "operation_id": result.operation_id,
                    "approval_id": result.approval_id,
                    "summary": result.summary,
                }
        try:
            status = TaskStatus(status)
        except (TypeError, ValueError):
            raise RuntimeRequestError("state_unavailable") from None
        return {
            "task_id": values.get("task_id"),
            "workflow_id": values.get("workflow_id"),
            "task_status": status,
            "run_id": active.context.run_id if active else None,
            "refund": refund,
            "blocking_reason": blocking_reason,
        }

    async def refund_status(self, *, user_id, conversation_id, thread_id, application_id):
        import psycopg
        from psycopg_pool import PoolClosed, PoolTimeout

        from app.domain.refunds import RefundRejected

        if self._refund_service is None:
            raise AgentNotReadyError()
        try:
            result = await self._refund_service.get_application_status(
                user_id=user_id, conversation_id=conversation_id, application_id=application_id
            )
        except (psycopg.Error, PoolClosed, PoolTimeout):
            raise RuntimeRequestError("state_unavailable") from None
        except RefundRejected:
            raise RuntimeRequestError("execution_uncertain") from None
        if not result or result.get("thread_id") != thread_id:
            raise RuntimeRequestError("run_not_found")
        return {key: value for key, value in result.items() if key != "thread_id"}

    def _prune(self):
        now = time.monotonic()
        terminal = sorted(
            (record for record in self._records.values() if record.finished_at is not None),
            key=lambda record: record.finished_at,
        )
        excess = max(0, len(terminal) - self._retained)
        for index, record in enumerate(terminal):
            if index >= excess and now - record.finished_at < self._ttl:
                continue
            if record.subscription is not None:
                record.subscription.close()
            self._records.pop(record.context.run_id, None)
            if record.request_id is not None:
                self._requests.pop(
                    (record.context.user_id, record.context.conversation_id, record.request_id),
                    None,
                )

    async def shutdown(self) -> None:
        self._stopping = True
        if self._maintenance is not None:
            await self._maintenance.shutdown()
        tasks = [
            record.task
            for record in self._records.values()
            if record.task is not None and not record.task.done()
        ]
        if tasks:
            _, pending = await asyncio.wait(tasks, timeout=self._grace)
            for task in pending:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        for record in self._records.values():
            if record.subscription is not None:
                record.subscription.close()
