"""Real PostgreSQL AsyncPostgresSaver tests for V6 Checkpoint recovery and multi-turn isolation."""

from copy import deepcopy
from types import SimpleNamespace
from uuid import uuid4

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from test_knowledge_graph import ANSWER, QUESTION, Retriever, execution

from app.agents.types import AgentType, TaskType
from app.core.config import Settings
from app.graph.contracts import GraphProtocolError, SpecialistInput
from app.graph.specialists.knowledge.builder import (
    AnswerDraft,
    EvidenceAssessment,
    build_knowledge_graph,
)
from app.graph.transfers import create_specialist_state
from app.infrastructure.checkpoint import checkpoint_serializer, open_checkpoint_pool
from app.infrastructure.postgres import open_pool, validate_test_target
from app.knowledge.models import KnowledgeError
from app.runtime.model_gateway import ModelCallLimits, ModelGateway
from app.tools.executor import ToolExecutor
from app.tools.implementations.knowledge import knowledge_tools
from app.tools.policy import ToolPolicy
from app.tools.registry import ToolRegistry
from scripts import run_async


class _Runnable:
    def __init__(self, fn):
        self.ainvoke = fn

    def bind(self, **_):
        return self


class ScriptedProvider:
    """Deterministic LLM stub capturing final messages delivered by ModelGateway."""

    def __init__(self, *, fail_on_call: int | None = None, answer: str = ANSWER):
        self.fail_on_call = fail_on_call
        self.answer = answer
        self.calls = 0
        self.seen_messages: list[list] = []

    def bind_tools(self, schemas):
        async def call(messages):
            self.calls += 1
            self.seen_messages.append(list(messages))
            if self.fail_on_call == self.calls:
                raise RuntimeError("simulated_crash_before_next_node")
            q = messages[-1].content
            import json

            payload = json.loads(q)
            return AIMessage(
                content="",
                tool_calls=[
                    {
                        "id": "search-1",
                        "name": "search_knowledge",
                        "args": payload["retrieval_query"],
                    }
                ],
            )

        return _Runnable(call)

    def with_structured_output(self, schema, **kwargs):
        async def call(messages):
            self.calls += 1
            self.seen_messages.append(list(messages))
            if self.fail_on_call == self.calls:
                raise RuntimeError("simulated_crash_during_llm")
            import json

            payload = json.loads(messages[-1].content)
            ev_ids = [e["evidence_id"] for e in payload.get("evidence", [])]
            if schema is EvidenceAssessment:
                parsed = EvidenceAssessment(
                    status="sufficient", selected_ids=ev_ids[:1], reason="supported"
                )
            else:
                parsed = AnswerDraft(answer=self.answer, citations=ev_ids[:1])
            return {"raw": AIMessage(content="ok"), "parsed": parsed}

        return _Runnable(call)


def _make_graph(retriever, provider, checkpointer):
    registry = ToolRegistry()
    for tool in knowledge_tools(retriever):
        registry.register(tool)
    registry.freeze()
    executor = ToolExecutor(registry, ToolPolicy())
    gateway = ModelGateway(
        provider,
        ModelCallLimits(3, 5, 0),
        context_window=8192,
        output_reserve=512,
    )
    return build_knowledge_graph(
        gateway=gateway,
        registry=registry,
        executor=executor,
        profile=retriever.profile,
        checkpointer=checkpointer,
    )


async def _cleanup_thread(settings: Settings, thread_id: str) -> None:
    pool = await open_pool(settings)
    try:
        async with pool.connection() as conn, conn.transaction():
            for table in ("checkpoint_writes", "checkpoint_blobs", "checkpoints"):
                await conn.execute(f"DELETE FROM {table} WHERE thread_id = %s", (thread_id,))
    finally:
        await pool.close()


def test_v6_postgres_checkpoint_recovery_lifecycle():
    settings = Settings()
    if settings.test_database_url is None:
        pytest.skip("AGENT_TEST_DATABASE_URL is required")
    validate_test_target(settings.test_database_url, settings.database_url)
    test_settings = settings.model_copy(update={"database_url": settings.test_database_url})

    async def scenario():
        cp_pool = await open_checkpoint_pool(test_settings)
        saver = AsyncPostgresSaver(cp_pool, serde=checkpoint_serializer())
        t_restart = f"v6-cp-restart-{uuid4().hex[:8]}"
        t_tool_fail = f"v6-cp-fail-{uuid4().hex[:8]}"
        t_uncommitted = f"v6-cp-uncommit-{uuid4().hex[:8]}"
        try:
            # 1. Tool fails before completion -> no result_ref committed; retry re-executes.
            class FailingRetriever(Retriever):
                async def search(self, query, *, identity):
                    self.searches += 1
                    raise KnowledgeError("retrieval_timeout")

            live_fail = execution()
            ret_fail = FailingRetriever()
            g_fail = _make_graph(ret_fail, ScriptedProvider(), saver)
            req_fail = SpecialistInput(
                context=live_fail.context,
                task_id=live_fail.context.task_id,
                agent_type=AgentType.KNOWLEDGE,
                task_type=TaskType.KNOWLEDGE_QA,
                task_goal="answer",
                messages=[HumanMessage(content=QUESTION, id="m-fail")],
            )
            st_fail = await g_fail.ainvoke(
                create_specialist_state(req_fail, scope=live_fail.scope),
                config={"configurable": {"thread_id": t_tool_fail}},
                context=live_fail,
            )
            assert st_fail["outcome"] == "failed"
            assert "result_ref" not in st_fail["call_records"]["search-1"]
            assert st_fail["retrieval_observation"] == {}

            # 2. retrieve_knowledge committed to Postgres Checkpoint, crash in assess_evidence ->
            # simulated service restart (new graph instance) resumes WITHOUT re-running RAG!
            live1 = execution()
            ret1 = Retriever()
            g1 = _make_graph(ret1, ScriptedProvider(fail_on_call=2), saver)
            req1 = SpecialistInput(
                context=live1.context,
                task_id=live1.context.task_id,
                agent_type=AgentType.KNOWLEDGE,
                task_type=TaskType.KNOWLEDGE_QA,
                task_goal="answer",
                messages=[HumanMessage(content=QUESTION, id="m-r1")],
            )
            cfg1 = {"configurable": {"thread_id": t_restart}}
            with pytest.raises(RuntimeError, match="simulated_crash_during_llm"):
                await g1.ainvoke(
                    create_specialist_state(req1, scope=live1.scope),
                    config=cfg1,
                    context=live1,
                )
            assert ret1.searches == 1
            saved_mid = await g1.aget_state(cfg1)
            assert saved_mid.values["retrieval_observation"]["evidence"]
            assert saved_mid.values["retrieval_observation_ref"]["call_id"] == "search-1"

            # Simulated restart: brand new graph + provider, same AsyncPostgresSaver & thread_id
            g2 = _make_graph(ret1, ScriptedProvider(), saver)
            resumed = await g2.ainvoke(None, config=cfg1, context=live1)
            assert resumed["outcome"] == "completed"
            assert resumed["result"].approved_answer == ANSWER
            assert ret1.searches == 1  # No redundant RAG execution after restart!

            # 3. Corrupted / mismatched retrieval_observation_ref in persisted checkpoint -> reject
            node = g2.nodes["retrieve_knowledge"].node.steps[0].afunc
            corrupted = {
                **resumed,
                "retrieval_observation_ref": {"call_id": "search-1", "execution_id": "bad-exec"},
            }
            with pytest.raises(GraphProtocolError, match="reference mismatch"):
                await node(corrupted, SimpleNamespace(context=live1))

            # 4. Legacy checkpoint (full data in call_records, no result_ref) -> safe restore
            legacy_records = deepcopy(resumed["call_records"])
            legacy_records["search-1"].pop("result_ref", None)
            legacy_records["search-1"]["result"]["data"] = deepcopy(
                resumed["retrieval_observation"]
            )
            legacy_replay = await node(
                {**resumed, "call_records": legacy_records, "retrieval_observation_ref": {}},
                SimpleNamespace(context=live1),
            )
            assert ret1.searches == 1
            assert legacy_replay["retrieval_observation"] == resumed["retrieval_observation"]

            # 5. Tool succeeded in memory, crash BEFORE state commit -> restart re-executes cleanly
            class CrashAfterSearch(Retriever):
                def __init__(self):
                    super().__init__()
                    self.crash_once = True

                async def search(self, query, *, identity):
                    res = await super().search(query, identity=identity)
                    if self.crash_once:
                        self.crash_once = False
                        raise RuntimeError("crash_before_state_commit")
                    return res

            live_u = execution()
            ret_u = CrashAfterSearch()
            g_u = _make_graph(ret_u, ScriptedProvider(), saver)
            cfg_u = {"configurable": {"thread_id": t_uncommitted}}
            req_u = SpecialistInput(
                context=live_u.context,
                task_id=live_u.context.task_id,
                agent_type=AgentType.KNOWLEDGE,
                task_type=TaskType.KNOWLEDGE_QA,
                task_goal="answer",
                messages=[HumanMessage(content=QUESTION, id="m-u1")],
            )
            with pytest.raises(RuntimeError, match="crash_before_state_commit"):
                await g_u.ainvoke(
                    create_specialist_state(req_u, scope=live_u.scope),
                    config=cfg_u,
                    context=live_u,
                )
            assert ret_u.searches == 1
            # Resume after uncommitted crash -> re-executes search and completes
            g_u2 = _make_graph(ret_u, ScriptedProvider(), saver)
            resumed_u = await g_u2.ainvoke(None, config=cfg_u, context=live_u)
            assert resumed_u["outcome"] == "completed"
            assert ret_u.searches == 2
        finally:
            await cp_pool.close()
            for tid in (t_restart, t_tool_fail, t_uncommitted):
                await _cleanup_thread(test_settings, tid)

    run_async(scenario())


def test_v6_postgres_multi_turn_task_isolation_and_coreference():
    settings = Settings()
    if settings.test_database_url is None:
        pytest.skip("AGENT_TEST_DATABASE_URL is required")
    validate_test_target(settings.test_database_url, settings.database_url)
    test_settings = settings.model_copy(update={"database_url": settings.test_database_url})

    async def scenario():
        cp_pool = await open_checkpoint_pool(test_settings)
        saver = AsyncPostgresSaver(cp_pool, serde=checkpoint_serializer())
        thread_id = f"v6-multiturn-{uuid4().hex[:8]}"
        try:
            # Turn 1: initial question
            live1 = execution()
            ret1 = Retriever()
            p1 = ScriptedProvider(answer="模拟退款需要人工审批。")
            g1 = _make_graph(ret1, p1, saver)
            req1 = SpecialistInput(
                context=live1.context,
                task_id=live1.context.task_id,
                agent_type=AgentType.KNOWLEDGE,
                task_type=TaskType.KNOWLEDGE_QA,
                task_goal="answer",
                messages=[HumanMessage(content="模拟退款需要人工审批吗？", id="m-t1")],
            )
            st1 = await g1.ainvoke(
                create_specialist_state(req1, scope=live1.scope),
                config={"configurable": {"thread_id": thread_id}},
                context=live1,
            )
            assert st1["outcome"] == "completed"
            assert st1["result"].approved_answer == "模拟退款需要人工审批。"

            # Turn 2: cross-turn coreference question ("它的审批条件是什么？") on same thread_id
            live2 = execution()
            ret2 = Retriever()
            p2 = ScriptedProvider(answer="需满足订单可退状态并由人工确认。")
            g2 = _make_graph(ret2, p2, saver)
            req2 = SpecialistInput(
                context=live2.context,
                task_id=live2.context.task_id,
                agent_type=AgentType.KNOWLEDGE,
                task_type=TaskType.KNOWLEDGE_QA,
                task_goal="answer",
                messages=[HumanMessage(content="它的审批条件是什么？", id="m-t2")],
                history=[
                    [
                        HumanMessage(content="模拟退款需要人工审批吗？", id="m-t1"),
                        AIMessage(content="模拟退款需要人工审批。", id="a-t1"),
                    ]
                ],
            )
            st2 = await g2.ainvoke(
                create_specialist_state(req2, scope=live2.scope),
                config={"configurable": {"thread_id": thread_id}},
                context=live2,
            )
            assert st2["outcome"] == "completed"
            assert ret2.searches == 1
            # Turn 2 execution_id is distinct from Turn 1 -> no inherited observation
            assert (
                st2["retrieval_observation_ref"]["execution_id"]
                != st1["retrieval_observation_ref"]["execution_id"]
            )
            # Final messages delivered to Turn 2 LLM:
            # - select_tool (history_scope="none") omits Turn 1 history
            # - assess_evidence & draft_answer include Turn 1 public history (coreference)
            # - NEVER include ToolMessage or duplicate Evidence
            assert len(p2.seen_messages) == 3
            for idx, call_msgs in enumerate(p2.seen_messages):
                assert not any(isinstance(m, ToolMessage) for m in call_msgs)
                joined = "\n".join(str(m.content) for m in call_msgs)
                if idx == 0:
                    assert "模拟退款需要人工审批吗？" not in joined
                else:
                    assert "模拟退款需要人工审批吗？" in joined
                assert joined.count("普通聊天不得代替批准") <= 1
        finally:
            await cp_pool.close()
            await _cleanup_thread(test_settings, thread_id)

    run_async(scenario())
