"""Ordinary in-graph task/budget settlement. Future interrupts bypass this exit."""

from dataclasses import asdict

from langgraph.runtime import Runtime

from app.graph.contracts import ExecutionContext, GraphProtocolError
from app.graph.state import AgentState
from app.runtime.context import RunExecutionContext
from app.runtime.models import TaskStatus


async def run_finish_node(state: AgentState, runtime: Runtime[RunExecutionContext]):
    trusted = runtime.context.context
    actual = ExecutionContext(**{field: state[field] for field in ExecutionContext.model_fields})
    if actual != trusted:
        raise GraphProtocolError("Run finish association mismatch")
    status = TaskStatus(state["task_status"])
    if (status is TaskStatus.FAILED) != (state.get("error") is not None):
        raise GraphProtocolError("Only failed tasks must carry an error")
    if status in (TaskStatus.RUNNING, TaskStatus.WAITING_APPROVAL, TaskStatus.PAUSED):
        raise GraphProtocolError(
            "Ordinary run finish requires an ordinary terminal/waiting-input result"
        )
    pending = state.get("pending_task") if status is TaskStatus.NEEDS_INPUT else None
    if status is TaskStatus.NEEDS_INPUT:
        if pending is None:
            raise GraphProtocolError("Input waiting requires pending task")
        pending = pending.model_copy(update={"task_message_ids": list(state["task_message_ids"])})
    metadata = dict(state.get("public_message_metadata", {}))
    for message_id, item in metadata.items():
        if item["task_id"] == trusted.task_id:
            metadata[message_id] = {**item, "task_status": status.value}
    scope = runtime.context.scope
    node_output = {
        "public_message_metadata": metadata,
        "task_status": status,
        "pending_task": pending,
        "model_call_usage": asdict(scope.model_usage()),
        "run_usage": asdict(scope.finish_active_period()),
        "context_view": scope.context_view,
        "selector_receipts": scope.selector_receipts,
        "context_history": (
            scope.context_history_override
            if scope.context_history_override is not None
            else state.get("context_history", [])
        ),
    }
    if getattr(scope, "active_override_id", None) is not None:
        node_output["active_override_id"] = scope.active_override_id
    if runtime.context.v7_commit_hook is not None and status in (
        TaskStatus.COMPLETED, TaskStatus.REJECTED
    ):
        await runtime.context.v7_commit_hook.prepare_completion_commit(
            state, node_output, sorted(node_output.items()), status
        )
    return node_output
