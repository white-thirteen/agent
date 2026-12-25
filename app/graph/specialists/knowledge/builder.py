"""Bounded eight-node RAG; verified sources guard the sole public answer exit."""

from dataclasses import asdict
from typing import Literal
from uuid import NAMESPACE_URL, uuid5

from langchain_core.messages import HumanMessage
from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime
from langsmith.run_helpers import get_current_run_tree
from pydantic import Field, ValidationError, field_validator

from app.agents.types import AgentType, TaskType
from app.context.profiles import default_prompt_profile_registry
from app.graph.contracts import (
    FailureDetails,
    GraphProtocolError,
    PublicCitation,
    SpecialistInput,
    SpecialistResult,
)
from app.graph.specialists.knowledge.context_builder import (
    KnowledgeContextBuilder,
    compact_rag_tool_receipt,
    restore_call_result,
    serialize_call_record,
)
from app.graph.specialists.preferences import (
    build_trusted_context,
    read_optional_preferences,
)
from app.graph.state import SpecialistState
from app.knowledge.models import (
    Contract,
    EvidenceReference,
    HybridSearchResult,
    KnowledgeError,
    SearchResult,
    SparseIndexProfile,
    canonical,
    digest,
)
from app.runtime.context import RunExecutionContext, resolve_context_observation
from app.runtime.model_gateway import ModelCallContext, ModelCallError
from app.tools.discovery import get_production_purpose
from app.tools.implementations.knowledge import SearchKnowledgeArgs, SourceValidationResult
from app.tools.messages import parse_tool_calls, to_tool_message
from app.tools.models import (
    ParsedToolCall,
    PolicyDecision,
    ToolExecutionContext,
)
from app.tools.selector import ToolSelector


class EvidenceAssessment(Contract):
    status: Literal["sufficient", "insufficient", "conflicting", "needs_clarification"]
    selected_ids: list[str] = Field(max_length=5)
    reason: str = Field(min_length=1, max_length=500)
    question: str | None = Field(default=None, min_length=1, max_length=2000)


class AnswerDraft(Contract):
    answer: str = Field(min_length=1, max_length=2000)
    citations: list[str] = Field(min_length=1, max_length=5)

    @field_validator("answer")
    @classmethod
    def nonblank(cls, value):
        if not value.strip():
            raise ValueError("Answer cannot be blank")
        return value

    @field_validator("citations")
    @classmethod
    def unique(cls, value):
        if len(set(value)) != len(value) or any(not item.strip() for item in value):
            raise ValueError("Citations must be unique nonblank evidence IDs")
        return value


class KnowledgeState(SpecialistState, total=False):
    retrieval_query: dict
    pending_calls: list[dict]
    call_records: dict
    retrieval_observation: dict
    retrieval_observation_ref: dict
    evidence_assessment: dict
    answer_draft: dict
    validated_sources: list[dict]
    approved_answer: str | None
    memory_context: dict | None
    memory_read_status: str
    outcome: str | None
    error_code: str | None
    question: str | None


def build_knowledge_graph(
    *,
    gateway=None,
    registry=None,
    executor=None,
    profile=None,
    mode="dense",
    retrieval_profile=None,
    selector=None,
    checkpointer=None,
):
    """An unconfigured graph reports unavailable; ready resources are injected once."""
    active_selector = selector or (
        ToolSelector(registry, gateway) if registry is not None else None
    )

    def usage(runtime):
        scope = runtime.context.scope
        return {
            "model_call_usage": asdict(scope.model_usage()),
            "run_usage": asdict(scope.run_usage()),
            "context_view": scope.context_view,
            "selector_receipts": scope.selector_receipts,
            **(
                {"context_history": scope.context_history_override}
                if scope.context_history_override is not None
                else {}
            ),
        }

    def failed(code):
        return {"outcome": "failed", "error_code": code}

    def tool_context(runtime, name, args, *, node=None, allowed=True):
        definition = registry.get(name)
        execution = runtime.context
        return ToolExecutionContext(
            execution.context,
            AgentType.KNOWLEDGE,
            TaskType.KNOWLEDGE_QA,
            node,
            execution.permission_scopes,
            "node" if node else "model",
            frozenset({(name, definition.metadata.version)})
            if definition and allowed
            else frozenset(),
            {name: args},
            execution.scope.limits,
            execution.scope,
        )

    async def execute_call(state, runtime, call, ctx):
        # Reuse a saved result only after current policy and call identity checks.
        records = dict(state.get("call_records", {}))
        definition = registry.get(call.name)
        version = definition.metadata.version if definition else None
        args_digest = digest(canonical(call.raw_args))
        if call.name == "search_knowledge" and any(
            cid != call.call_id
            and rec.get("result", {}).get("tool_name") == "search_knowledge"
            and rec.get("result", {}).get("status") == "success"
            for cid, rec in records.items()
        ):
            raise GraphProtocolError("Knowledge task allows at most one successful RAG retrieval")
        previous = records.get(call.call_id)
        if previous:
            if (
                previous["args_digest"] != args_digest
                or previous["tool_version"] != version
                or previous["call"] != asdict(call)
                or previous["origin"] != ctx.origin
                or previous["node_name"] != ctx.node_name
            ):
                raise GraphProtocolError("Knowledge call ID protocol conflict")
            checked = await executor.assess(call, context=ctx)
            if (
                checked.decision is PolicyDecision.ALLOW
                and call.name != "validate_knowledge_sources"
            ):
                return restore_call_result(previous, state), records
        result = await executor.execute(call, context=ctx)
        records[call.call_id] = serialize_call_record(
            call=call,
            version=version,
            args_digest=args_digest,
            ctx=ctx,
            result=result,
        )
        return result, records

    def resolve_profile(node_id: str):
        if gateway is not None and hasattr(gateway, "resolve_prompt_profile"):
            return gateway.resolve_prompt_profile(node_id)
        return default_prompt_profile_registry().resolve(node_id)

    async def model_call(
        state,
        runtime,
        messages,
        *,
        node_id: str,
        prompt_profile,
        trusted_context=None,
        schema=None,
        tools=(),
    ):
        scope = runtime.context.scope
        kwargs = dict(
            context=ModelCallContext(
                runtime.context.context.run_id,
                state["request"].task_id,
                AgentType.KNOWLEDGE,
                history=tuple(
                    tuple(i)
                    for i in (
                        scope.context_history_override
                        if scope.context_history_override is not None
                        else state.get("context_history", state["request"].history)
                    )
                ),
                on_context_view=scope.record_context_view,
                on_context_usage=scope.record_context_usage,
                on_compact=runtime.context.context_compactor,
                before_attempt=scope.reserve_model_attempt,
                current_usage=scope.model_usage,
                node_id=node_id,
                prompt_profile=prompt_profile,
                trusted_context=trusted_context,
                **resolve_context_observation(
                    runtime.context, state_context_ref=state.get("context_ref")
                ),
            ),
            model_usage=scope.model_usage(),
        )
        try:
            result = await (
                gateway.invoke_structured(messages, schema=schema, **kwargs)
                if schema
                else gateway.invoke(messages, tools=tools, **kwargs)
            )
        except ModelCallError as error:
            scope.adopt_model_usage(error.model_usage)
            return None, {**failed(error.code), **usage(runtime)}
        scope.adopt_model_usage(result.model_usage)
        return result, None

    def check_request(state: KnowledgeState, runtime: Runtime[RunExecutionContext]):
        request = SpecialistInput.model_validate(state["request"])
        if (
            request.context != runtime.context.context
            or request.agent_type is not AgentType.KNOWLEDGE
        ):
            raise GraphProtocolError("Knowledge request association mismatch")
        updates = dict(
            outcome=None,
            error_code=None,
            question=None,
            retrieval_query={},
            pending_calls=[],
            call_records={},
            retrieval_observation={},
            retrieval_observation_ref={},
            evidence_assessment={},
            answer_draft={},
            validated_sources=[],
            approved_answer=None,
            memory_context=None,
            memory_read_status="unavailable",
            selected_tools=[],
            tool_selection_record=state.get("tool_selection_record"),
        )
        if (
            request.task_type is not TaskType.KNOWLEDGE_QA
            or gateway is None
            or registry is None
            or executor is None
            or profile is None
        ):
            updates.update(failed("capability_unavailable"))
        return updates

    def prepare_query_core(state: KnowledgeState, runtime: Runtime[RunExecutionContext]):
        if "knowledge:read" not in runtime.context.permission_scopes:
            return {"outcome": "rejected", "error_code": "tool_not_allowed"}
        request = state["request"]
        # Only this Task's human turns supply the question, not model entities or old tasks.
        text = "\n".join(
            m.content
            for m in request.messages
            if isinstance(m, HumanMessage) and isinstance(m.content, str)
        ).strip()
        if not text:
            return {"outcome": "needs_input", "question": "请提供希望查询的知识问题。"}
        try:
            query = SearchKnowledgeArgs(query=text)
        except KnowledgeError:
            return failed("knowledge_tokenizer_unavailable")
        except ValidationError:
            return {"outcome": "rejected", "error_code": "invalid_knowledge_query"}
        return {
            "retrieval_query": query.model_dump(mode="json"),
        }

    async def prepare_query(state, runtime):
        update = await read_optional_preferences(
            state, runtime, registry=registry, executor=executor, node="prepare_query"
        )
        if update.get("outcome"):
            return update
        return {**update, **prepare_query_core(state, runtime)}

    async def select_retrieval_tool(state: KnowledgeState, runtime: Runtime[RunExecutionContext]):
        if active_selector is None:
            return failed("capability_unavailable")
        outcome = await active_selector.select(
            execution=runtime.context.context,
            agent_type=AgentType.KNOWLEDGE,
            task_type=TaskType.KNOWLEDGE_QA,
            purpose_spec=get_production_purpose("knowledge.search"),
            permission_scopes=runtime.context.permission_scopes,
            scope=runtime.context.scope,
            need_text=state["retrieval_query"]["query"],
            existing_record=state.get("tool_selection_record"),
            has_pending_calls=bool(state.get("pending_calls")),
            business_calls_reserved=1,
        )
        if outcome.status != "selected" or outcome.binding is None or outcome.record is None:
            return {
                **(
                    {"tool_selection_record": outcome.record.model_dump(mode="json")}
                    if outcome.record
                    else {}
                ),
                "model_call_usage": asdict(runtime.context.scope.model_usage()),
                **(
                    {"outcome": "rejected", "error_code": outcome.error_code or "tool_not_allowed"}
                    if outcome.status == "rejected"
                    else failed(outcome.error_code or "capability_unavailable")
                ),
                **usage(runtime),
            }
        selection_update = {
            "selected_tools": outcome.record.selected_tools,
            "tool_selection_record": outcome.record.model_dump(mode="json"),
        }
        select_profile = resolve_profile("knowledge.select_tool")
        result, error = await model_call(
            state,
            runtime,
            KnowledgeContextBuilder.build_select_tool_messages(state, select_profile),
            node_id="knowledge.select_tool",
            prompt_profile=select_profile,
            trusted_context=build_trusted_context(state, include_preferences=False),
            tools=list(outcome.binding.schemas),
        )
        if error:
            return {**error, **selection_update}
        try:
            calls = parse_tool_calls(
                result.message,
                used_ids=set(state["call_records"]),
                max_calls=executor.max_calls_per_message,
            )
        except ValueError:
            return {**failed("invalid_tool_call"), **selection_update, **usage(runtime)}
        if not calls:
            return {**failed("invalid_tool_call"), **selection_update, **usage(runtime)}
        return {
            "messages": [result.message],
            "pending_calls": [asdict(c) for c in calls],
            "selected_tools": outcome.record.selected_tools,
            "tool_selection_record": outcome.record.model_dump(mode="json"),
            **usage(runtime),
        }

    async def retrieve_knowledge(state: KnowledgeState, runtime: Runtime[RunExecutionContext]):
        calls = [ParsedToolCall(**c) for c in state["pending_calls"]]
        ctx = tool_context(
            runtime, "search_knowledge", state["retrieval_query"], allowed=len(calls) == 1
        )
        definition = registry.get("search_knowledge")
        if (
            not definition
            or definition.metadata.version != ("2" if mode == "hybrid" else "1")
            or [tuple(item) for item in state.get("selected_tools", [])]
            != [("search_knowledge", definition.metadata.version)]
        ):
            return failed("tool_result_invalid")
        records = state["call_records"]
        results = []
        for call in calls:
            result, records = await execute_call(
                {**state, "call_records": records}, runtime, call, ctx
            )
            results.append(result)
        updates = {
            "messages": [
                to_tool_message(
                    r,
                    task_id=state["request"].task_id,
                    data_override=(
                        compact_rag_tool_receipt(r)
                        if r.tool_name == "search_knowledge" and r.status == "success"
                        else None
                    ),
                )
                for r in results
            ],
            "call_records": records,
            **usage(runtime),
        }
        if len(results) != 1 or results[0].status != "success":
            return {
                **updates,
                **failed(results[0].code if len(results) == 1 else "invalid_tool_call"),
            }
        try:
            observation = (HybridSearchResult if mode == "hybrid" else SearchResult).model_validate(
                results[0].data
            )
            if (
                (
                    mode == "hybrid"
                    and (
                        observation.retrieval_profile != retrieval_profile
                        or observation.sparse_profile != SparseIndexProfile().key
                    )
                )
                or (
                    mode == "hybrid"
                    and (
                        observation.candidate_count != len(observation.candidates)
                        or len(observation.evidence) > state["retrieval_query"]["top_k"]
                        or observation.context
                        != canonical([e.model_dump() for e in observation.evidence])
                        or any(digest(e.content) != e.content_hash for e in observation.evidence)
                        or any(
                            c.reranker_score is None
                            for c in observation.candidates[
                                : min(
                                    max(3, state["retrieval_query"]["top_k"]),
                                    len(observation.candidates),
                                )
                            ]
                        )
                        or any(
                            c.reranker_score is not None
                            for c in observation.candidates[
                                min(
                                    max(3, state["retrieval_query"]["top_k"]),
                                    len(observation.candidates),
                                ) :
                            ]
                        )
                        or any(
                            not any(
                                all(
                                    getattr(e, k) == getattr(c, k)
                                    for k in EvidenceReference.model_fields
                                )
                                and e.retrieval_score == c.reranker_score
                                for c in observation.candidates
                            )
                            for e in observation.evidence
                        )
                    )
                )
                or observation.embedding_profile != profile
                or observation.query_fingerprint != digest(state["retrieval_query"]["query"])
                or observation.status != ("found" if observation.evidence else "empty")
                or len({e.evidence_id for e in observation.evidence}) != len(observation.evidence)
                or any(
                    not e.is_current_version or e.evidence_id != digest(e.chunk_id)
                    for e in observation.evidence
                )
            ):
                return {**updates, **failed("tool_result_invalid")}
        except ValidationError:
            return {**updates, **failed("tool_result_invalid")}
        if rt := get_current_run_tree():
            rt.metadata["rag_summary"] = {
                "mode": mode,
                "candidate_count": observation.candidate_count,
                "final_evidence_count": len(observation.evidence),
                "context_tokens": observation.context_tokens,
                "truncated": observation.truncated,
                "selected_chunk_ids": [e.chunk_id for e in observation.evidence],
                **({"index_watermark": observation.index_watermark} if mode == "hybrid" else {}),
            }
        return {
            **updates,
            "retrieval_observation": observation.model_dump(mode="json"),
            "retrieval_observation_ref": {
                "call_id": results[0].call_id,
                "execution_id": results[0].execution_id,
            },
        }

    async def assess_evidence(state: KnowledgeState, runtime: Runtime[RunExecutionContext]):
        evidence = state["retrieval_observation"]["evidence"]
        if not evidence:
            return {"outcome": "rejected", "error_code": "evidence_empty"}
        assess_profile = resolve_profile("knowledge.assess_evidence")
        result, error = await model_call(
            state,
            runtime,
            KnowledgeContextBuilder.build_assess_evidence_messages(state, assess_profile),
            node_id="knowledge.assess_evidence",
            prompt_profile=assess_profile,
            trusted_context=build_trusted_context(state, include_preferences=False),
            schema=EvidenceAssessment,
        )
        if error:
            return error
        try:
            assessment = EvidenceAssessment.model_validate(result.parsed.model_dump())
        except ValidationError:
            return {**failed("evidence_assessment_invalid"), **usage(runtime)}
        ids = assessment.selected_ids
        if (
            len(set(ids)) != len(ids)
            or not set(ids) <= {e["evidence_id"] for e in evidence}
            or assessment.status == "sufficient"
            and not ids
        ):
            return {**failed("evidence_assessment_invalid"), **usage(runtime)}
        updates = {"evidence_assessment": assessment.model_dump(mode="json"), **usage(runtime)}
        if assessment.status == "needs_clarification":
            if not assessment.question or not assessment.question.strip():
                return {**updates, **failed("evidence_assessment_invalid")}
            return {**updates, "outcome": "needs_input", "question": assessment.question}
        if assessment.status != "sufficient":
            return {**updates, "outcome": "rejected", "error_code": "evidence_" + assessment.status}
        return updates

    async def generate_answer(state: KnowledgeState, runtime: Runtime[RunExecutionContext]):
        draft_profile = resolve_profile("knowledge.draft_answer")
        trusted_ctx = build_trusted_context(state, include_preferences=True)
        result, error = await model_call(
            state,
            runtime,
            KnowledgeContextBuilder.build_draft_answer_messages(state, draft_profile),
            node_id="knowledge.draft_answer",
            prompt_profile=draft_profile,
            trusted_context=trusted_ctx,
            schema=AnswerDraft,
        )
        if error:
            return error
        try:
            draft = AnswerDraft.model_validate(result.parsed.model_dump())
        except ValidationError:
            return {**failed("answer_draft_invalid"), **usage(runtime)}
        return {"answer_draft": draft.model_dump(mode="json"), **usage(runtime)}

    async def validate_sources(state: KnowledgeState, runtime: Runtime[RunExecutionContext]):
        draft = AnswerDraft.model_validate(state["answer_draft"])
        selected = set(state["evidence_assessment"]["selected_ids"])
        evidence = {e["evidence_id"]: e for e in state["retrieval_observation"]["evidence"]}
        if not set(draft.citations) <= selected or not set(draft.citations) <= evidence.keys():
            return failed("citation_invalid")
        cited = [evidence[key] for key in draft.citations]
        args = {
            "evidence": [{key: e[key] for key in EvidenceReference.model_fields} for e in cited]
        }
        name = "validate_knowledge_sources"
        definition = registry.get(name)
        if not definition:
            return failed("capability_unavailable")
        call_id = "node:" + str(
            uuid5(
                NAMESPACE_URL,
                canonical(
                    [
                        state["request"].task_id,
                        "validate_sources",
                        name,
                        definition.metadata.version,
                        "sources",
                        0,
                    ]
                ),
            )
        )
        call = ParsedToolCall(call_id, name, args)
        result, records = await execute_call(
            state, runtime, call, tool_context(runtime, name, args, node="validate_sources")
        )
        updates = {"call_records": records, **usage(runtime)}
        if result.status != "success":
            return {**updates, **failed(result.code)}
        checked = SourceValidationResult.model_validate(result.data)
        if not checked.valid or checked.invalid_evidence_ids:
            return {**updates, **failed("source_changed")}
        sources = [
            PublicCitation(
                evidence_id=e["evidence_id"],
                document_id=e["document_id"],
                document_version=e["document_version"],
                chunk_id=e["chunk_id"],
                source_title=e["source_title"],
                source_key=e["public_source_key"],
                section=e["section"],
                page=e["page"],
                checked_at=checked.checked_at,
            ).model_dump(mode="json")
            for e in cited
        ]
        return {
            **updates,
            "outcome": "completed",
            "approved_answer": draft.answer,
            "validated_sources": sources,
        }

    def map_result(state: KnowledgeState, runtime: Runtime[RunExecutionContext]):
        request = state["request"]
        outcome = state["outcome"]
        data = dict(
            workflow_id=request.context.workflow_id,
            run_id=request.context.run_id,
            task_id=request.task_id,
            agent_type=request.agent_type,
            task_type=request.task_type,
            status=outcome,
            summary="现有知识证据不足或存在冲突，无法可靠回答。",
        )
        if outcome in {"completed", "needs_input"}:
            data.update(KnowledgeContextBuilder.build_response_payload(state))
        elif outcome == "failed":
            data.update(
                summary="知识问答暂时无法完成。",
                error=FailureDetails(
                    code=state["error_code"], message="Knowledge answer could not be completed."
                ),
            )
        return {"result": SpecialistResult(**data), **usage(runtime)}

    graph = StateGraph(KnowledgeState, context_schema=RunExecutionContext)
    nodes = [
        ("check_request", check_request),
        ("prepare_query", prepare_query),
        ("select_retrieval_tool", select_retrieval_tool),
        ("retrieve_knowledge", retrieve_knowledge),
        ("assess_evidence", assess_evidence),
        ("generate_answer", generate_answer),
        ("validate_sources", validate_sources),
        ("map_result", map_result),
    ]
    for name, node in nodes:
        graph.add_node(name, node)
    graph.add_edge(START, "check_request")
    for (name, _), (next_name, _) in zip(nodes[:-1], nodes[1:], strict=False):
        graph.add_conditional_edges(
            name,
            lambda state, target=next_name: "map_result" if state.get("outcome") else target,
            {"map_result": "map_result", next_name: next_name},
        )
    graph.add_edge("map_result", END)
    return graph.compile(checkpointer=checkpointer)
