"""Barrier between adoption checkpoint and downstream graph work."""

from langgraph.runtime import Runtime

from app.graph.state import AgentState
from app.runtime.context import RunExecutionContext


async def confirm_adoption_node(state: AgentState, runtime: Runtime[RunExecutionContext]):
    if runtime.context.v7_commit_hook is None or runtime.context.context_adoption is None:
        return {}
    await runtime.context.v7_commit_hook.confirm_adoption(state, runtime)
    runtime.context.scope.adoption_committed = True
    return {}
