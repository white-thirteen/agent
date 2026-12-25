"""Controlled provider attempts, native tools, structured parsing and token accounting."""

import asyncio

import httpx
import openai
import pytest
from langchain_core.messages import AIMessage
from pydantic import BaseModel

from app.agents.types import AgentType
from app.runtime.model_gateway import (
    ModelCallContext,
    ModelCallError,
    ModelCallLimits,
    ModelCallUsage,
    ModelGateway,
)

CONTEXT = ModelCallContext("run-1", "task-1", AgentType.SUPERVISOR)


class Answer(BaseModel):
    answer: str


class ControlledModel:
    def __init__(self, outputs):
        self.outputs = iter(outputs)
        self.calls = 0
        self.bindings = []

    def bind_tools(self, tools):
        self.bindings.append(tuple(tools))
        return self

    def with_structured_output(self, schema, **kwargs):
        assert schema is Answer
        assert kwargs == {"method": "function_calling", "include_raw": True}
        return self

    async def ainvoke(self, messages):
        self.calls += 1
        output = next(self.outputs)
        if isinstance(output, BaseException):
            raise output
        if callable(output):
            return await output()
        return output


def known_message(**kwargs):
    return AIMessage(
        content="ready",
        usage_metadata={
            "input_tokens": 3,
            "output_tokens": 2,
            "total_tokens": 5,
        },
        **kwargs,
    )


async def test_native_calls_and_structured_raw_usage_are_preserved(caplog):
    caplog.set_level("INFO", logger="app.runtime.model_gateway")
    message = known_message(
        tool_calls=[{"name": "lookup", "args": {"id": "1"}, "id": "call-1"}],
        response_metadata={
            "token_usage": {
                "prompt_tokens": 3,
                "prompt_cache_hit_tokens": 0,
                "prompt_cache_miss_tokens": 3,
                "ignored": "private-provider-data",
            },
        },
    )
    model = ControlledModel(
        [message, {"raw": message, "parsed": Answer(answer="ok"), "parsing_error": None}]
    )
    gateway = ModelGateway(model, ModelCallLimits(8, 1, 1))
    first = await gateway.invoke(
        [], context=CONTEXT, model_usage=ModelCallUsage(), tools=[{"name": "a"}]
    )
    assert first.message is message
    assert first.message.tool_calls[0]["id"] == "call-1"
    second = await gateway.invoke_structured(
        [], schema=Answer, context=CONTEXT, model_usage=first.model_usage
    )
    assert second.parsed == Answer(answer="ok")
    assert second.usage.total_tokens == 5
    assert second.usage.status == "known"
    assert second.model_usage.model_attempts == 2
    assert caplog.text.count("cache_hit_tokens=0 cache_miss_tokens=3 input_tokens=3") == 2
    assert "private-provider-data" not in caplog.text


@pytest.mark.parametrize("hit", [None, True, 3])
async def test_missing_or_invalid_cache_counts_are_not_reported(caplog, hit):
    caplog.set_level("INFO", logger="app.runtime.model_gateway")
    message = known_message(
        response_metadata={
            "token_usage": {
                "prompt_tokens": 3,
                "prompt_cache_hit_tokens": hit,
                "prompt_cache_miss_tokens": 2,
            },
        }
    )
    result = await ModelGateway(ControlledModel([message]), ModelCallLimits(1, 1, 0)).invoke(
        [], context=CONTEXT, model_usage=ModelCallUsage()
    )
    assert result.usage.input_tokens == 3
    assert "Model cache usage" not in caplog.text


async def test_retry_consumes_task_budget_and_failed_tokens_remain_unknown():
    error = openai.APIConnectionError(request=httpx.Request("POST", "https://provider.invalid"))
    model = ControlledModel([error, known_message()])
    gateway = ModelGateway(model, ModelCallLimits(2, 1, 1))
    result = await gateway.invoke([], context=CONTEXT, model_usage=ModelCallUsage())
    assert result.model_usage.model_attempts == 2
    assert result.usage.total_tokens is None
    assert result.usage.status == "unknown"
    with pytest.raises(ModelCallError) as failure:
        await gateway.invoke([], context=CONTEXT, model_usage=result.model_usage)
    assert failure.value.code == "model_limit_exceeded"
    assert model.calls == 2


async def test_timeout_authentication_and_parse_failures_have_safe_snapshots():
    async def slow():
        await asyncio.sleep(1)

    model = ControlledModel([slow])
    gateway = ModelGateway(model, ModelCallLimits(8, 0.01, 0))
    with pytest.raises(ModelCallError) as timeout:
        await gateway.invoke([], context=CONTEXT, model_usage=ModelCallUsage(3))
    assert timeout.value.code == "model_timeout"
    assert timeout.value.model_usage.model_attempts == 4
    response = httpx.Response(401, request=httpx.Request("POST", "https://provider.invalid"))
    model = ControlledModel(
        [openai.AuthenticationError("private-provider-body", response=response, body=None)]
    )
    gateway = ModelGateway(model, ModelCallLimits(8, 1, 1))
    with pytest.raises(ModelCallError) as auth:
        await gateway.invoke([], context=CONTEXT, model_usage=ModelCallUsage())
    assert auth.value.code == "model_unavailable"
    assert "private-provider-body" not in str(auth.value)
    assert model.calls == 1
    model = ControlledModel(
        [{"raw": known_message(), "parsed": None, "parsing_error": ValueError("private")}]
    )
    gateway = ModelGateway(model, ModelCallLimits(8, 1, 1))
    with pytest.raises(ModelCallError) as invalid:
        await gateway.invoke_structured(
            [], schema=Answer, context=CONTEXT, model_usage=ModelCallUsage()
        )
    assert invalid.value.code == "model_output_invalid"
    assert invalid.value.usage.total_tokens == 5
    assert model.calls == 1


async def test_cancellation_and_programming_errors_propagate():
    for error in (asyncio.CancelledError(), TypeError("programming error")):
        gateway = ModelGateway(ControlledModel([error]), ModelCallLimits(8, 1, 1))
        with pytest.raises(type(error)):
            await gateway.invoke([], context=CONTEXT, model_usage=ModelCallUsage())


async def test_partial_usage_and_retry_ceiling_do_not_manufacture_known_totals():
    partial = AIMessage(content="ready", response_metadata={"token_usage": {"prompt_tokens": 7}})
    gateway = ModelGateway(ControlledModel([partial]), ModelCallLimits(8, 1, 0))
    result = await gateway.invoke([], context=CONTEXT, model_usage=ModelCallUsage())
    assert result.usage.input_tokens == 7
    assert result.usage.output_tokens is None
    assert result.usage.status == "unknown"
    error = openai.APIConnectionError(request=httpx.Request("POST", "https://provider.invalid"))
    model = ControlledModel([error, error, known_message()])
    gateway = ModelGateway(model, ModelCallLimits(8, 1, 1))
    with pytest.raises(ModelCallError) as failed:
        await gateway.invoke([], context=CONTEXT, model_usage=ModelCallUsage(5))
    assert model.calls == 2
    assert failed.value.model_usage.model_attempts == 7
    model = ControlledModel([error, known_message()])
    gateway = ModelGateway(model, ModelCallLimits(8, 1, 1))
    with pytest.raises(ModelCallError) as exhausted:
        await gateway.invoke([], context=CONTEXT, model_usage=ModelCallUsage(7))
    assert exhausted.value.code == "model_limit_exceeded"
    assert exhausted.value.model_usage.model_attempts == 8
    assert model.calls == 1


async def test_real_langchain_tool_bindings_do_not_mutate_shared_model():
    from langchain_openai import ChatOpenAI

    requests = []

    async def respond(request):
        import json

        requests.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "id": "test",
                "object": "chat.completion",
                "created": 0,
                "model": "controlled",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "ok"},
                        "finish_reason": "stop",
                    }
                ],
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        model = ChatOpenAI(
            model="controlled", api_key="test", http_async_client=client, max_retries=0
        )
        gateway = ModelGateway(model, ModelCallLimits(8, 1, 0))
        for name in ("first", "second"):
            tool = {
                "type": "function",
                "function": {
                    "name": name,
                    "description": name,
                    "parameters": {"type": "object", "properties": {}},
                },
            }
            await gateway.invoke([], context=CONTEXT, model_usage=ModelCallUsage(), tools=[tool])
        assert requests[0]["tools"][0]["function"]["name"] == "first"
        assert requests[1]["tools"][0]["function"]["name"] == "second"
        assert model.model_kwargs == {}


async def test_input_hash_covers_final_messages_tools_and_structured_binding():
    from langchain_core.messages import HumanMessage, SystemMessage, ToolMessage

    class _RecordingModel:
        def bind_tools(self, tools):
            return self

        def bind(self, **kwargs):
            return self

        def with_structured_output(self, schema, **kwargs):
            return self

        async def ainvoke(self, messages):
            return {
                "raw": known_message(),
                "parsed": Answer(answer="ok"),
                "parsing_error": None,
            }

    class _PlainModel:
        def bind_tools(self, tools):
            return self

        def bind(self, **kwargs):
            return self

        async def ainvoke(self, messages):
            return known_message()

    class _AltAnswer(BaseModel):
        answer: str
        extra: int = 0

    views: list[dict] = []
    ctx = ModelCallContext(
        "run-1",
        "task-1",
        AgentType.SUPERVISOR,
        on_context_view=views.append,
    )
    plain_gw = ModelGateway(_PlainModel(), ModelCallLimits(10, 1, 0))
    base_msgs = [SystemMessage(content="sys"), HumanMessage(content="hi")]

    # Identical calls yield identical input_hash (no-budget path included).
    await plain_gw.invoke(base_msgs, context=ctx, model_usage=ModelCallUsage())
    await plain_gw.invoke(base_msgs, context=ctx, model_usage=ModelCallUsage())
    assert len(views) == 2
    assert views[0]["input_hash"] == views[1]["input_hash"]

    # Changing message role/content or adding ToolMessage changes input_hash.
    await plain_gw.invoke(
        [
            SystemMessage(content="sys"),
            AIMessage(content="", tool_calls=[{"id": "c1", "name": "t", "args": {}}]),
            ToolMessage(content="res", tool_call_id="c1"),
        ],
        context=ctx,
        model_usage=ModelCallUsage(),
    )
    assert views[2]["input_hash"] != views[0]["input_hash"]

    # Adding tool definition changes both input_hash and static_binding_hash.
    tool = {
        "type": "function",
        "function": {"name": "lookup", "description": "d", "parameters": {"type": "object"}},
    }
    await plain_gw.invoke(base_msgs, context=ctx, model_usage=ModelCallUsage(), tools=[tool])
    assert views[3]["input_hash"] != views[0]["input_hash"]
    assert views[3]["static_binding_hash"] != views[0]["static_binding_hash"]

    # Structured output schema change updates both input_hash and static_binding_hash.
    struct_gw = ModelGateway(_RecordingModel(), ModelCallLimits(10, 1, 0))
    await struct_gw.invoke_structured(
        base_msgs, schema=Answer, context=ctx, model_usage=ModelCallUsage()
    )
    await struct_gw.invoke_structured(
        base_msgs, schema=_AltAnswer, context=ctx, model_usage=ModelCallUsage()
    )
    assert views[4]["input_hash"] != views[5]["input_hash"]
    assert views[4]["static_binding_hash"] != views[5]["static_binding_hash"]


async def test_correction_and_early_paths_report_actual_input():
    from langchain_core.messages import HumanMessage, SystemMessage

    class _PlainModel:
        def bind(self, **kwargs):
            return self

        async def ainvoke(self, messages):
            return known_message()

    views: list[dict] = []
    # 1. Correction retry with appended SystemMessage produces a new input_hash.
    gw = ModelGateway(
        _PlainModel(), ModelCallLimits(5, 1, 0), context_window=2048, output_reserve=64
    )
    ctx = ModelCallContext(
        "run-1",
        "task-1",
        AgentType.SUPERVISOR,
        node_id="supervisor.route",
        on_context_view=views.append,
    )
    msgs = [SystemMessage(content="sys"), HumanMessage(content="q")]
    await gw.invoke(msgs, context=ctx, model_usage=ModelCallUsage())
    await gw.invoke(
        [*msgs, SystemMessage(content="Return valid output.")],
        context=ctx,
        model_usage=ModelCallUsage(),
    )
    assert len(views) == 2
    assert views[0]["input_hash"] != views[1]["input_hash"]
    # Static prefix stays bound to first SystemMessage; full input_hash captures correction.
    assert views[0]["static_prefix_hash"] == views[1]["static_prefix_hash"]

    # 2. prevalidated_summary path reports input_hash when actually sent.
    preval_ctx = ModelCallContext(
        "run-1",
        "task-1",
        AgentType.SUPERVISOR,
        prevalidated_summary=True,
        on_context_view=views.append,
    )
    await gw.invoke(msgs, context=preval_ctx, model_usage=ModelCallUsage())
    assert len(views) == 3 and len(views[2]["input_hash"]) == 64

    # 3. Rejected before send (model_limit_exceeded) must NOT emit on_context_view.
    before = len(views)
    with pytest.raises(ModelCallError) as exc:
        await gw.invoke(msgs, context=ctx, model_usage=ModelCallUsage(5))
    assert exc.value.code == "model_limit_exceeded"
    assert len(views) == before

    # 4. Switching actual model_name changes static_binding_hash and input_hash for same profile.
    class _NamedModel(_PlainModel):
        def __init__(self, model_name: str):
            self.model_name = model_name

    model_views: list[dict] = []
    model_ctx = ModelCallContext(
        "run-1",
        "task-1",
        AgentType.SUPERVISOR,
        node_id="supervisor.route",
        on_context_view=model_views.append,
    )
    gw_a = ModelGateway(_NamedModel("deepseek-chat"), ModelCallLimits(4, 1, 0))
    gw_b = ModelGateway(_NamedModel("deepseek-reasoner"), ModelCallLimits(4, 1, 0))
    await gw_a.invoke(msgs, context=model_ctx, model_usage=ModelCallUsage())
    await gw_b.invoke(msgs, context=model_ctx, model_usage=ModelCallUsage())
    assert len(model_views) == 2
    assert model_views[0]["static_prefix_hash"] == model_views[1]["static_prefix_hash"]
    assert model_views[0]["static_binding_hash"] != model_views[1]["static_binding_hash"]
    assert model_views[0]["input_hash"] != model_views[1]["input_hash"]
