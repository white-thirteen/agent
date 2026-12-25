"""Observation describes the input without promoting or exposing history."""

import asyncio
import json
from types import SimpleNamespace

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

from app.agents.types import AgentType
from app.context.profiles import TrustedContext
from app.runtime.context import RunExecutionContext, resolve_context_observation
from app.runtime.model_gateway import (
    ModelCallContext,
    ModelCallLimits,
    ModelCallUsage,
    ModelGateway,
    UsageReport,
)
from app.runtime.models import RunLimits, RunUsage
from app.runtime.run_scope import RunScope


def build(history=(), *, node="supervisor.route", **kwargs):
    gateway = ModelGateway(object(), ModelCallLimits(3, 10, 0))
    context = ModelCallContext(
        "run", "task", AgentType.SUPERVISOR, history=history, node_id=node, **kwargs
    )
    return asyncio.run(
        gateway._build_input(
            [SystemMessage(content="private prompt"), HumanMessage(content="private question")],
            context=context,
            model_usage=ModelCallUsage(),
        )
    )


def test_frontier_vectors_growth_and_epoch_rendering():
    first = (
        (
            HumanMessage(id="u:1", content="退款需要审批吗？"),
            AIMessage(id="a:1", content="需要人工审批。"),
        ),
    )
    second = first + ((HumanMessage(id="u:2", content="next"), AIMessage(id="a:2", content="yes")),)
    _, empty = build(context_epoch=0)
    _, base = build(first, context_epoch=0)
    _, grown = build(second, context_epoch=0)
    assert (
        empty["history_frontier_hash"]
        == "b2f65600bfe8bc8ab151212cac1ecc60c3fe7f5473edbb8ee2b3ea3318db10db"
    )
    assert (
        base["history_frontier_hash"]
        == "137a438fe1d9cb4e93ac28b9cb9f033f0fa39702d259d2bbf310a8232222f75c"
    )
    assert (
        len(
            {
                empty["history_frontier_hash"],
                base["history_frontier_hash"],
                grown["history_frontier_hash"],
            }
        )
        == 3
    )
    assert base["static_prefix_hash"] == grown["static_prefix_hash"]
    assert base["static_binding_hash"] == grown["static_binding_hash"]
    assert base["input_hash"] != grown["input_hash"]
    summary = ((HumanMessage(id="summary:sum-001", content="用户咨询了模拟退款审批流程。"),),)
    messages, view = build(
        summary,
        context_epoch=1,
        context_ref={"revision": 1, "summary_id": "sum-001", "secret": "hidden"},
    )
    assert (
        view["history_frontier_hash"]
        == "05b4457f63ce0d39d6224b2c70166ed84d5c779e7f61333477ef52bb80fdfca2"
    )
    assert view["context_ref"] == {"revision": 1, "summary_id": "sum-001"}
    assert view["context_epoch"] == 1 and view["adoption_status"] == "adopted"
    assert view["has_epoch_summary"] and view["epoch_summary_id"] == "sum-001"
    assert view["context_boundary"]["history_interaction_count"] == 0
    assert json.loads(messages[1].content)["type"] == "untrusted_epoch_summary"
    legacy, _ = build(summary)
    assert legacy[1] == summary[0][0]


def test_history_scope_and_non_frontier_history():
    history = ((HumanMessage(id="u", content="hello"), AIMessage(id="a", content="world")),)
    _, selection = build(history, node="knowledge.select_tool", context_epoch=0)
    assert selection["history_frontier_hash"] is None
    for node in ("knowledge.assess_evidence", "knowledge.draft_answer", "supervisor.route"):
        _, view = build(
            history, node=node, context_epoch=0, trusted_context=TrustedContext(user_id="test")
        )
        for key in (
            "history_frontier_hash",
            "static_prefix_hash",
            "static_binding_hash",
            "user_context_hash",
            "input_hash",
        ):
            assert len(view[key]) == 64
    _, legacy = build(((HumanMessage(content="incomplete"),),))
    assert legacy["history_frontier_hash"] is None


def test_compaction_from_epoch_zero():
    override = {"id": None}

    async def compact(_context):
        override["id"] = "override-1"
        return ((HumanMessage(id="summary:compact", content="summary"),),)

    gateway = ModelGateway(
        object(), ModelCallLimits(3, 10, 0), context_window=200, output_reserve=30
    )
    ctx = ModelCallContext(
        "run",
        "task",
        AgentType.SUPERVISOR,
        context_epoch=0,
        history=((HumanMessage(id="u", content="long " * 2000), AIMessage(id="a", content="ok")),),
        on_compact=compact,
        current_usage=ModelCallUsage,
        current_override_id=lambda: override["id"],
    )
    messages, view = asyncio.run(
        gateway._build_input(
            [SystemMessage(content="sys"), HumanMessage(content="question")],
            context=ctx,
            model_usage=ModelCallUsage(),
        )
    )
    assert (
        view["adoption_status"] == "override_active" and view["active_override_id"] == "override-1"
    )
    assert json.loads(messages[1].content)["epoch_id"] == 1


def test_adoption_resolution_prefers_plan_and_is_committed_at_barrier():
    scope = SimpleNamespace(context_history_override=None, adoption_committed=False)
    execution = RunExecutionContext(
        None,
        "thread",
        frozenset(),
        scope,
        context_adoption={"revision": 2, "summary_id": "new"},
        context_epoch=1,
    )
    planned = resolve_context_observation(
        execution, state_context_ref={"revision": 1, "summary_id": "old"}
    )
    assert planned["adoption_status"] == "planned" and planned["context_epoch"] == 2
    scope.adoption_committed = True
    assert resolve_context_observation(execution)["adoption_status"] == "adopted"


async def test_langsmith_metadata_and_scope_usage(monkeypatch):
    import langsmith.run_helpers

    from app.runtime.model_gateway import _safe_langsmith_context_metadata

    scope = RunScope(limits=RunLimits(30, 5), model_usage=ModelCallUsage(), run_usage=RunUsage())
    tree = SimpleNamespace(metadata={})
    monkeypatch.setattr(langsmith.run_helpers, "get_current_run_tree", lambda: tree)

    class Model:
        async def ainvoke(self, messages):
            return AIMessage(content="ok")

    gateway = ModelGateway(Model(), ModelCallLimits(3, 10, 0))
    context = ModelCallContext(
        "run",
        "task",
        AgentType.SUPERVISOR,
        node_id="supervisor.route",
        context_epoch=1,
        context_ref={"revision": 1, "summary_id": "sum", "password": "db-password"},
        history=((HumanMessage(id="summary:sum", content="sensitive summary"),),),
        on_context_view=scope.record_context_view,
        on_context_usage=scope.record_context_usage,
    )
    for _ in range(2):
        await gateway.invoke(
            [SystemMessage(content="secret system prompt"), HumanMessage(content="private PII")],
            context=context,
            model_usage=ModelCallUsage(),
        )
    assert len(scope.context_views) == 2
    assert all("provider_usage" in view for view in scope.context_views)
    assert tree.metadata["history_frontier_hash"] == scope.context_view["history_frontier_hash"]
    assert set(tree.metadata) == {
        "node_id",
        "node_profile_version",
        "history_scope",
        "static_prefix_hash",
        "static_binding_hash",
        "user_context_hash",
        "input_hash",
        "history_frontier_hash",
        "history_frontier_version",
        "context_epoch",
        "context_ref",
        "adoption_status",
        "active_override_id",
        "has_epoch_summary",
        "epoch_summary_id",
        "history_interaction_count",
        "history_message_count",
        "context_boundary",
        "input_tokens",
        "count_status",
        "count_method",
    }
    text = json.dumps(tree.metadata)
    for secret in (
        "secret system prompt",
        "private PII",
        "sensitive summary",
        "db-password",
        "prompt_cache_key",
        "cache_control",
    ):
        assert secret not in text
    assert _safe_langsmith_context_metadata(
        {
            "context_boundary": {"total_messages": 2, "secret": "PII"},
            "context_ref": {"revision": 1, "summary_id": "sum", "secret": "PII"},
        }
    ) == {
        "context_ref": {"revision": 1, "summary_id": "sum"},
        "context_boundary": {"total_messages": 2},
    }
    assert UsageReport(None, None, None, "unknown").status == "unknown"


async def test_real_langsmith_local_trace():
    from langsmith import trace, tracing_context

    class Model:
        async def ainvoke(self, messages):
            return AIMessage(content="ok")

    gateway = ModelGateway(Model(), ModelCallLimits(3, 10, 0))
    with tracing_context(enabled="local"), trace("local-test") as tree:
        await gateway.invoke(
            [SystemMessage(content="secret prompt"), HumanMessage(content="secret input")],
            context=ModelCallContext(
                "run", "task", AgentType.SUPERVISOR, node_id="supervisor.route"
            ),
            model_usage=ModelCallUsage(),
        )
        assert len(tree.metadata["history_frontier_hash"]) == 64
        assert "secret" not in json.dumps(tree.metadata)
