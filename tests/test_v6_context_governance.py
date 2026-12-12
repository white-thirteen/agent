"""V6 Context & State Governance tests: result_ref binding, ContextBuilder, and recovery."""

import json
from copy import deepcopy
from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from test_knowledge_graph import ANSWER, invoke

from app.agents.types import AgentType
from app.graph.contracts import GraphProtocolError
from app.graph.specialists.knowledge.context_builder import KnowledgeContextBuilder
from app.knowledge.models import canonical
from app.runtime.model_gateway import (
    ModelCallContext,
    ModelCallLimits,
    ModelCallUsage,
    ModelGateway,
)


async def test_v6_tool_result_split_ref_binding_and_no_duplicate_model_injection():
    state, retriever, provider, live, graph = await invoke()
    assert state["result"].approved_answer == ANSWER

    # 1. retrieval_observation is authoritative and holds complete evidence + content.
    obs = state["retrieval_observation"]
    assert len(obs["evidence"]) == 1
    assert "普通聊天不得代替批准" in obs["evidence"][0]["content"]

    # 2. RAG ToolMessage is a compact receipt paired with AIMessage.tool_calls and bound ref.
    ai_msgs = [m for m in state["messages"] if isinstance(m, AIMessage) and m.tool_calls]
    tool_msgs = [m for m in state["messages"] if isinstance(m, ToolMessage)]
    assert len(ai_msgs) == 1 and len(tool_msgs) == 1
    assert ai_msgs[0].tool_calls[0]["id"] == tool_msgs[0].tool_call_id == "search-1"
    receipt = json.loads(tool_msgs[0].content)
    search_rec = state["call_records"]["search-1"]
    expected_ref = {
        "state_field": "retrieval_observation",
        "call_id": "search-1",
        "execution_id": search_rec["result"]["execution_id"],
    }
    assert receipt["data"]["result_ref"] == expected_ref
    assert receipt["data"]["evidence_count"] == 1
    assert "普通聊天不得代替批准" not in tool_msgs[0].content

    # 3. call_records binds call_id + execution_id to retrieval_observation_ref.
    assert search_rec["result_ref"] == expected_ref
    assert search_rec["result"]["data"] == {}
    assert state["retrieval_observation_ref"] == {
        "call_id": "search-1",
        "execution_id": search_rec["result"]["execution_id"],
    }

    val_recs = [
        r
        for r in state["call_records"].values()
        if r["result"]["tool_name"] == "validate_knowledge_sources"
    ]
    assert len(val_recs) == 1
    assert val_recs[0]["result"]["data"]["valid"] is True

    # 4. All three model nodes receive only their node-specific messages without ToolMessage.
    for idx in (0, 1, 2):
        assert len(provider.messages[idx]) == 2
        assert isinstance(provider.messages[idx][0], SystemMessage)
        assert isinstance(provider.messages[idx][1], HumanMessage)
        assert not any(isinstance(m, ToolMessage) for m in provider.messages[idx])
        assert not any(isinstance(m, AIMessage) for m in provider.messages[idx])

    # 5. ContextBuilder is stateless and does not mutate any field of state.
    snapshot_keys = {
        k: canonical(v)
        for k, v in state.items()
        if k in ("retrieval_query", "call_records", "retrieval_observation", "evidence_assessment")
    }
    msgs_select = KnowledgeContextBuilder.build_select_tool_messages(state, "select")
    msgs_assess = KnowledgeContextBuilder.build_assess_evidence_messages(state, "assess")
    msgs_draft = KnowledgeContextBuilder.build_draft_answer_messages(state, "draft")
    assert len(msgs_select) == len(msgs_assess) == len(msgs_draft) == 2
    assert {
        k: canonical(state[k])
        for k in ("retrieval_query", "call_records", "retrieval_observation", "evidence_assessment")
    } == snapshot_keys


async def test_v6_model_gateway_final_messages_with_history_have_no_duplicate_evidence():
    state, *_ = await invoke()
    gateway = ModelGateway(
        model=None,
        limits=ModelCallLimits(max_attempts=2, timeout_seconds=5.0, max_retries=0),
        context_window=8192,
        output_reserve=512,
    )
    ctx = ModelCallContext(
        run_id="run-1",
        task_id="task-1",
        agent_type=AgentType.KNOWLEDGE,
        history=(
            (
                HumanMessage(content="上一轮问题：什么是模拟退款？", id="h-1"),
                AIMessage(content="上一轮回答：需人工审批。", id="a-1"),
            ),
        ),
    )
    assess_mandatory = KnowledgeContextBuilder.build_assess_evidence_messages(state, "assess rules")
    final_assess, view_assess = await gateway._build_input(
        assess_mandatory, context=ctx, model_usage=ModelCallUsage()
    )
    assert not any(isinstance(m, ToolMessage) for m in final_assess)
    assert not any(isinstance(m, SystemMessage) for m in final_assess[1:])
    assert any(isinstance(m, HumanMessage) and m.id == "h-1" for m in final_assess)
    assert any(isinstance(m, AIMessage) and m.id == "a-1" for m in final_assess)
    assert len(view_assess["input_hash"]) == 64
    joined_assess = "\n".join(str(m.content) for m in final_assess)
    assert joined_assess.count("普通聊天不得代替批准") == 1
    assert "上一轮问题：什么是模拟退款？" in joined_assess

    draft_mandatory = KnowledgeContextBuilder.build_draft_answer_messages(state, "draft rules")
    final_draft, view_draft = await gateway._build_input(
        draft_mandatory, context=ctx, model_usage=ModelCallUsage()
    )
    assert not any(isinstance(m, ToolMessage) for m in final_draft)
    assert not any(isinstance(m, SystemMessage) for m in final_draft[1:])
    assert len(view_draft["input_hash"]) == 64
    joined_draft = "\n".join(str(m.content) for m in final_draft)
    assert joined_draft.count("普通聊天不得代替批准") == 1
    assert "上一轮问题：什么是模拟退款？" in joined_draft


async def test_v6_replay_ref_mismatch_and_single_rag_invariant():
    state, retriever, provider, live, graph = await invoke()
    node = graph.nodes["retrieve_knowledge"].node.steps[0].afunc
    assert retriever.searches == 1

    # 1. Bound V6 call_records + retrieval_observation_ref replays without re-executing tool.
    replay = await node(state, SimpleNamespace(context=live))
    assert retriever.searches == 1
    assert replay["retrieval_observation"] == state["retrieval_observation"]

    # 2. Legacy KnowledgeState (full result.data in call_records, no result_ref) still replays.
    legacy_records = deepcopy(state["call_records"])
    legacy_records["search-1"].pop("result_ref", None)
    legacy_records["search-1"]["result"]["data"] = deepcopy(state["retrieval_observation"])
    legacy_replay = await node(
        {**state, "call_records": legacy_records, "retrieval_observation_ref": {}},
        SimpleNamespace(context=live),
    )
    assert retriever.searches == 1
    assert legacy_replay["retrieval_observation"] == state["retrieval_observation"]

    # 3. Missing retrieval_observation with committed result_ref is inconsistent -> reject.
    with pytest.raises(GraphProtocolError, match="reference mismatch"):
        await node({**state, "retrieval_observation": {}}, SimpleNamespace(context=live))

    # 4. Mismatched execution_id in retrieval_observation_ref -> reject.
    with pytest.raises(GraphProtocolError, match="reference mismatch"):
        await node(
            {
                **state,
                "retrieval_observation_ref": {"call_id": "search-1", "execution_id": "other-exec"},
            },
            SimpleNamespace(context=live),
        )

    # 5. Second distinct search_knowledge call in same Task -> reject (single-RAG invariant).
    second_pending = [
        {"call_id": "search-2", "name": "search_knowledge", "raw_args": state["retrieval_query"]}
    ]
    with pytest.raises(GraphProtocolError, match="at most one successful RAG retrieval"):
        await node({**state, "pending_calls": second_pending}, SimpleNamespace(context=live))

    # 6. Corrupted state with two successful RAG records cannot bypass invariant on replay.
    dup_records = deepcopy(state["call_records"])
    dup_records["search-other"] = deepcopy(dup_records["search-1"])
    with pytest.raises(GraphProtocolError, match="at most one successful RAG retrieval"):
        await node({**state, "call_records": dup_records}, SimpleNamespace(context=live))

    # 7. Mixed valid result_ref + non-empty identical data -> reject.
    mixed_same = deepcopy(state["call_records"])
    mixed_same["search-1"]["result"]["data"] = deepcopy(state["retrieval_observation"])
    with pytest.raises(GraphProtocolError, match="reference mismatch"):
        await node({**state, "call_records": mixed_same}, SimpleNamespace(context=live))

    # 8. Mixed result_ref + non-empty divergent data -> reject.
    mixed_divergent = deepcopy(state["call_records"])
    mixed_divergent["search-1"]["result"]["data"] = {"status": "found"}
    with pytest.raises(GraphProtocolError, match="reference mismatch"):
        await node({**state, "call_records": mixed_divergent}, SimpleNamespace(context=live))

    # 9. Explicit null result_ref + data, or missing result_ref + empty data -> reject.
    null_ref = deepcopy(state["call_records"])
    null_ref["search-1"]["result_ref"] = None
    null_ref["search-1"]["result"]["data"] = deepcopy(state["retrieval_observation"])
    with pytest.raises(GraphProtocolError, match="reference mismatch"):
        await node({**state, "call_records": null_ref}, SimpleNamespace(context=live))

    empty_no_ref = deepcopy(state["call_records"])
    empty_no_ref["search-1"].pop("result_ref", None)
    empty_no_ref["search-1"]["result"]["data"] = {}
    with pytest.raises(GraphProtocolError, match="reference mismatch"):
        await node({**state, "call_records": empty_no_ref}, SimpleNamespace(context=live))

    # 10. Malformed data=None or all-None execution_id -> reject.
    none_data = deepcopy(state["call_records"])
    none_data["search-1"]["result"]["data"] = None
    with pytest.raises(GraphProtocolError, match="reference mismatch"):
        await node({**state, "call_records": none_data}, SimpleNamespace(context=live))

    all_none_id = deepcopy(state["call_records"])
    all_none_id["search-1"]["result"]["execution_id"] = None
    all_none_id["search-1"]["result_ref"]["execution_id"] = None
    with pytest.raises(GraphProtocolError, match="reference mismatch"):
        await node(
            {
                **state,
                "call_records": all_none_id,
                "retrieval_observation_ref": {"call_id": "search-1", "execution_id": None},
            },
            SimpleNamespace(context=live),
        )
