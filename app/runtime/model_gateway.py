"""Serial model calls with task-owned immutable usage and bounded provider attempts.

Callers must collect the returned snapshot before the next call for the same task.
This gateway owns neither Run timing nor tool execution and keeps no request state.
"""

import asyncio
import logging
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Literal, Protocol

import openai
from langchain_core.messages import AIMessage
from langchain_core.tools import BaseTool
from pydantic import BaseModel

from app.agents.types import AgentType

logger = logging.getLogger(__name__)
STRUCTURED_METHOD = "function_calling"


@dataclass(frozen=True, slots=True)
class ModelCallLimits:
    max_attempts: int
    timeout_seconds: float
    max_retries: int


@dataclass(frozen=True, slots=True)
class ModelCallUsage:
    model_attempts: int = 0


@dataclass(frozen=True, slots=True)
class ModelCallContext:
    run_id: str
    task_id: str
    agent_type: AgentType
    deadline_monotonic: float | None = None
    on_attempt: Callable[[ModelCallUsage], None] | None = None
    before_attempt: Callable | None = None
    remaining_call_seconds: Callable[[], float] | None = None
    on_provider_call: Callable[[], None] | None = None
    history: tuple = ()
    on_context_view: Callable[[dict], None] | None = None
    on_context_usage: Callable | None = None
    on_compact: Callable | None = None
    current_usage: Callable | None = None
    prevalidated_summary: bool = False
    reserved_attempts: int = 0
    max_call_attempts: int | None = None
    node_id: str | None = None
    prompt_profile: object | None = None
    trusted_context: object | None = None
    context_epoch: int | None = None
    context_ref: Mapping[str, object] | None = None
    adoption_status: Literal["none", "planned", "adopted", "override_active"] | None = None
    active_override_id: str | None = None
    current_override_id: Callable[[], str | None] | None = None

    def __post_init__(self):
        if self.reserved_attempts < 0 or (
            self.max_call_attempts is not None and self.max_call_attempts < 1
        ):
            raise ValueError("Invalid call attempt bounds")


class MaintenanceBudget(Protocol):
    """Durable reservations are consumed even if the process dies during a call."""

    async def reserve_attempt(self, maintenance_id: str) -> str: ...

    async def record_attempt(
        self, maintenance_id: str, attempt_id: str, usage: "UsageReport"
    ) -> None: ...


@dataclass(frozen=True, slots=True)
class MaintenanceCallContext:
    maintenance_id: str
    budget: MaintenanceBudget
    deadline_monotonic: float
    max_output_tokens: int

    def __post_init__(self):
        if self.deadline_monotonic > time.monotonic() + 30 or self.max_output_tokens <= 0:
            raise ValueError("Invalid maintenance budget")


@dataclass(frozen=True, slots=True)
class UsageReport:
    input_tokens: int | None
    output_tokens: int | None
    total_tokens: int | None
    status: Literal["known", "estimated", "unknown"]
    estimation_method: str | None = None


@dataclass(frozen=True, slots=True)
class ModelCallResult:
    message: AIMessage
    parsed: BaseModel | None
    usage: UsageReport
    model_usage: ModelCallUsage


class ModelCallError(RuntimeError):
    """Safe provider/output failure, carrying even unsuccessful attempt consumption."""

    def __init__(self, code: str, *, model_usage: ModelCallUsage, usage: UsageReport):
        super().__init__(code)
        self.code = code
        self.model_usage = model_usage
        self.usage = usage


def _token_usage(message: AIMessage | None) -> UsageReport:
    metadata = message.usage_metadata if message is not None else None
    if metadata is None and message is not None:
        tokens = message.response_metadata.get("token_usage") or {}
        metadata = {
            "input_tokens": tokens.get("prompt_tokens"),
            "output_tokens": tokens.get("completion_tokens"),
            "total_tokens": tokens.get("total_tokens"),
        }
    values = [
        (metadata or {}).get(field) for field in ("input_tokens", "output_tokens", "total_tokens")
    ]
    return UsageReport(*values, status="known" if all(v is not None for v in values) else "unknown")


def _provider_cache_tokens(message: AIMessage | None) -> tuple[int, int, int] | None:
    """Read the provider's reported input split without inferring missing counts."""
    tokens = message.response_metadata.get("token_usage") if message is not None else None
    if not isinstance(tokens, Mapping):
        return None
    hit = tokens.get("prompt_cache_hit_tokens")
    miss = tokens.get("prompt_cache_miss_tokens")
    total = tokens.get("prompt_tokens")
    if any(type(count) is not int or count < 0 for count in (hit, miss, total)):
        return None
    if hit + miss == total:
        return hit, miss, total
    return None


def _sum_usage(reports: list[UsageReport]) -> UsageReport:
    totals = []
    for field in ("input_tokens", "output_tokens", "total_tokens"):
        values = [getattr(report, field) for report in reports]
        totals.append(
            sum(values) if values and all(value is not None for value in values) else None
        )
    status = (
        "unknown"
        if not reports or any(report.status == "unknown" for report in reports)
        else "estimated"
        if any(report.status == "estimated" for report in reports)
        else "known"
    )
    return UsageReport(*totals, status=status)


def _resolve_model_identity(model) -> str | None:
    """Extract stable configured model name from a LangChain chat model when available."""
    for attr in ("model_name", "model"):
        value = getattr(model, attr, None)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


_SAFE_METADATA_KEYS = (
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
)
_BOUNDARY_KEYS = (
    "static_system_messages",
    "has_trusted_context",
    "has_epoch_summary",
    "history_interaction_count",
    "history_messages",
    "dynamic_tail_messages",
    "total_messages",
)


def _safe_langsmith_context_metadata(view: Mapping[str, object]) -> dict[str, object]:
    """Attach only approved, content-free context observations to a trace."""
    from app.runtime.context import sanitize_context_ref

    result = {key: view[key] for key in _SAFE_METADATA_KEYS if key in view}
    if "context_ref" in result:
        result["context_ref"] = sanitize_context_ref(result["context_ref"])
    if "context_boundary" in result:
        boundary = result["context_boundary"]
        result["context_boundary"] = (
            {
                key: boundary[key]
                for key in _BOUNDARY_KEYS
                if key in boundary and type(boundary[key]) in (int, bool)
            }
            if isinstance(boundary, Mapping)
            else None
        )
    return result


class ModelGateway:
    def __init__(
        self,
        model,
        limits: ModelCallLimits,
        *,
        context_window=None,
        output_reserve=None,
        require_context_limits=False,
        prompt_profiles=None,
    ):
        self._model = model
        self._limits = limits
        self._context_window = context_window
        self._output_reserve = output_reserve
        self._require_context_limits = require_context_limits
        self._prompt_profiles = prompt_profiles

    def resolve_prompt_profile(self, node_id: str):
        if self._prompt_profiles is None:
            from app.context.profiles import default_prompt_profile_registry

            self._prompt_profiles = default_prompt_profile_registry()
        return self._prompt_profiles.resolve(node_id)

    @property
    def limits(self) -> ModelCallLimits:
        return self._limits

    async def _build_input(
        self,
        messages,
        *,
        context,
        model_usage,
        tools=(),
        schema=None,
        structured_method: str | None = None,
        include_raw: bool | None = None,
        max_output_tokens: int | None = None,
        temperature: float | None = None,
    ):
        from langchain_core.messages import HumanMessage, SystemMessage
        from langchain_core.messages.utils import count_tokens_approximately

        from app.context.builder import (
            ContextBudgetExceeded,
            ContextBuilder,
            ContextHistoryBudgetExceeded,
            assemble_messages,
        )
        from app.context.frontier import compute_history_frontier
        from app.context.profiles import (
            TrustedContext,
            build_binding_payload,
            compute_input_hash,
            compute_prefix_fingerprint,
            compute_static_binding_hash,
            compute_user_context_hash,
        )
        from app.runtime.context import sanitize_context_ref

        if context.trusted_context is not None and not isinstance(
            context.trusted_context, TrustedContext
        ):
            raise TypeError("ModelCallContext.trusted_context must be a TrustedContext or None")

        profile = context.prompt_profile
        if profile is None and context.node_id is not None:
            profile = self.resolve_prompt_profile(context.node_id)

        effective_history = (
            () if profile is not None and profile.history_scope == "none" else context.history
        )
        sanitized_ref = sanitize_context_ref(context.context_ref)

        def summary_parts(history):
            if history and len(history[0]) == 1:
                first = history[0][0]
                if (
                    isinstance(first, HumanMessage)
                    and isinstance(first.id, str)
                    and first.id.startswith("summary:")
                ):
                    return first.id[len("summary:") :], first.content, history[1:]
            return None, None, history

        def render_epoch(history):
            summary_id, _, _ = summary_parts(history)
            if context.context_epoch is None or summary_id is None:
                return None
            if sanitized_ref and sanitized_ref["summary_id"] == summary_id:
                return sanitized_ref["revision"]
            return context.context_epoch if context.context_epoch >= 1 else 1

        compacted = False
        compacted_history = ()
        model_name = _resolve_model_identity(self._model)
        binding = build_binding_payload(
            model_profile=profile.model_profile if profile is not None else None,
            model_name=model_name,
            toolset_version=profile.toolset_version if profile is not None else None,
            output_schema_version=profile.output_schema_version if profile is not None else None,
            tools=tools,
            schema=schema,
            structured_method=structured_method,
            include_raw=include_raw,
            max_output_tokens=max_output_tokens,
            temperature=temperature,
        )

        if context.prevalidated_summary:
            final_messages = assemble_messages(
                mandatory=messages,
                history=(),
                trusted_context=context.trusted_context,
            )
            history_ids: list[str] = []
            input_tokens = None
            count_status = "unknown"
            count_method = None
            input_hash = compute_input_hash(final_messages, binding=binding)
        elif self._context_window is None or self._output_reserve is None:
            if self._require_context_limits:
                raise ModelCallError(
                    "context_budget_unavailable",
                    model_usage=model_usage,
                    usage=UsageReport(None, None, None, "unknown"),
                )
            final_messages = assemble_messages(
                mandatory=messages,
                history=effective_history,
                trusted_context=context.trusted_context,
                epoch_id=render_epoch(effective_history),
            )
            history_ids = [m.id for interaction in effective_history for m in interaction if m.id]
            input_tokens = None
            count_status = "unknown"
            count_method = None
            input_hash = compute_input_hash(final_messages, binding=binding)
        else:
            builder = ContextBuilder(
                token_counter=count_tokens_approximately, count_method="langchain_approximate"
            )

            def build(history):
                return builder.build(
                    mandatory=messages,
                    history=history,
                    tools=tools,
                    schema=schema,
                    window_tokens=self._context_window,
                    output_tokens=self._output_reserve,
                    trusted_context=context.trusted_context,
                    binding=binding,
                    epoch_id=render_epoch(history),
                )

            try:
                result = build(effective_history)
            except ContextHistoryBudgetExceeded:
                if context.on_compact is None:
                    raise ModelCallError(
                        "context_budget_exceeded",
                        model_usage=model_usage,
                        usage=UsageReport(None, None, None, "unknown"),
                    ) from None
                compacted_history = await context.on_compact(context)
                compacted = True
                try:
                    result = build(compacted_history)
                except ContextBudgetExceeded:
                    raise ModelCallError(
                        "context_budget_exceeded",
                        model_usage=context.current_usage(),
                        usage=UsageReport(None, None, None, "unknown"),
                    ) from None
            except ContextBudgetExceeded:
                raise ModelCallError(
                    "context_budget_exceeded",
                    model_usage=model_usage,
                    usage=UsageReport(None, None, None, "unknown"),
                ) from None
            final_messages = list(result.messages)
            history_ids = list(result.history_ids)
            input_tokens = result.input_tokens
            count_status = "estimated"
            count_method = result.count_method
            input_hash = result.input_hash

        consumes_history = not context.prevalidated_summary and not (
            profile is not None and profile.history_scope == "none"
        )
        included_history = (
            (compacted_history if compacted else effective_history) if consumes_history else ()
        )
        summary_id, summary_text, regular = summary_parts(included_history)
        has_summary = summary_id is not None
        if not consumes_history:
            observed_epoch = context.context_epoch
        elif has_summary:
            observed_epoch = (
                sanitized_ref["revision"]
                if sanitized_ref and sanitized_ref["summary_id"] == summary_id
                else context.context_epoch
                if isinstance(context.context_epoch, int) and context.context_epoch >= 1
                else 1
            )
        else:
            observed_epoch = 0
        frontier_hash = frontier_version = None
        if consumes_history:
            try:
                frontier = compute_history_frontier(
                    regular,
                    epoch_id=observed_epoch,
                    summary_id=summary_id,
                    summary_text=summary_text,
                )
                frontier_hash, frontier_version = frontier.frontier_hash, frontier.version
            except (ValueError, TypeError):
                pass
        override_id = (
            context.current_override_id() if context.current_override_id else None
        ) or context.active_override_id
        status = (
            "override_active"
            if compacted or override_id is not None
            else context.adoption_status
            if context.adoption_status is not None
            else "adopted"
            if sanitized_ref is not None or has_summary
            else "none"
        )
        has_sys = bool(final_messages and isinstance(final_messages[0], SystemMessage))
        history_msg_count = sum(len(group) for group in regular)
        boundary = {
            "static_system_messages": 1 if has_sys else 0,
            "has_trusted_context": bool(
                context.trusted_context is not None
                and context.trusted_context.has_dynamic_payload()
            ),
            "has_epoch_summary": has_summary,
            "history_interaction_count": len(regular),
            "history_messages": history_msg_count,
            "dynamic_tail_messages": max(0, len(messages) - (1 if has_sys else 0)),
            "total_messages": len(final_messages),
        }
        view: dict[str, object] = {
            "history_frontier_hash": frontier_hash,
            "history_frontier_version": frontier_version,
            "context_epoch": observed_epoch,
            "context_ref": sanitized_ref,
            "adoption_status": status,
            "active_override_id": override_id,
            "has_epoch_summary": has_summary,
            "epoch_summary_id": summary_id,
            "history_interaction_count": len(regular),
            "history_message_count": history_msg_count,
            "context_boundary": boundary,
            "input_hash": input_hash,
            "static_binding_hash": compute_static_binding_hash(
                model_profile=profile.model_profile if profile is not None else None,
                model_name=model_name,
                toolset_version=profile.toolset_version if profile is not None else None,
                output_schema_version=(
                    profile.output_schema_version if profile is not None else None
                ),
                tools=tools,
                schema=schema,
                structured_method=structured_method,
                include_raw=include_raw,
                max_output_tokens=max_output_tokens,
                temperature=temperature,
            ),
            "user_context_hash": compute_user_context_hash(context.trusted_context),
            "history_ids": history_ids,
            "input_tokens": input_tokens,
            "count_status": count_status,
            "count_method": count_method,
        }
        if profile is not None:
            has_sys = bool(final_messages and isinstance(final_messages[0], SystemMessage))
            sys_prompt = (
                final_messages[0].content
                if has_sys and isinstance(final_messages[0].content, str)
                else None
            )
            fp = compute_prefix_fingerprint(
                profile,
                system_prompt=sys_prompt,
                has_system_prompt=has_sys,
                model_name=model_name,
                tools=tools,
                schema=schema,
                structured_method=structured_method,
                include_raw=include_raw,
                max_output_tokens=max_output_tokens,
                temperature=temperature,
                trusted_context=context.trusted_context,
            )
            view.update(
                {
                    "node_id": fp.node_id,
                    "node_profile_version": fp.node_profile_version,
                    "static_prefix_hash": fp.static_prefix_hash,
                    "static_binding_hash": fp.static_binding_hash,
                    "user_context_hash": fp.user_context_hash,
                    "history_scope": profile.history_scope,
                }
            )
        if consumes_history and count_status == "estimated":
            view["compaction_base_tokens"] = result.stable_input_tokens
            view["compaction_input_budget"] = self._context_window - self._output_reserve
        return final_messages, view

    async def invoke(
        self,
        messages,
        *,
        context: ModelCallContext | MaintenanceCallContext,
        model_usage: ModelCallUsage,
        tools: Sequence[BaseTool | dict] = (),
        max_output_tokens: int | None = None,
    ) -> ModelCallResult:
        context_view = None
        if isinstance(context, MaintenanceCallContext):
            if tools or context.max_output_tokens <= 0:
                raise ValueError("Invalid maintenance model call")
            runnable = self._model.bind(max_tokens=context.max_output_tokens, temperature=0)
        else:
            if max_output_tokens is not None and max_output_tokens <= 0:
                raise ValueError("Invalid model output limit")
            effective_max_tokens = (
                self._output_reserve if max_output_tokens is None else max_output_tokens
            )
            effective_temp = 0 if context.prevalidated_summary else None
            messages, context_view = await self._build_input(
                messages,
                context=context,
                model_usage=model_usage,
                tools=tools,
                max_output_tokens=effective_max_tokens,
                temperature=effective_temp,
            )
            if context.current_usage:
                model_usage = context.current_usage()
            runnable = self._model.bind_tools(tools) if tools else self._model
            options = {}
            if effective_max_tokens is not None:
                options["max_tokens"] = effective_max_tokens
            if context.prevalidated_summary:
                options["temperature"] = 0
            if options:
                runnable = runnable.bind(**options)
        return await self._call_recorded(
            runnable,
            messages,
            context=context,
            model_usage=model_usage,
            structured=False,
            context_view=context_view,
        )

    async def invoke_structured(
        self,
        messages,
        *,
        schema: type[BaseModel],
        context: ModelCallContext,
        model_usage: ModelCallUsage,
    ) -> ModelCallResult:
        effective_max_tokens = self._output_reserve if self._output_reserve else None
        messages, context_view = await self._build_input(
            messages,
            context=context,
            model_usage=model_usage,
            schema=schema,
            structured_method=STRUCTURED_METHOD,
            include_raw=True,
            max_output_tokens=effective_max_tokens,
        )
        if context.current_usage:
            model_usage = context.current_usage()
        runnable = self._model.with_structured_output(
            schema,
            method=STRUCTURED_METHOD,
            include_raw=True,
            **({"max_tokens": self._output_reserve} if self._output_reserve else {}),
        )
        return await self._call_recorded(
            runnable,
            messages,
            context=context,
            model_usage=model_usage,
            structured=True,
            context_view=context_view,
        )

    async def _call_recorded(
        self, runnable, messages, *, context, model_usage, structured, context_view=None
    ):
        try:
            result = await self._call(
                runnable,
                messages,
                context=context,
                model_usage=model_usage,
                structured=structured,
                context_view=context_view,
            )
        except ModelCallError as error:
            if isinstance(context, ModelCallContext) and context.on_context_usage:
                context.on_context_usage(error.usage)
            raise
        if isinstance(context, ModelCallContext) and context.on_context_usage:
            context.on_context_usage(result.usage)
        return result

    async def _call(
        self, runnable, messages, *, context, model_usage, structured, context_view=None
    ):
        reports = []
        current = model_usage
        maintenance = isinstance(context, MaintenanceCallContext)
        initial_attempts = current.model_attempts
        max_retries_for_call = self._limits.max_retries
        view_emitted = False
        if not maintenance and context.max_call_attempts is not None:
            max_retries_for_call = min(max_retries_for_call, max(0, context.max_call_attempts - 1))
        for retry in range(max_retries_for_call + 1):
            limit = (
                min(self._limits.max_attempts, 2)
                if maintenance
                else max(0, self._limits.max_attempts - context.reserved_attempts)
            )
            if not maintenance and context.max_call_attempts is not None:
                limit = min(limit, initial_attempts + context.max_call_attempts)
            deadline = context.deadline_monotonic
            remaining = deadline - time.monotonic() if deadline is not None else None
            if current.model_attempts >= limit or (remaining is not None and remaining <= 0):
                raise ModelCallError(
                    "model_limit_exceeded",
                    model_usage=current,
                    usage=_sum_usage(reports),
                )
            if maintenance:
                attempt_id = await context.budget.reserve_attempt(context.maintenance_id)
            current = ModelCallUsage(current.model_attempts + 1)
            if not maintenance and context.before_attempt is not None:
                await context.before_attempt(current)
            if not maintenance and context.on_attempt is not None:
                context.on_attempt(current)
            # Persistence and input preparation consume the same Run deadline.
            # Recheck after the durable attempt reservation, including on retries.
            remaining = deadline - time.monotonic() if deadline is not None else None
            if not maintenance and context.remaining_call_seconds is not None:
                scoped = context.remaining_call_seconds()
                remaining = min(remaining, scoped) if remaining is not None else scoped
            if remaining is not None and remaining <= 0:
                raise ModelCallError(
                    "model_limit_exceeded", model_usage=current, usage=_sum_usage(reports)
                )
            if maintenance:
                logger.info(
                    "Model maintenance attempt id=%s attempt=%s",
                    context.maintenance_id,
                    current.model_attempts,
                )
            else:
                logger.info(
                    "Model attempt task_id=%s run_id=%s agent=%s attempt=%s",
                    context.task_id,
                    context.run_id,
                    context.agent_type.value,
                    current.model_attempts,
                )
            try:
                # Logging and other local work also consume the granted time.
                remaining = deadline - time.monotonic() if deadline is not None else None
                if not maintenance and context.remaining_call_seconds is not None:
                    scoped = context.remaining_call_seconds()
                    remaining = min(remaining, scoped) if remaining is not None else scoped
                if remaining is not None and remaining <= 0:
                    raise ModelCallError(
                        "model_limit_exceeded", model_usage=current, usage=_sum_usage(reports)
                    )
                timeout_seconds = (
                    min(self._limits.timeout_seconds, remaining)
                    if remaining is not None
                    else self._limits.timeout_seconds
                )
                async with asyncio.timeout(timeout_seconds):
                    if not maintenance and not view_emitted and context_view is not None:
                        if context.on_context_view is not None:
                            context.on_context_view(context_view)
                        try:
                            from langsmith.run_helpers import get_current_run_tree

                            if rt := get_current_run_tree():
                                rt.metadata.update(_safe_langsmith_context_metadata(context_view))
                        except Exception:
                            pass
                        view_emitted = True
                    if not maintenance and context.on_provider_call is not None:
                        context.on_provider_call()
                    provider_started = time.monotonic()
                    output = await runnable.ainvoke(messages)
            except (TimeoutError, openai.APIError) as error:
                reports.append(_token_usage(None))
                if maintenance:
                    await context.budget.record_attempt(
                        context.maintenance_id, attempt_id, reports[-1]
                    )
                timeout = isinstance(error, (TimeoutError, openai.APITimeoutError))
                retryable = (
                    timeout
                    or isinstance(
                        error,
                        (
                            openai.APIConnectionError,
                            openai.RateLimitError,
                        ),
                    )
                    or isinstance(error, openai.APIStatusError)
                    and error.status_code >= 500
                )
                if retryable and retry < max_retries_for_call:
                    await asyncio.sleep(0.1)
                    continue
                raise ModelCallError(
                    "model_timeout" if timeout else "model_unavailable",
                    model_usage=current,
                    usage=_sum_usage(reports),
                ) from None

            message = output.get("raw") if structured else output
            raw_message = message if isinstance(message, AIMessage) else None
            report = _token_usage(raw_message)
            reports.append(report)
            cache_tokens = _provider_cache_tokens(raw_message)
            if cache_tokens is not None:
                if maintenance:
                    association = ("maintenance_id", context.maintenance_id, "maintenance", None)
                else:
                    association = (
                        "run_id",
                        context.run_id,
                        context.agent_type.value,
                        (context_view or {}).get("node_id", context.node_id),
                    )
                logger.info(
                    "Model cache usage %s=%s agent=%s node=%s attempt=%s "
                    "cache_hit_tokens=%s cache_miss_tokens=%s input_tokens=%s "
                    "output_tokens=%s elapsed_ms=%.1f",
                    *association,
                    current.model_attempts,
                    *cache_tokens,
                    report.output_tokens if type(report.output_tokens) is int else None,
                    (time.monotonic() - provider_started) * 1000,
                )
            if maintenance:
                await context.budget.record_attempt(context.maintenance_id, attempt_id, reports[-1])
            parsed = output.get("parsed") if structured else None
            if (
                not isinstance(message, AIMessage)
                or structured
                and (output.get("parsing_error") is not None or not isinstance(parsed, BaseModel))
            ):
                raise ModelCallError(
                    "model_output_invalid",
                    model_usage=current,
                    usage=_sum_usage(reports),
                )
            return ModelCallResult(message, parsed, _sum_usage(reports), current)
