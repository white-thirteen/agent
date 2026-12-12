"""Stateless Context Builder and ToolResult splitting helpers for Knowledge Agent."""

from dataclasses import asdict

from langchain_core.messages import BaseMessage, HumanMessage, SystemMessage

from app.context.profiles import NodePromptProfile
from app.graph.contracts import GraphProtocolError
from app.knowledge.models import canonical
from app.runtime.models import RunUsage
from app.tools.models import ToolExecutionResult


def compact_rag_tool_receipt(result: ToolExecutionResult) -> dict:
    """Build a compact receipt for RAG ToolMessage while keeping full data in state."""
    data = result.data or {}
    evidence = data.get("evidence") or []
    return {
        "result_ref": {
            "state_field": "retrieval_observation",
            "call_id": result.call_id,
            "execution_id": result.execution_id,
        },
        "status": data.get("status", result.status),
        "mode": data.get("mode", "dense"),
        "candidate_count": data.get("candidate_count", 0),
        "evidence_count": len(evidence),
        "evidence_ids": [item.get("evidence_id") for item in evidence if isinstance(item, dict)],
        "truncated": bool(data.get("truncated", False)),
    }


def slim_rag_call_record(record: dict) -> dict:
    """Strip duplicated RAG payload from call_records; retrieval_observation is authoritative."""
    result_dict = dict(record["result"])
    if (
        result_dict.get("tool_name") == "search_knowledge"
        and result_dict.get("status") == "success"
    ):
        result_dict["data"] = {}
        return {
            **record,
            "result": result_dict,
            "result_ref": {
                "state_field": "retrieval_observation",
                "call_id": result_dict["call_id"],
                "execution_id": result_dict["execution_id"],
            },
        }
    return record


def restore_call_result(previous: dict, state: dict) -> ToolExecutionResult:
    """Restore a ToolExecutionResult from call_records, strictly enforcing ref/data contract."""
    raw = dict(previous["result"])
    if "result_ref" in previous:
        ref = previous["result_ref"]
        if (
            "data" not in raw
            or raw["data"] != {}
            or not isinstance(ref, dict)
            or ref.get("state_field") != "retrieval_observation"
        ):
            raise GraphProtocolError("Knowledge retrieval_observation reference mismatch")
        observation = state.get("retrieval_observation")
        obs_ref = state.get("retrieval_observation_ref")
        expected_call_id = raw.get("call_id")
        expected_exec_id = raw.get("execution_id")
        if (
            not isinstance(observation, dict)
            or not observation
            or not isinstance(obs_ref, dict)
            or not isinstance(expected_call_id, str)
            or not expected_call_id.strip()
            or not isinstance(expected_exec_id, str)
            or not expected_exec_id.strip()
            or ref.get("call_id") != expected_call_id
            or ref.get("execution_id") != expected_exec_id
            or obs_ref.get("call_id") != expected_call_id
            or obs_ref.get("execution_id") != expected_exec_id
        ):
            raise GraphProtocolError("Knowledge retrieval_observation reference mismatch")
        raw["data"] = observation
    elif raw.get("tool_name") == "search_knowledge" and raw.get("status") == "success":
        if not isinstance(raw.get("data"), dict) or not raw["data"]:
            raise GraphProtocolError("Knowledge retrieval_observation reference mismatch")
    return ToolExecutionResult(**{**raw, "run_usage": RunUsage(**raw["run_usage"])})


class KnowledgeContextBuilder:
    """Builds node-specific LLM message lists without mutating state or checkpoint."""

    @staticmethod
    def _prompt_text(profile_or_instructions: NodePromptProfile | str) -> str:
        if isinstance(profile_or_instructions, NodePromptProfile):
            return profile_or_instructions.system_prompt
        return profile_or_instructions

    @staticmethod
    def build_select_tool_messages(
        state: dict, profile_or_instructions: NodePromptProfile | str
    ) -> list[BaseMessage]:
        return [
            SystemMessage(content=KnowledgeContextBuilder._prompt_text(profile_or_instructions)),
            HumanMessage(
                content=canonical(
                    {
                        "question": state["retrieval_query"]["query"],
                        "retrieval_query": state["retrieval_query"],
                    }
                )
            ),
        ]

    @staticmethod
    def build_assess_evidence_messages(
        state: dict, profile_or_instructions: NodePromptProfile | str
    ) -> list[BaseMessage]:
        return [
            SystemMessage(content=KnowledgeContextBuilder._prompt_text(profile_or_instructions)),
            HumanMessage(
                content=canonical(
                    {
                        "question": state["retrieval_query"]["query"],
                        "evidence": state.get("retrieval_observation", {}).get("evidence", []),
                    }
                )
            ),
        ]

    @staticmethod
    def build_draft_answer_messages(
        state: dict, profile_or_instructions: NodePromptProfile | str
    ) -> list[BaseMessage]:
        selected = set((state.get("evidence_assessment") or {}).get("selected_ids", []))
        approved_evidence = [
            e
            for e in state.get("retrieval_observation", {}).get("evidence", [])
            if e.get("evidence_id") in selected
        ]
        payload = {
            "question": state["retrieval_query"]["query"],
            "evidence": approved_evidence,
            "assessment": state.get("evidence_assessment"),
        }
        return [
            SystemMessage(content=KnowledgeContextBuilder._prompt_text(profile_or_instructions)),
            HumanMessage(content=canonical(payload)),
        ]

    @staticmethod
    def build_response_payload(state: dict) -> dict:
        outcome = state["outcome"]
        if outcome == "completed":
            return {
                "summary": state["approved_answer"],
                "approved_answer": state["approved_answer"],
                "sources": state["validated_sources"],
            }
        if outcome == "needs_input":
            return {
                "summary": state["question"],
                "clarification_question": state["question"],
                "missing_fields": ["query"],
            }
        return {}


def serialize_call_record(
    *,
    call,
    version: str | None,
    args_digest: str,
    ctx,
    result: ToolExecutionResult,
) -> dict:
    """Create a call_records entry, slimming search_knowledge payload to avoid duplication."""
    record = {
        "call": asdict(call),
        "tool_version": version,
        "args_digest": args_digest,
        "origin": ctx.origin,
        "node_name": ctx.node_name,
        "run_id": ctx.execution.run_id,
        "task_id": ctx.execution.task_id,
        "normalized_args": result.normalized_args,
        "result": asdict(result),
    }
    return slim_rag_call_record(record)
