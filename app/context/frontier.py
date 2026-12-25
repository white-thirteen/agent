"""Canonical public-history frontier; no persistence or runtime side effects."""

import hashlib
import json
import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from langchain_core.messages import AIMessage, HumanMessage

HISTORY_FRONTIER_VERSION = "history-frontier-v2"


def _is_sequence(value):
    return isinstance(value, Sequence) and not isinstance(
        value, (str, bytes, bytearray, memoryview)
    )


def normalize_nfc(value):
    """Normalize JSON-like values, rejecting collisions at every mapping depth."""
    if isinstance(value, str):
        return unicodedata.normalize("NFC", value)
    if isinstance(value, Mapping):
        result = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise ValueError("Mapping keys must be strings")
            key = unicodedata.normalize("NFC", key)
            if key in result:
                raise ValueError("NFC key collision")
            result[key] = normalize_nfc(item)
        return result
    if isinstance(value, (list, tuple)):
        return [normalize_nfc(item) for item in value]
    return value


def compute_summary_content_hash(summary_text):
    if not isinstance(summary_text, str):
        raise ValueError("Invalid summary text")
    return hashlib.sha256(normalize_nfc(summary_text).encode("utf-8")).hexdigest()


def _message(message):
    if isinstance(message, Mapping):
        item = normalize_nfc(message)
        if set(item) != {"id", "role", "content"}:
            raise ValueError("Invalid message fields")
    else:
        if type(message) not in (HumanMessage, AIMessage):
            raise ValueError("Invalid message type")
        if type(message) is AIMessage and (message.tool_calls or message.invalid_tool_calls):
            raise ValueError("Tool calls are not public history")
        item = normalize_nfc(
            {
                "id": message.id,
                "role": "human" if type(message) is HumanMessage else "ai",
                "content": message.content,
            }
        )
    if (
        any(type(item[key]) is not str for key in ("id", "role", "content"))
        or not item["id"]
        or item["role"] not in ("human", "ai")
    ):
        raise ValueError("Invalid message values")
    return item


@dataclass(frozen=True)
class HistoryFrontier:
    version: str
    epoch_id: int
    summary_id: str | None
    summary_content_hash: str | None
    canonical_json: str
    canonical_bytes: bytes
    frontier_hash: str


def compute_history_frontier(
    interactions, *, epoch_id=0, summary_id=None, summary_text=None, summary_content_hash=None
):
    """Validate complete interactions and compute their canonical digest."""
    if not _is_sequence(interactions):
        raise ValueError("Interactions must be a sequence")
    if type(epoch_id) is not int or epoch_id < 0:
        raise ValueError("Invalid epoch")
    if epoch_id == 0:
        if any(value is not None for value in (summary_id, summary_text, summary_content_hash)):
            raise ValueError("Epoch zero cannot have summary")
    else:
        if not isinstance(summary_id, str) or not summary_id:
            raise ValueError("Summary ID required")
        summary_id = normalize_nfc(summary_id)
        if summary_text is not None:
            digest = compute_summary_content_hash(summary_text)
            if summary_content_hash is not None and summary_content_hash != digest:
                raise ValueError("Summary hash mismatch")
            summary_content_hash = digest
        if not isinstance(summary_content_hash, str) or not re.fullmatch(
            r"[0-9a-f]{64}", summary_content_hash
        ):
            raise ValueError("Invalid summary hash")
    groups = []
    seen = set()
    for group in interactions:
        if not _is_sequence(group):
            raise ValueError("Interaction must be a sequence")
        items = [_message(message) for message in group]
        if not items or items[0]["role"] != "human" or items[-1]["role"] != "ai":
            raise ValueError("Incomplete interaction")
        for item in items:
            if item["id"] in seen:
                raise ValueError("Duplicate message ID")
            seen.add(item["id"])
        groups.append(items)
    payload = normalize_nfc(
        {
            "epoch_id": epoch_id,
            "interactions": groups,
            "summary_content_hash": summary_content_hash,
            "summary_id": summary_id,
            "version": HISTORY_FRONTIER_VERSION,
        }
    )
    encoded = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )
    data = encoded.encode("utf-8")
    return HistoryFrontier(
        HISTORY_FRONTIER_VERSION,
        epoch_id,
        summary_id,
        summary_content_hash,
        encoded,
        data,
        hashlib.sha256(data).hexdigest(),
    )


def serialize_history_frontier(interactions, **kwargs):
    """Return canonical UTF-8 bytes for the validated frontier."""
    return compute_history_frontier(interactions, **kwargs).canonical_bytes


def group_completed_interactions(messages, public_message_metadata, *, excluded_message_ids=()):
    """Mirror runtime extraction: skip invalid messages and incomplete task groups.

    The frontier serializer separately rejects incomplete groups and duplicate IDs.
    """
    if not _is_sequence(messages) or isinstance(messages, Mapping):
        raise ValueError("Messages must be a sequence")
    if not isinstance(public_message_metadata, Mapping):
        raise ValueError("Metadata must be a mapping")
    normalize_nfc(public_message_metadata)  # Validate collisions without changing lookup semantics.
    excluded = set(excluded_message_ids)
    groups = []
    for message in messages:
        if message.id in excluded:
            continue
        item = public_message_metadata.get(message.id)
        if not isinstance(item, Mapping) or item.get("task_status") not in (
            "completed",
            "rejected",
        ):
            continue
        try:
            _message(message)
        except (ValueError, TypeError):
            continue
        task_id = item.get("task_id")
        # Runtime currently checks truthiness only; align its extraction in Task 3.4.
        if type(task_id) is not str or not task_id:
            continue
        task_id = normalize_nfc(task_id)
        if not groups or groups[-1][0] != task_id:
            groups.append((task_id, []))
        groups[-1][1].append(type(message)(content=message.content, id=message.id))
    return tuple(
        tuple(group)
        for _, group in groups
        if type(group[0]) is HumanMessage and type(group[-1]) is AIMessage
    )
