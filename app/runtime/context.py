"""Trusted preparation contracts, separate from stage 02 Task execution contexts."""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal
from uuid import UUID

if TYPE_CHECKING:
    from app.graph.contracts import ExecutionContext
    from app.runtime.run_scope import RunScope


@dataclass(frozen=True, slots=True)
class DemoIdentity:
    user_id: str
    permission_scopes: frozenset[str]


@dataclass(frozen=True, slots=True)
class DemoContext:
    user_id: str
    conversation_id: str
    thread_id: str
    run_id: str  # Candidate only. Runtime admission in 02 makes a Run effective.
    message: str
    permission_scopes: frozenset[str]


@dataclass(frozen=True, slots=True)
class SubmitOptions:
    input_mode: Literal["auto", "new_task"] = "auto"
    request_id: UUID | None = None


@dataclass(frozen=True, slots=True)
class RefundRecoveryContext:
    """This Run's trusted reconciliation result; never a client or checkpoint input."""

    thread_id: str
    task_id: str
    workflow_id: str
    application_id: str
    approval_id: str
    operation_id: str
    call_id: str
    expected_call_digest: str
    source_checkpoint_ns: str
    source_checkpoint_id: str
    prior_attempt_id: str | None
    disposition: Literal["succeeded", "not_executed", "unknown"]
    committed_result: dict | None
    allow_model: bool = True


@dataclass(frozen=True, slots=True)
class RunExecutionContext:
    """Live context propagated through LangGraph's non-checkpoint context channel."""

    context: "ExecutionContext"
    thread_id: str
    permission_scopes: frozenset[str]
    scope: "RunScope"
    execution_mode: Literal["normal", "resume", "reconcile"] = "normal"
    refund_recovery: RefundRecoveryContext | None = None
    context_adoption: dict | None = None
    stale_context_revision: int | None = None
    allow_context_receipt: bool = False
    context_compactor: object | None = None
    fencing_context: object | None = None
    v7_commit_hook: object | None = None
    active_override_id: str | None = None
    context_ref: dict[str, object] | None = None
    context_epoch: int | None = None

    def __post_init__(self):
        if self.refund_recovery is not None and self.execution_mode != "reconcile":
            raise ValueError("Refund reconciliation requires reconcile mode")


def sanitize_context_ref(ref: Mapping[str, object] | None) -> dict[str, object] | None:
    """Keep only the public revision and summary identifier."""
    if not isinstance(ref, Mapping):
        return None
    if not isinstance(ref.get("summary_id"), str) or isinstance(ref.get("revision"), bool):
        return None
    try:
        revision, summary_id = int(ref["revision"]), str(ref["summary_id"])
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
    if revision < 1 or not summary_id or ref["summary_id"] is None:
        return None
    return {"revision": revision, "summary_id": summary_id}


def resolve_context_observation(execution: RunExecutionContext, *, state_context_ref=None):
    """Resolve run-local adoption and override information for model observation."""
    ref = sanitize_context_ref(
        execution.context_adoption
        if execution.context_adoption is not None
        else state_context_ref
        if state_context_ref is not None
        else execution.context_ref
    )
    override_id = (
        getattr(execution.scope, "active_override_id", None) or execution.active_override_id
    )
    has_override = execution.scope.context_history_override is not None or override_id is not None
    if has_override:
        status = "override_active"
    elif execution.context_adoption is not None:
        status = "adopted" if getattr(execution.scope, "adoption_committed", False) else "planned"
    else:
        status = "adopted" if ref is not None else "none"
    epoch = (
        (ref["revision"] if ref else execution.context_epoch)
        if execution.context_epoch is not None
        else None
    )
    return {
        "context_epoch": epoch,
        "context_ref": ref,
        "adoption_status": status,
        "active_override_id": override_id,
        "current_override_id": lambda: (
            getattr(execution.scope, "active_override_id", None) or execution.active_override_id
        ),
    }
