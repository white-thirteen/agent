"""Pure construction of bounded model inputs and their provenance."""

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass

from langchain_core.messages import BaseMessage, HumanMessage, SystemMessage
from langchain_core.utils.function_calling import convert_to_openai_tool

from app.context.profiles import (
    TrustedContext,
    build_binding_payload,
    compute_input_hash,
)


class ContextBudgetExceeded(ValueError):
    """Mandatory input and output reservation do not fit the model window."""


class ContextHistoryBudgetExceeded(ContextBudgetExceeded):
    """Completed background requires compaction before it can be included."""


@dataclass(frozen=True)
class BuiltContext:
    messages: tuple[BaseMessage, ...]
    history_ids: tuple[str, ...]
    input_hash: str
    input_tokens: int
    count_method: str


def build_trusted_context_message(trusted_context: TrustedContext | None) -> HumanMessage | None:
    """Serialize verified backend TrustedContext into a dedicated dynamic message."""
    if trusted_context is None:
        return None
    payload = trusted_context.to_message_payload()
    if payload is None:
        return None
    return HumanMessage(
        content=json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    )


def _flatten_history(interactions: Sequence[Sequence[BaseMessage]]) -> list[BaseMessage]:
    """Flatten history interactions while preserving Human/AI/Tool roles and forbidding System."""
    flattened: list[BaseMessage] = []
    for interaction in interactions:
        for message in interaction:
            if isinstance(message, SystemMessage):
                raise ValueError("History messages cannot contain SystemMessage")
            flattened.append(message)
    return flattened


def assemble_messages(
    *,
    mandatory: Sequence[BaseMessage],
    history: Sequence[Sequence[BaseMessage]] = (),
    trusted_context: TrustedContext | None = None,
) -> list[BaseMessage]:
    """Assemble final ordered messages without mutating inputs or escalating history roles."""
    trusted_msg = build_trusted_context_message(trusted_context)
    history_msgs = _flatten_history(history)
    if not trusted_msg and not history_msgs:
        return list(mandatory)
    index = 1 if mandatory and isinstance(mandatory[0], SystemMessage) else 0
    middle: list[BaseMessage] = []
    if trusted_msg is not None:
        middle.append(trusted_msg)
    middle.extend(history_msgs)
    return [*mandatory[:index], *middle, *mandatory[index:]]


class ContextBuilder:
    """Build inputs without reading storage, invoking models, or changing graph state.

    History is supplied as complete interactions in chronological order; each item
    is a sequence of public messages whose original roles (Human/AI/Tool) are preserved.
    The newest interactions receive priority.
    """

    def __init__(self, *, token_counter: Callable, count_method: str):
        self._count = token_counter
        self._method = count_method

    def build(
        self,
        *,
        mandatory: Sequence[BaseMessage],
        history: Sequence[Sequence[BaseMessage]],
        window_tokens: int,
        output_tokens: int,
        tools: Sequence = (),
        schema=None,
        trusted_context: TrustedContext | None = None,
        binding: Mapping[str, object] | None = None,
    ) -> BuiltContext:
        if window_tokens <= 0 or not 0 < output_tokens < window_tokens or (schema and tools):
            raise ValueError("Invalid model budget or schema")
        definitions = [convert_to_openai_tool(tool) for tool in tools]
        if schema is not None:
            definitions.append(convert_to_openai_tool(schema))
        schema_text = json.dumps(
            definitions, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        )

        def count(messages):
            # The tool definitions are counted in addition to all actual messages.
            return self._count([*messages, SystemMessage(content=schema_text)])

        base_messages = assemble_messages(
            mandatory=mandatory, history=(), trusted_context=trusted_context
        )
        limit = window_tokens - output_tokens
        if count(base_messages) > limit:
            raise ContextBudgetExceeded("Mandatory model input exceeds budget")
        chosen: list[Sequence[BaseMessage]] = []
        for interaction in reversed(history):
            candidate = [interaction, *chosen]
            candidate_messages = assemble_messages(
                mandatory=mandatory, history=candidate, trusted_context=trusted_context
            )
            if count(candidate_messages) > limit:
                raise ContextHistoryBudgetExceeded("History requires compression")
            chosen = candidate
        messages = assemble_messages(
            mandatory=mandatory, history=chosen, trusted_context=trusted_context
        )
        effective_binding = (
            binding
            if binding is not None
            else build_binding_payload(tools=tools, schema=schema)
        )
        return BuiltContext(
            tuple(messages),
            tuple(m.id for interaction in chosen for m in interaction if m.id),
            compute_input_hash(messages, binding=effective_binding),
            count(messages),
            self._method,
        )
