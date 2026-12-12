"""V7-02 tests: NodePromptProfile, TrustedContext, static/dynamic separation, and 4 fingerprints."""

import json

import pytest
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from pydantic import BaseModel
from test_knowledge_graph import invoke

from app.agents.types import AgentType
from app.context.builder import assemble_messages
from app.context.profiles import (
    NodePromptProfile,
    PromptProfileRegistry,
    TrustedContext,
    compute_prefix_fingerprint,
    compute_user_context_hash,
    default_prompt_profile_registry,
)
from app.graph.specialists.knowledge.builder import AnswerDraft, EvidenceAssessment
from app.graph.specialists.knowledge.context_builder import KnowledgeContextBuilder
from app.runtime.model_gateway import (
    ModelCallContext,
    ModelCallLimits,
    ModelCallUsage,
    ModelGateway,
)


class _SchemaV1(BaseModel):
    answer: str


class _SchemaV2(BaseModel):
    answer: str
    confidence: float


def test_profile_resolution_stability_and_node_isolation():
    registry = default_prompt_profile_registry()
    p1 = registry.resolve("knowledge.draft_answer")
    p2 = registry.resolve("knowledge.draft_answer")
    assert p1 == p2
    assert p1.profile_version == p2.profile_version

    assess = registry.resolve("knowledge.assess_evidence")
    select = registry.resolve("knowledge.select_tool")
    sup = registry.resolve("supervisor.route")
    assert len({p1.node_id, assess.node_id, select.node_id, sup.node_id}) == 4

    fp_draft = compute_prefix_fingerprint(p1, schema=AnswerDraft)
    fp_assess = compute_prefix_fingerprint(assess, schema=EvidenceAssessment)
    assert fp_draft.static_prefix_hash != fp_assess.static_prefix_hash
    assert fp_draft.static_binding_hash != fp_assess.static_binding_hash

    with pytest.raises(KeyError):
        registry.resolve("unknown.node")

    with pytest.raises(ValueError, match="Duplicate"):
        PromptProfileRegistry((p1, p1))


def test_trusted_context_deep_immutability_and_allowlist():
    raw_prefs = {"answer_language": "en", "answer_style": "concise"}
    raw_pending = {
        "user_id": "u1",
        "conversation_id": "c1",
        "workflow_id": "t1",
        "task_id": "t1",
        "task_type": "order_query",
        "missing_fields": ["order_id"],
        "task_message_ids": ["m-1"],
    }
    tc = TrustedContext(
        user_id="u1",
        preference_revision=3,
        preferences=raw_prefs,
        pending_task=raw_pending,
        target={"kind": "get", "order_id": "ORD-1"},
    )
    # Mutating original caller dicts/lists must not affect TrustedContext.
    raw_prefs["answer_language"] = "zh-CN"
    raw_pending["missing_fields"].append("injected")
    assert tc.preferences["answer_language"] == "en"
    assert tc.pending_task["missing_fields"] == ("order_id",)

    # Deep immutability: nested mappings and tuples cannot be mutated.
    with pytest.raises(TypeError):
        tc.preferences["answer_language"] = "zh-CN"
    with pytest.raises(TypeError):
        tc.pending_task["task_type"] = "refund_apply"
    with pytest.raises(TypeError):
        tc.target["order_id"] = "ORD-999"
    assert isinstance(tc.pending_task["missing_fields"], tuple)

    # Disallowed keys or values (including model-derived PendingTask fields) are strictly rejected.
    with pytest.raises(ValueError, match="Disallowed preference key"):
        TrustedContext(user_id="u1", preferences={"role": "admin"})
    with pytest.raises(ValueError, match="Disallowed preference value"):
        TrustedContext(user_id="u1", preferences={"answer_language": "fr"})
    with pytest.raises(ValueError, match="Disallowed pending_task keys"):
        TrustedContext(user_id="u1", pending_task={"task_goal": "model free text"})
    with pytest.raises(ValueError, match="Disallowed pending_task keys"):
        TrustedContext(user_id="u1", pending_task={"entities": {"order_id": "ORD-1"}})
    with pytest.raises(ValueError, match="Disallowed target keys"):
        TrustedContext(user_id="u1", target={"sql": "DROP TABLE"})


def test_version_changes_in_prompt_tool_and_schema_are_detected():
    registry = default_prompt_profile_registry()
    base = registry.resolve("knowledge.select_tool")
    tool_v1 = [{"type": "function", "function": {"name": "search_knowledge", "parameters": {}}}]
    fp_base = compute_prefix_fingerprint(base, tools=tool_v1)

    # System prompt version change -> static_prefix_hash changes, static_binding_hash stays stable.
    prompt_v2 = base.model_copy(update={"system_prompt_version": "knowledge-select-tool-v2"})
    fp_prompt_v2 = compute_prefix_fingerprint(prompt_v2, tools=tool_v1)
    assert fp_prompt_v2.node_profile_version != fp_base.node_profile_version
    assert fp_prompt_v2.static_prefix_hash != fp_base.static_prefix_hash
    assert fp_prompt_v2.static_binding_hash == fp_base.static_binding_hash

    # Tool definition change -> static_binding_hash changes, static_prefix_hash stays stable.
    fp_tool_changed = compute_prefix_fingerprint(
        base,
        tools=[
            {
                "type": "function",
                "function": {
                    "name": "search_knowledge",
                    "parameters": {"type": "object", "properties": {"top_k": {"type": "integer"}}},
                },
            }
        ],
    )
    assert fp_tool_changed.static_prefix_hash == fp_base.static_prefix_hash
    assert fp_tool_changed.static_binding_hash != fp_base.static_binding_hash

    # Output schema & structured method change -> static_binding_hash changes.
    draft = registry.resolve("knowledge.draft_answer")
    fp_s1 = compute_prefix_fingerprint(
        draft, schema=_SchemaV1, structured_method="function_calling", include_raw=True
    )
    fp_s2 = compute_prefix_fingerprint(
        draft, schema=_SchemaV2, structured_method="function_calling", include_raw=True
    )
    fp_s1_json = compute_prefix_fingerprint(
        draft, schema=_SchemaV1, structured_method="json_mode", include_raw=True
    )
    assert fp_s1.static_prefix_hash == fp_s2.static_prefix_hash
    assert fp_s1.static_binding_hash != fp_s2.static_binding_hash
    assert fp_s1.static_binding_hash != fp_s1_json.static_binding_hash


def test_trusted_preferences_are_separate_from_untrusted_payload():
    registry = default_prompt_profile_registry()
    draft_profile = registry.resolve("knowledge.draft_answer")

    state_en = {
        "retrieval_query": {"query": "问题 A"},
        "retrieval_observation": {"evidence": [{"evidence_id": "e1", "content": "证据正文 A"}]},
        "evidence_assessment": {"status": "sufficient", "selected_ids": ["e1"], "reason": "ok"},
        "memory_context": {"preferences": {"answer_language": "en"}, "revision": 1},
    }
    state_zh = {
        "retrieval_query": {"query": "问题 B（完全不同的问题）"},
        "retrieval_observation": {
            "evidence": [{"evidence_id": "e2", "content": "证据正文 B（完全不同的证据）"}]
        },
        "evidence_assessment": {"status": "sufficient", "selected_ids": ["e2"], "reason": "ok"},
        "memory_context": {"preferences": {"answer_language": "zh-CN"}, "revision": 2},
    }

    msgs_en = KnowledgeContextBuilder.build_draft_answer_messages(state_en, draft_profile)
    msgs_zh = KnowledgeContextBuilder.build_draft_answer_messages(state_zh, draft_profile)

    # SystemMessage[0] is 100% static and identical across users/preferences/questions/evidence.
    assert isinstance(msgs_en[0], SystemMessage) and isinstance(msgs_zh[0], SystemMessage)
    assert msgs_en[0].content == msgs_zh[0].content
    assert "Verified preferences" not in msgs_en[0].content

    # Untrusted payload has NO trusted_preferences field.
    assert "trusted_preferences" not in json.loads(msgs_en[1].content)
    assert "trusted_preferences" not in json.loads(msgs_zh[1].content)

    # TrustedContext is serialized into a separate backend dynamic message before untrusted payload.
    tc_en = TrustedContext(
        user_id="u1", preference_revision=1, preferences={"answer_language": "en"}
    )
    assembled = assemble_messages(mandatory=msgs_en, trusted_context=tc_en)
    assert len(assembled) == 3
    assert isinstance(assembled[0], SystemMessage)
    assert isinstance(assembled[1], HumanMessage)
    assert isinstance(assembled[2], HumanMessage)
    assert json.loads(assembled[1].content) == {
        "context_source": "backend_trusted_context",
        "preferences": {"answer_language": "en"},
    }
    assert json.loads(assembled[2].content)["question"] == "问题 A"


def test_user_context_hash_isolated_even_without_preferences():
    tc_u1_empty = TrustedContext(user_id="u1")
    tc_u2_empty = TrustedContext(user_id="u2")
    tc_u1_rev1 = TrustedContext(
        user_id="u1", preference_revision=1, preferences={"answer_language": "en"}
    )
    tc_u1_rev2 = TrustedContext(
        user_id="u1", preference_revision=2, preferences={"answer_language": "en"}
    )

    h_u1 = compute_user_context_hash(tc_u1_empty)
    h_u2 = compute_user_context_hash(tc_u2_empty)
    h_u1_r1 = compute_user_context_hash(tc_u1_rev1)
    h_u1_r2 = compute_user_context_hash(tc_u1_rev2)

    assert h_u1 is not None and len(h_u1) == 64
    assert h_u1 != h_u2
    assert h_u1 != h_u1_r1
    assert h_u1_r1 != h_u1_r2
    assert compute_user_context_hash(None) is None


async def test_model_gateway_resolves_profile_and_emits_all_four_fingerprints():
    state, *_ = await invoke()

    class _StubModel:
        def __init__(self):
            self.kwargs = None

        def with_structured_output(self, schema, **kwargs):
            self.kwargs = kwargs
            return self

        async def ainvoke(self, messages):
            return {
                "raw": AIMessage(content="ok"),
                "parsed": EvidenceAssessment(
                    status="sufficient", selected_ids=["e1"], reason="ok"
                ),
                "parsing_error": None,
            }

    model = _StubModel()
    gateway = ModelGateway(
        model=model,
        limits=ModelCallLimits(max_attempts=2, timeout_seconds=5.0, max_retries=0),
        context_window=8192,
        output_reserve=512,
    )
    profile = gateway.resolve_prompt_profile("knowledge.assess_evidence")
    assert isinstance(profile, NodePromptProfile)

    views: list[dict] = []
    ctx = ModelCallContext(
        run_id="run-1",
        task_id="task-1",
        agent_type=AgentType.KNOWLEDGE,
        node_id="knowledge.assess_evidence",
        trusted_context=TrustedContext(user_id="dev-user"),
        on_context_view=views.append,
    )
    msgs = KnowledgeContextBuilder.build_assess_evidence_messages(state, profile)
    await gateway.invoke_structured(
        msgs, schema=EvidenceAssessment, context=ctx, model_usage=ModelCallUsage()
    )
    assert len(views) == 1
    assert views[0]["node_id"] == "knowledge.assess_evidence"
    assert views[0]["node_profile_version"] == profile.profile_version
    assert len(views[0]["static_prefix_hash"]) == 64
    assert len(views[0]["static_binding_hash"]) == 64
    assert len(views[0]["user_context_hash"]) == 64
    assert len(views[0]["input_hash"]) == 64
    assert views[0]["history_scope"] == "session_public_append_only"
    # cache_policy is V7-04 reserved: never emit vendor cache params.
    assert "cache_control" not in model.kwargs
    assert "prompt_cache_key" not in model.kwargs
