"""Canonical, type-preserving encoding of a checkpoint node's pending writes."""

import copy
import hashlib
import json
import math
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from langchain_core.messages import AIMessage, HumanMessage, RemoveMessage
from langgraph._internal._constants import ERROR, INPUT, INTERRUPT, NULL_TASK_ID, PULL, RESUME
from langgraph.pregel._algo import PregelTaskWrites, apply_writes, prepare_next_tasks
from langgraph.pregel._loop import channels_from_checkpoint

from app.agents.types import AgentType, TaskType
from app.graph.contracts import (
    ExecutionContext,
    FailureDetails,
    NewRouteDecision,
    PendingTask,
    PublicCitation,
    ResultStatus,
    RouteDecision,
    SpecialistResult,
)
from app.infrastructure.fenced_checkpoint import parse_canonical_thread_id
from app.runtime.models import TaskStatus


@dataclass(frozen=True)
class PendingWritesProofResult:
    verified: bool
    reason: str | None
    target_task_id: str | None = None
    has_target_regular_writes: bool = False
    null_writes_compliant: bool = False
    effective_frontier_hash: str | None = None


def build_recovery_config(thread_id: str | UUID) -> dict:
    tid = parse_canonical_thread_id(str(thread_id))
    return {"configurable": {"thread_id": str(tid)}}


def check_null_task_writes_whitelist(
    raw_writes: Sequence[Mapping[str, Any]], *, is_resume_or_reconcile: bool, source_node: str
) -> tuple[bool, list[tuple[str, Any]]]:
    rows = [row for row in raw_writes if row["task_id"] == NULL_TASK_ID]
    if not rows:
        return True, []
    if (
        is_resume_or_reconcile
        and source_node == "run_finish"
        and all(row["channel"] == RESUME for row in rows)
    ):
        return True, [(row["channel"], row["value"]) for row in rows]
    return False, []


def verify_pending_writes_proofs(
    *,
    graph,
    raw_write_rows: Sequence[Mapping[str, Any]],
    saved_tuple,
    intent: Mapping[str, Any],
    summary_text: str | None = None,
    is_resume_or_reconcile: bool = False,
) -> PendingWritesProofResult:
    """Prove the pending node output is complete before permitting replay."""
    if (
        saved_tuple is None
        or saved_tuple.config["configurable"].get("checkpoint_ns", "") != ""
        or saved_tuple.checkpoint["id"] != intent["base_checkpoint_id"]
    ):
        return PendingWritesProofResult(False, "base_checkpoint_mismatch")
    compliant, null_writes = check_null_task_writes_whitelist(
        raw_write_rows,
        is_resume_or_reconcile=is_resume_or_reconcile,
        source_node=intent["source_node"],
    )
    if not compliant:
        return PendingWritesProofResult(False, "null_task_writes_disallowed")
    checkpoint = copy.deepcopy(saved_tuple.checkpoint)
    channels, managed = channels_from_checkpoint(graph.channels, checkpoint)
    version = graph.checkpointer.get_next_version if graph.checkpointer else None
    if null_writes:
        apply_writes(
            checkpoint,
            channels,
            [PregelTaskWrites((), INPUT, null_writes, [])],
            version,
            graph.trigger_to_nodes,
        )
    step = saved_tuple.metadata["step"] + 1
    tasks = prepare_next_tasks(
        checkpoint,
        [],
        graph.nodes,
        channels,
        managed,
        saved_tuple.config,
        step,
        step + 1,
        for_execution=True,
        trigger_to_nodes=graph.trigger_to_nodes,
    )
    if len(tasks) != 1:
        return PendingWritesProofResult(False, "unexpected_next_tasks", null_writes_compliant=True)
    task = next(iter(tasks.values()))
    tid = task.id

    def fail(reason, has_writes=False):
        return PendingWritesProofResult(False, reason, tid, has_writes, True)

    if (
        task.name != intent["source_node"]
        or not task.path
        or task.path[0] != PULL
        or any(row["task_id"] not in (tid, NULL_TASK_ID) for row in raw_write_rows)
    ):
        return fail("unexpected_task")
    rows = sorted((r for r in raw_write_rows if r["task_id"] == tid), key=lambda r: r["idx"])
    if any(r["channel"] in (ERROR, INTERRUPT, "__error__") or r["idx"] < 0 for r in rows):
        return fail("control_write_disallowed")
    if not rows:
        return fail("no_target_regular_writes")
    names = [r["channel"] for r in rows]
    writes = [(r["channel"], r["value"]) for r in rows]
    if (
        [r["idx"] for r in rows] != list(range(len(rows)))
        or len(names) != len(set(names))
        or sorted(names) != list(intent["expected_output_channels"])
        or (
            task.name == "supervisor"
            and not any(
                ch == "branch:to:confirm_adoption" and value is None for ch, value in writes
            )
        )
        or (task.name == "run_finish" and any(ch.startswith("branch:to:") for ch in names))
    ):
        return fail("invalid_output_writes", True)
    try:
        digest = pending_output_digest_v1(writes)
    except CanonicalEncodingError:
        return fail("canonical_encoding_error", True)
    if digest != intent["expected_output_digest"]:
        return fail("output_digest_mismatch", True)
    apply_writes(
        checkpoint,
        channels,
        [PregelTaskWrites(task.path, task.name, writes, task.triggers)],
        version,
        graph.trigger_to_nodes,
    )
    from app.runtime.v7_coordinator import compute_checkpoint_frontier

    values = {key: channel.get() for key, channel in channels.items() if channel.is_available()}
    frontier, _, _ = compute_checkpoint_frontier(values, summary_text=summary_text)
    if frontier.frontier_hash != intent["target_frontier_hash"]:
        return fail("frontier_mismatch", True)
    return PendingWritesProofResult(True, None, tid, True, True, frontier.frontier_hash)


class CanonicalEncodingError(ValueError):
    """The value cannot be represented by pending-output-v1."""


_ENUMS = (AgentType, TaskType, TaskStatus, ResultStatus)
_MODELS = (
    RouteDecision,
    NewRouteDecision,
    PendingTask,
    PublicCitation,
    FailureDetails,
    SpecialistResult,
    ExecutionContext,
)
_MESSAGE_FIELDS = {"content", "additional_kwargs", "response_metadata", "type", "name", "id"}


def _encode(value):
    cls = type(value)
    if value is None:
        return {"$t": "null"}
    if cls in _ENUMS:
        return {
            "$t": "enum",
            "cls": f"{cls.__module__}.{cls.__qualname__}",
            "v": _encode(value.value),
        }
    if cls is bool:
        return {"$t": "bool", "v": value}
    if cls is int:
        return {"$t": "int", "v": value}
    if cls is float:
        if not math.isfinite(value):
            raise CanonicalEncodingError("Nonfinite float")
        return {"$t": "float", "v": 0.0 if value == 0 else value}
    if cls is str:
        return {"$t": "str", "v": unicodedata.normalize("NFC", value)}
    if cls is datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise CanonicalEncodingError("Naive datetime")
        return {"$t": "datetime", "v": value.astimezone(UTC).isoformat(timespec="microseconds")}
    if cls in (list, tuple):
        return {"$t": "list", "v": [_encode(item) for item in value]}
    if cls is dict:
        normalized = {}
        for key, item in value.items():
            if type(key) is not str:
                raise CanonicalEncodingError("Non-string key")
            key = unicodedata.normalize("NFC", key)
            if key in normalized:
                raise CanonicalEncodingError("Duplicate normalized key")
            normalized[key] = item
        return {"$t": "dict", "v": [[key, _encode(normalized[key])] for key in sorted(normalized)]}
    if cls in (RemoveMessage, HumanMessage, AIMessage):
        expected = _MESSAGE_FIELDS | (
            {"tool_calls", "invalid_tool_calls", "usage_metadata"} if cls is AIMessage else set()
        )
        if set(cls.model_fields) != expected or value.model_extra:
            raise CanonicalEncodingError("Unsupported message fields")
        kind = "lc_msg"
    elif cls in _MODELS:
        if value.model_extra:
            raise CanonicalEncodingError("Unsupported model fields")
        kind = "pydantic"
    else:
        raise CanonicalEncodingError(f"Unsupported type: {cls!r}")
    return {
        "$t": kind,
        "cls": f"{cls.__module__}.{cls.__qualname__}",
        "v": _encode({key: getattr(value, key) for key in sorted(cls.model_fields)}),
    }


def encode_pending_output_v1(writes: Sequence[tuple[str, Any]]) -> tuple[str, bytes, str]:
    channels = {}
    for channel, value in writes:
        if type(channel) is not str:
            raise CanonicalEncodingError("Non-string channel")
        channel = unicodedata.normalize("NFC", channel)
        if channel in channels:
            raise CanonicalEncodingError("Duplicate normalized channel")
        channels[channel] = value
    payload = {
        "v": "pending-output-v1",
        "writes": [[key, _encode(channels[key])] for key in sorted(channels)],
    }
    text = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )
    data = text.encode("utf-8")
    return text, data, hashlib.sha256(data).hexdigest()


def pending_output_digest_v1(writes: Sequence[tuple[str, Any]]) -> str:
    return encode_pending_output_v1(writes)[2]
