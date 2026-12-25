"""Disposable PostgreSQL integration checks for the V7 runtime.

Set both AGENT_DISPOSABLE_PG_*_URL variables to an isolated server.  These
checks create and destroy a database and never connect to the application DBs.
"""

import asyncio
import hashlib
import os
from contextlib import asynccontextmanager
from dataclasses import fields, replace
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from langgraph.checkpoint.base import empty_checkpoint
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.graph import END, START, StateGraph
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict
from psycopg.rows import dict_row, tuple_row
from psycopg_pool import AsyncConnectionPool
from runtime_support import ControlledModel, context, route

from app.agents.types import AgentType
from app.context.archive_store import ArchiveStore, make_segment
from app.context.manager import ContextManager
from app.context.models import PublicMessage, SessionIdentity
from app.context.repository import ContextRepository
from app.context.v7_repository import (
    StaleFencingTokenError,
    V7ContextRepository,
    grant_runtime_least_privileges,
)
from app.core.errors import RuntimeRequestError
from app.graph.builder import build_supervisor_graph
from app.graph.contracts import SpecialistResult
from app.graph.state import SpecialistState
from app.infrastructure.fenced_checkpoint import FencedPostgresSaver, fencing_scope
from app.runtime.agent_runtime import AgentRuntime, RunLimits
from app.runtime.context import RunExecutionContext, SubmitOptions
from app.runtime.model_gateway import ModelCallLimits, ModelCallUsage, ModelGateway
from app.runtime.models import RunStatus, RunUsage, RunView
from app.runtime.v7_coordinator import compute_checkpoint_frontier
from app.streaming.subscription import SubscriptionOwner
from scripts import run_async

FORBIDDEN = {"agent_demo", "agent_demo_test"}
ROOT = Path(__file__).resolve().parents[1]
OPTIONS = "-c lock_timeout=5000 -c statement_timeout=10000"
RUN_FINISH_CHANNELS = {
    "public_message_metadata",
    "task_status",
    "pending_task",
    "model_call_usage",
    "run_usage",
    "context_view",
    "selector_receipts",
    "context_history",
}


@asynccontextmanager
async def disposable_runtime_db():
    admin_url = os.environ.get("AGENT_DISPOSABLE_PG_ADMIN_URL")
    runtime_url = os.environ.get("AGENT_DISPOSABLE_PG_RUNTIME_URL")
    if not admin_url or not runtime_url:
        pytest.skip("Disposable PostgreSQL connection settings are absent")
    admin_config = conninfo_to_dict(admin_url)
    runtime_config = conninfo_to_dict(runtime_url)
    assert admin_config.get("dbname") not in FORBIDDEN
    assert runtime_config.get("dbname") not in FORBIDDEN
    assert runtime_config.get("user") == "v703_pg_runtime"
    admin_config.update(connect_timeout=5, options=OPTIONS)
    runtime_config.update(connect_timeout=5, options=OPTIONS)
    name = "v703_t34_" + uuid4().hex[:12]
    async with await psycopg.AsyncConnection.connect(**admin_config, autocommit=True) as admin:
        await admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        try:
            admin_config["dbname"] = runtime_config["dbname"] = name
            async with await psycopg.AsyncConnection.connect(
                **admin_config, autocommit=True
            ) as conn:
                await conn.execute(
                    "CREATE TABLE schema_migrations (version integer PRIMARY KEY, "
                    "checksum text NOT NULL, applied_at timestamptz DEFAULT now())"
                )
                paths = sorted((ROOT / "migrations").glob("[0-9]*_*.sql"))
                for path in paths:
                    version = int(path.name.split("_", 1)[0])
                    if version > 12:
                        continue
                    data = path.read_bytes()
                    async with conn.transaction():
                        await conn.execute(data.decode("utf-8"))
                        await conn.execute(
                            "INSERT INTO schema_migrations(version,checksum) VALUES (%s,%s)",
                            (version, hashlib.sha256(data).hexdigest()),
                        )
                await AsyncPostgresSaver(conn).setup()
                await grant_runtime_least_privileges(conn, runtime_role=runtime_config["user"])
            pools = [
                AsyncConnectionPool(
                    open=False,
                    max_size=12,
                    kwargs={
                        **runtime_config,
                        "autocommit": False,
                        "row_factory": dict_row,
                        "prepare_threshold": 0,
                    },
                )
                for _ in range(2)
            ]
            try:
                for pool in pools:
                    await pool.open()
                yield admin_config, pools
            finally:
                for pool in pools:
                    await pool.close()
        finally:
            await admin.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE datname=%s AND pid <> pg_backend_pid()",
                (name,),
            )
            await admin.execute(sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(name)))


def successful_specialist():
    async def answer(state):
        request = state["request"]
        return {
            "result": SpecialistResult(
                workflow_id=request.context.workflow_id,
                run_id=request.context.run_id,
                task_id=request.task_id,
                agent_type=request.agent_type,
                task_type=request.task_type,
                status="completed",
                summary="Order found.",
                facts={"order_id": "example"},
            )
        }

    builder = StateGraph(SpecialistState, context_schema=RunExecutionContext)
    builder.add_node("answer", answer)
    builder.add_edge(START, "answer")
    builder.add_edge("answer", END)
    return builder.compile()


def make_runtime(pool, owner):
    model = ControlledModel([route()] * 8)
    gateway = ModelGateway(model, ModelCallLimits(8, 5, 0))
    specialist = successful_specialist()
    graph = build_supervisor_graph(
        gateway=gateway,
        specialists={
            role: specialist for role in (AgentType.ORDER, AgentType.REFUND, AgentType.KNOWLEDGE)
        },
        checkpointer=FencedPostgresSaver(pool),
    )
    return AgentRuntime(
        graph,
        run_limits=RunLimits(10, 12),
        v7_repository=V7ContextRepository(pool),
        owner_instance_id=owner,
    )


async def wait_for_session_lease_lock_wait_and_expiry(admin_config, tid):
    async with await psycopg.AsyncConnection.connect(
        **admin_config, autocommit=True, row_factory=dict_row
    ) as observer:
        async with asyncio.timeout(8):
            while True:
                cursor = await observer.execute(
                    "SELECT count(*) AS n FROM pg_locks l JOIN pg_stat_activity a "
                    "ON a.pid=l.pid WHERE NOT l.granted AND a.wait_event_type='Lock' "
                    "AND a.query ILIKE '%session_leases%'"
                )
                if (await cursor.fetchone())["n"]:
                    break
                await asyncio.sleep(0.02)
            while True:
                cursor = await observer.execute(
                    "SELECT clock_timestamp() > lease_expires_at AS expired "
                    "FROM session_leases WHERE thread_id=%s",
                    (tid,),
                )
                if (await cursor.fetchone())["expired"]:
                    break
                await asyncio.sleep(0.02)


@asynccontextmanager
async def runtime_pair():
    async with disposable_runtime_db() as (admin_config, pools):
        a, b = make_runtime(pools[0], "rt-a"), make_runtime(pools[1], "rt-b")
        try:
            yield admin_config, pools, a, b
        finally:
            await a.shutdown()
            await b.shutdown()


async def one(pool, query, args=()):
    async with pool.connection() as conn:
        return await (await conn.execute(query, args)).fetchone()


async def run_with_subscription(runtime, ctx, options=None):
    handle = await runtime.submit(
        ctx, options=options or SubmitOptions(), subscription_owner=SubscriptionOwner()
    )
    events = [event async for event in handle.subscription]
    await runtime._records[handle.run_id].task
    return handle, events


def test_pg_t34_normal_run_completion_tx_and_cross_instance_get_run():
    async def scenario():
        async with asyncio.timeout(90), runtime_pair() as (_, pools, a, b):
            tid = str(uuid4())
            ctx = context(thread=tid, conversation=tid)
            handle, events = await run_with_subscription(a, ctx)
            intent = await one(
                pools[0], "SELECT * FROM context_commit_intent WHERE run_id=%s", (handle.run_id,)
            )
            anchor = await one(
                pools[0], "SELECT * FROM context_history_anchor WHERE thread_id=%s", (tid,)
            )
            outcome = await one(
                pools[0], "SELECT * FROM agent_run_outcomes WHERE run_id=%s", (handle.run_id,)
            )
            lease = await one(pools[0], "SELECT * FROM session_leases WHERE thread_id=%s", (tid,))
            saved = await a._graph.checkpointer.aget_tuple({"configurable": {"thread_id": tid}})
            frontier, _, _ = compute_checkpoint_frontier(saved.checkpoint["channel_values"])
            assert (intent["commit_kind"], intent["status"]) == ("TASK_COMPLETION", "FINALIZED")
            assert (anchor["anchor_revision"], anchor["status"], anchor["frontier_hash"]) == (
                1,
                "COMMITTED",
                frontier.frontier_hash,
            )
            assert (
                outcome["execution_status"],
                outcome["context_commit_status"],
                outcome["sse_publish_status"],
            ) == ("COMPLETED", "COMMITTED", "ENQUEUED")
            assert outcome["completion_commit_id"] == intent["commit_id"]
            assert (
                outcome["completion_anchor_revision"] == 1 and outcome["active_commit_id"] is None
            )
            assert lease["status"] == "RELEASED"
            assert any(event.kind == "done" for event in events)
            view = await b.get_run(user_id=ctx.user_id, conversation_id=tid, run_id=handle.run_id)
            assert len(fields(RunView)) == 13 and view.run_status is RunStatus.COMPLETED
            assert isinstance(view.model_call_usage, ModelCallUsage) and isinstance(
                view.run_usage, RunUsage
            )
            with pytest.raises(RuntimeRequestError) as exc:
                await b.subscribe(
                    user_id=ctx.user_id,
                    conversation_id=tid,
                    run_id=handle.run_id,
                    subscription_owner=SubscriptionOwner(),
                )
            assert exc.value.code == "subscription_unavailable"

    run_async(scenario())


async def seed_t34_adoption(admin_config, runtime, store, tid):
    """Commit one real turn and publish an archive-backed candidate for its messages."""
    ctx = context(thread=tid, conversation=tid)
    first, _ = await run_with_subscription(runtime, ctx)
    saved = await runtime._graph.checkpointer.aget_tuple({"configurable": {"thread_id": tid}})
    values = saved.checkpoint["channel_values"]
    metadata = values["public_message_metadata"]
    messages = tuple(
        PublicMessage(
            message_id=m.id,
            role="user" if m.type == "human" else "assistant",
            content=m.content,
            task_id=metadata[m.id]["task_id"],
            run_id=metadata[m.id]["run_id"],
        )
        for m in values["messages"]
    )
    assert messages and all(metadata[m.message_id]["task_status"] == "completed" for m in messages)
    identity = SessionIdentity(user_id=ctx.user_id, conversation_id=tid)
    cp = saved.config["configurable"]["checkpoint_id"]
    segment, content_hash, payload = make_segment(identity, cp, messages)
    ref = identity.archive_ref(segment)
    path = store.relative_path(identity, segment)
    file_hash = store.publish(path, store.encode(payload))
    ids = [m.message_id for m in messages]
    async with await psycopg.AsyncConnection.connect(**admin_config, autocommit=True) as conn:
        async with conn.transaction():
            await conn.execute(
                "INSERT INTO context_archive(user_id,conversation_id,thread_generation,"
                "segment_id,archive_ref,message_ids,task_ids,content_hash,source_checkpoint_id,"
                "relative_path,file_hash,status) VALUES (%s,%s,1,%s,%s,%s,%s,%s,%s,%s,%s,'READY')",
                (
                    ctx.user_id,
                    tid,
                    segment,
                    ref,
                    ids,
                    [messages[0].task_id],
                    content_hash,
                    cp,
                    path,
                    file_hash,
                ),
            )
            await conn.execute(
                "INSERT INTO context_summary(user_id,conversation_id,thread_generation,summary_id,"
                "version,text,archive_refs,message_ids,input_hash,source_checkpoint_id,"
                "policy_version,model_version,prompt_version) "
                "VALUES (%s,%s,1,'summary',1,'First task summary',%s,%s,%s,%s,'p','m','v')",
                (ctx.user_id, tid, [ref], ids, content_hash, cp),
            )
            await conn.execute(
                "INSERT INTO context_revision(user_id,conversation_id,thread_generation,revision,"
                "source_checkpoint_id,message_ids,content_hash,archive_refs,summary_id,"
                "policy_version,model_version,prompt_version,status) "
                "VALUES (%s,%s,1,1,%s,%s,%s,%s,'summary','p','m','v','PUBLISHED')",
                (ctx.user_id, tid, cp, ids, content_hash, [ref]),
            )
    anchor = await one(
        runtime._v7.repo.pool,
        "SELECT * FROM context_history_anchor WHERE thread_id=%s AND status='COMMITTED'",
        (tid,),
    )
    assert (anchor["anchor_revision"], anchor["epoch_id"]) == (1, 0)
    return ctx, first


def install_t34_specialist(runtime, behavior):
    """Install a controlled specialist while retaining the real supervisor and saver."""
    inner = successful_specialist()

    async def answer(state):
        behavior["calls"] += 1
        if behavior.get("fail"):
            raise RuntimeError("specialist boom")
        return await inner.ainvoke(state)

    builder = StateGraph(SpecialistState, context_schema=RunExecutionContext)
    builder.add_node("answer", answer)
    builder.add_edge(START, "answer")
    builder.add_edge("answer", END)
    specialist = builder.compile()
    gateway = ModelGateway(ControlledModel([route()] * 40), ModelCallLimits(8, 5, 0))
    runtime._graph = build_supervisor_graph(
        gateway=gateway,
        specialists={
            role: specialist for role in (AgentType.ORDER, AgentType.REFUND, AgentType.KNOWLEDGE)
        },
        checkpointer=runtime._graph.checkpointer,
    )
    runtime._v7_recovery._graph = runtime._graph


@asynccontextmanager
async def t34_adoption_setup(admin_config, a, b, tmp_path):
    config = dict(admin_config, autocommit=False, row_factory=tuple_row, prepare_threshold=0)
    pool = AsyncConnectionPool(open=False, max_size=4, kwargs=config)
    await pool.open()
    manager = ContextManager(ContextRepository(pool), ArchiveStore(tmp_path))
    for runtime in (a, b):
        runtime._context_manager = manager
        runtime._v7_recovery._context_manager = manager
    try:
        yield manager
    finally:
        await pool.close()


async def t34_rows(pool, tid, run_id):
    anchor = await one(
        pool,
        "SELECT * FROM context_history_anchor WHERE thread_id=%s AND status='COMMITTED'",
        (tid,),
    )
    outcome = await one(pool, "SELECT * FROM agent_run_outcomes WHERE run_id=%s", (run_id,))
    async with pool.connection() as conn:
        intents = await (
            await conn.execute(
                "SELECT * FROM context_commit_intent WHERE run_id=%s "
                "ORDER BY target_anchor_revision",
                (run_id,),
            )
        ).fetchall()
    return anchor, outcome, intents


def test_pg_t34_epoch_adoption_barrier_and_downstream_failure_preserves_adoption(
    monkeypatch,
    tmp_path,
):
    from app.runtime.v7_coordinator import V7RunCommitHook

    async def scenario():
        async with asyncio.timeout(180), runtime_pair() as (admin, pools, a, b):
            async with t34_adoption_setup(admin, a, b, tmp_path) as manager:
                behavior = {"calls": 0, "fail": False}
                install_t34_specialist(a, behavior)
                original = V7RunCommitHook.__init__
                fault = {"adoption": False}

                def inject(hook, *args, **kwargs):
                    original(hook, *args, **kwargs)
                    if fault["adoption"] and hook.adoption_plan:

                        async def fail(_conn):
                            raise RuntimeError("adoption tx2 failure")

                        hook.on_before_tx2_commit = fail

                monkeypatch.setattr(V7RunCommitHook, "__init__", inject)
                for case in ("barrier", "complete", "downstream"):
                    tid = str(uuid4())
                    await seed_t34_adoption(admin, a, manager.store, tid)
                    behavior.update(calls=0, fail=case == "downstream")
                    fault["adoption"] = case == "barrier"
                    ctx = context(thread=tid, conversation=tid)
                    handle, events = await run_with_subscription(a, ctx, SubmitOptions("new_task"))
                    anchor, outcome, intents = await t34_rows(pools[0], tid, handle.run_id)
                    assert intents and intents[0]["commit_kind"] == "EPOCH_ADOPTION"
                    if case == "barrier":
                        assert behavior["calls"] == 0
                        assert intents[0]["status"] == "PREPARED"
                        assert (anchor["anchor_revision"], anchor["status"]) == (1, "COMMITTED")
                        assert not any(
                            e.kind == "done" and e.data.get("run_status") == RunStatus.COMPLETED
                            for e in events
                        )
                        result = await b.reconcile_thread(
                            user_id=ctx.user_id, conversation_id=tid, thread_id=tid
                        )
                        assert result.state == "5a_absent_failed"
                        assert result.error_code == "run_interrupted_after_adoption"
                        anchor, outcome, intents = await t34_rows(pools[0], tid, handle.run_id)
                        assert (anchor["anchor_revision"], anchor["epoch_id"]) == (2, 1)
                        assert intents[0]["status"] == "FINALIZED"
                        assert outcome["execution_status"] == "FAILED"
                        assert outcome["error"]["code"] == "run_interrupted_after_adoption"
                    else:
                        assert behavior["calls"] == 1
                        assert intents[0]["status"] == "FINALIZED"
                    assert outcome["adoption_commit_id"] == intents[0]["commit_id"]
                    assert outcome["adoption_anchor_revision"] == 2
                    assert outcome["context_commit_status"] == "COMMITTED"
                    if case == "complete":
                        assert [(i["commit_kind"], i["status"]) for i in intents] == [
                            ("EPOCH_ADOPTION", "FINALIZED"),
                            ("TASK_COMPLETION", "FINALIZED"),
                        ]
                        assert (anchor["anchor_revision"], anchor["epoch_id"]) == (3, 1)
                        assert outcome["completion_commit_id"] == intents[1]["commit_id"]
                        assert outcome["completion_anchor_revision"] == 3
                        assert outcome["active_commit_id"] is None
                        assert outcome["execution_status"] == "COMPLETED"
                        lease = await b._v7.ensure_and_acquire_lease(
                            user_id=ctx.user_id, conversation_id=tid, thread_id=tid
                        )
                        try:
                            hook = V7RunCommitHook(
                                b._v7,
                                b._graph,
                                lease,
                                handle.run_id,
                                outcome["task_id"],
                                context_manager=manager,
                                adoption_plan={"revision": 1, "summary_id": "summary"},
                            )
                            await hook.confirm_adoption(None, None)
                        finally:
                            await b._v7.release_lease_safely(lease)
                        assert (await t34_rows(pools[0], tid, handle.run_id))[0] == anchor
                        assert len((await t34_rows(pools[0], tid, handle.run_id))[2]) == 2
                    elif case == "downstream":
                        assert outcome["execution_status"] == "FAILED"
                        assert outcome["completion_commit_id"] is None
                        assert outcome["completion_anchor_revision"] is None
                        assert (anchor["anchor_revision"], anchor["epoch_id"]) == (2, 1)
                    behavior["fail"] = False
                    fault["adoption"] = False

    run_async(scenario())


def test_pg_t34_adoption_continuation_five_crash_windows_round22(monkeypatch, tmp_path):
    import app.graph.builder as graph_builder
    from app.runtime.v7_coordinator import V7RunCommitHook

    async def scenario():
        async with asyncio.timeout(360), runtime_pair() as (admin, pools, a, b):
            async with t34_adoption_setup(admin, a, b, tmp_path) as manager:
                finish_calls = 0
                real_finish_node = graph_builder.run_finish_node

                async def counted_finish(state, runtime):
                    nonlocal finish_calls
                    finish_calls += 1
                    return await real_finish_node(state, runtime)

                monkeypatch.setattr(graph_builder, "run_finish_node", counted_finish)
                behavior = {"calls": 0, "fail": False}
                install_t34_specialist(a, behavior)
                install_t34_specialist(b, behavior)
                saver_a, saver_b = a._graph.checkpointer, b._graph.checkpointer
                a_writes, a_put = saver_a.aput_writes, saver_a.aput
                b_writes, b_put = saver_b.aput_writes, saver_b.aput
                original_adopt = V7RunCommitHook.prepare_adoption_commit
                original_finish = V7RunCommitHook.prepare_completion_commit
                original_invoke = b._graph.ainvoke
                state = {"adoption": False, "completion": False, "window": None}
                writes_done = asyncio.Event()

                async def prepare_adoption(hook, *args, **kwargs):
                    await original_adopt(hook, *args, **kwargs)
                    if hook.graph is a._graph:
                        state["adoption"] = True

                async def prepare_completion(hook, *args, **kwargs):
                    await original_finish(hook, *args, **kwargs)
                    if hook.graph is b._graph:
                        state["completion"] = True

                async def capture_adoption(config, writes, task_id, task_path=""):
                    names = {name for name, _ in writes}
                    if state["adoption"] and names & {"__error__", "__interrupt__"}:
                        return None
                    await a_writes(config, writes, task_id, task_path)
                    if state["adoption"] and "context_ref" in names:
                        writes_done.set()

                async def crash_adoption_put(config, checkpoint, metadata, new_versions):
                    if state["adoption"]:
                        await writes_done.wait()
                        raise RuntimeError("after adoption writes")
                    return await a_put(config, checkpoint, metadata, new_versions)

                async def capture_completion(config, writes, task_id, task_path=""):
                    names = {name for name, _ in writes}
                    if state["completion"] and state["window"] in ("3a", "3b"):
                        if names & {"__error__", "__interrupt__"}:
                            return None
                        if names == RUN_FINISH_CHANNELS:
                            if state["window"] == "3a":
                                raise RuntimeError("before completion writes")
                            await b_writes(config, writes, task_id, task_path)
                            writes_done.set()
                            return None
                    return await b_writes(config, writes, task_id, task_path)

                async def crash_completion_put(config, checkpoint, metadata, new_versions):
                    if state["completion"] and state["window"] in ("3a", "3b"):
                        if state["window"] == "3b":
                            await writes_done.wait()
                        raise RuntimeError("before completion checkpoint")
                    return await b_put(config, checkpoint, metadata, new_versions)

                async def crash_after_call2(*args, **kwargs):
                    result = await original_invoke(*args, **kwargs)
                    if state["window"] == "4" and not kwargs.get("interrupt_after"):
                        raise RuntimeError("after completion checkpoint")
                    return result

                monkeypatch.setattr(V7RunCommitHook, "prepare_adoption_commit", prepare_adoption)
                monkeypatch.setattr(
                    V7RunCommitHook, "prepare_completion_commit", prepare_completion
                )
                monkeypatch.setattr(saver_a, "aput_writes", capture_adoption)
                monkeypatch.setattr(saver_a, "aput", crash_adoption_put)
                monkeypatch.setattr(saver_b, "aput_writes", capture_completion)
                monkeypatch.setattr(saver_b, "aput", crash_completion_put)
                monkeypatch.setattr(b._graph, "ainvoke", crash_after_call2)

                for window in ("1", "2", "3a", "3b", "4", "5"):
                    state.update(adoption=False, completion=False, window=window)
                    writes_done.clear()
                    behavior.update(calls=0, fail=False)
                    tid = str(uuid4())
                    ctx, _ = await seed_t34_adoption(admin, a, manager.store, tid)
                    handle, _ = await run_with_subscription(
                        a, context(thread=tid, conversation=tid), SubmitOptions("new_task")
                    )
                    assert state["adoption"] and writes_done.is_set()
                    anchor, outcome, intents = await t34_rows(pools[0], tid, handle.run_id)
                    assert (anchor["anchor_revision"], intents[0]["status"]) == (1, "PREPARED")
                    saved_execution = a._records[handle.run_id].execution
                    lease = await b._v7.ensure_and_acquire_lease(
                        user_id=ctx.user_id, conversation_id=tid, thread_id=tid
                    )
                    hook = V7RunCommitHook(
                        b._v7,
                        b._graph,
                        lease,
                        handle.run_id,
                        outcome["task_id"],
                        context_manager=manager,
                        adoption_plan=saved_execution.context_adoption,
                    )
                    execution = replace(saved_execution, fencing_context=lease, v7_commit_hook=hook)
                    writes_done.clear()
                    behavior["fail"] = window == "2"

                    async def before_call2(current_window=window):
                        if current_window == "1":
                            raise RuntimeError("before continuation")

                    try:
                        kwargs = dict(
                            user_id=ctx.user_id,
                            conversation_id=tid,
                            thread_id=tid,
                            ctx=lease,
                            continue_after_adoption=True,
                            recovery_context_factory=lambda *_, value=execution: value,
                            continuation_context_factory=(lambda *_, value=execution: value),
                            on_before_call2=before_call2,
                        )
                        if window == "5":
                            result = await b.reconcile_thread(**kwargs)
                            assert (result.state, result.action) == ("4", "finalized_completion")
                        else:
                            with pytest.raises(RuntimeError):
                                await b.reconcile_thread(**kwargs)
                    finally:
                        await b._v7.release_lease_safely(lease)
                    state.update(adoption=False, completion=False, window=None)
                    behavior["fail"] = False
                    before_recovery = finish_calls
                    result = await b.reconcile_thread(
                        user_id=ctx.user_id, conversation_id=tid, thread_id=tid
                    )
                    expected = {
                        "1": ("5a_absent_failed", "converged_failed"),
                        "2": ("5a_absent_failed", "converged_failed"),
                        "3a": ("2", "aborted"),
                        "3b": ("3", "recovered_completion"),
                        "4": ("4", "finalized_completion"),
                        "5": ("5b", "terminal_steady"),
                    }
                    assert (result.state, result.action) == expected[window]
                    if window == "3b":
                        assert finish_calls == before_recovery
                    if window in ("1", "2"):
                        assert result.error_code == "run_interrupted_after_adoption"
                    anchor, outcome, intents = await t34_rows(pools[0], tid, handle.run_id)
                    assert outcome["adoption_commit_id"] == intents[0]["commit_id"]
                    assert outcome["adoption_anchor_revision"] == 2
                    assert intents[0]["status"] == "FINALIZED"
                    if window in ("3b", "4", "5"):
                        assert (anchor["anchor_revision"], anchor["epoch_id"]) == (3, 1)
                        assert (outcome["execution_status"], outcome["context_commit_status"]) == (
                            "COMPLETED",
                            "COMMITTED",
                        )
                        assert outcome["completion_commit_id"] == intents[1]["commit_id"]
                        assert outcome["completion_anchor_revision"] == 3
                    else:
                        assert (anchor["anchor_revision"], anchor["epoch_id"]) == (2, 1)
                        if window == "3a":
                            assert intents[1]["status"] == "ABORTED"

    run_async(scenario())


def test_pg_t34_sse_completion_queuefull_disconnect_and_publish_barrier(monkeypatch):
    async def scenario():
        async with asyncio.timeout(120), runtime_pair() as (_, pools, a, b):
            tid = str(uuid4())
            ctx = context(thread=tid, conversation=tid)
            handle, events = await run_with_subscription(a, ctx)
            terminal = [event.public_event() for event in events if event.kind in ("error", "done")]
            assert [event.event for event in terminal] == ["done"]
            assert "context_commit_status" not in terminal[0].data
            assert "reconcilable" not in terminal[0].data
            row = await one(
                pools[0], "SELECT * FROM agent_run_outcomes WHERE run_id=%s", (handle.run_id,)
            )
            assert row["sse_publish_status"] == "ENQUEUED"
            await a._finalize_v7(a._records[handle.run_id])
            assert row == await one(
                pools[0], "SELECT * FROM agent_run_outcomes WHERE run_id=%s", (handle.run_id,)
            )

            for disconnect in (False, True):
                tid = str(uuid4())
                ctx = context(thread=tid, conversation=tid)
                a._queue_capacity = 64 if disconnect else 1
                owner = SubscriptionOwner()
                handle = await a.submit(ctx, options=SubmitOptions(), subscription_owner=owner)
                if disconnect:
                    owner.close()
                await a._records[handle.run_id].task
                assert handle.subscription.closed
                if not disconnect:
                    assert handle.subscription.slow
                    assert [event async for event in handle.subscription] == []
                outcome = await one(
                    pools[0], "SELECT * FROM agent_run_outcomes WHERE run_id=%s", (handle.run_id,)
                )
                anchor = await one(
                    pools[0], "SELECT * FROM context_history_anchor WHERE thread_id=%s", (tid,)
                )
                assert (
                    outcome["execution_status"],
                    outcome["context_commit_status"],
                    outcome["sse_publish_status"],
                ) == ("COMPLETED", "COMMITTED", "INCOMPLETE")
                assert anchor["status"] == "COMMITTED"
                view = await b.get_run(
                    user_id=ctx.user_id, conversation_id=tid, run_id=handle.run_id
                )
                assert len(fields(RunView)) == 13 and view.run_status is RunStatus.COMPLETED

            a._queue_capacity = 64
            update = a._v7.repo.update_sse_publish_status

            async def fail_unknown(**kwargs):
                if kwargs["target_status"] == "UNKNOWN":
                    raise RuntimeError("injected pre-publish failure")
                return await update(**kwargs)

            monkeypatch.setattr(a._v7.repo, "update_sse_publish_status", fail_unknown)
            tid = str(uuid4())
            handle = await a.submit(
                context(thread=tid, conversation=tid),
                options=SubmitOptions(),
                subscription_owner=SubscriptionOwner(),
            )
            await a._records[handle.run_id].task
            queued = []
            while not handle.subscription._queue.empty():
                queued.append(handle.subscription._queue.get_nowait())
            assert all(event is None or event.kind not in ("done", "error") for event in queued)
            outcome = await one(
                pools[0], "SELECT * FROM agent_run_outcomes WHERE run_id=%s", (handle.run_id,)
            )
            assert outcome["sse_publish_status"] == "NOT_ATTEMPTED"
            handle.subscription.close()

    run_async(scenario())


def test_pg_t34_dual_runtime_lease_takeover_and_stale_writer_rejection():
    async def scenario():
        async with asyncio.timeout(90), runtime_pair() as (admin_config, pools, a, b):
            tid = str(uuid4())
            old = await a._v7.ensure_and_acquire_lease(
                user_id="user", conversation_id=tid, thread_id=tid
            )
            await a._v7.admit_run(ctx=old, run_id="run-1", task_id="task-1")
            async with await psycopg.AsyncConnection.connect(
                **admin_config, autocommit=True
            ) as conn:
                await conn.execute(
                    "UPDATE session_leases SET lease_expires_at="
                    "clock_timestamp()-interval '1 second' "
                    "WHERE thread_id=%s",
                    (tid,),
                )
            new = await b._v7.ensure_and_acquire_lease(
                user_id="user", conversation_id=tid, thread_id=tid
            )
            assert (old.thread_generation, old.triplet.fencing_token) == (1, 1)
            assert (new.thread_generation, new.triplet.fencing_token) == (1, 2)
            config = {"configurable": {"thread_id": tid, "checkpoint_ns": ""}}
            with fencing_scope(old), pytest.raises(StaleFencingTokenError):
                await a._graph.checkpointer.aput(config, empty_checkpoint(), {}, {})
            with pytest.raises(StaleFencingTokenError):
                await a._v7.repo.execute_tx1_prepare_intent(
                    user_id="user",
                    conversation_id=tid,
                    triplet=old.triplet,
                    owner_instance_id="rt-a",
                    commit_id=str(uuid4()),
                    task_id="task-1",
                    run_id="run-1",
                    commit_kind="TASK_COMPLETION",
                    source_node="run_finish",
                    base_checkpoint_id=None,
                    base_anchor_revision=None,
                    target_anchor_revision=1,
                    base_epoch_id=0,
                    target_epoch_id=0,
                    base_frontier_hash=None,
                    target_frontier_hash="h",
                    expected_output_channels=["task_status"],
                    expected_output_digest="d",
                    target_hot_message_ids=[],
                )
            for table in ("checkpoints", "context_commit_intent"):
                row = await one(
                    pools[0], sql.SQL("SELECT count(*) AS n FROM {}").format(sql.Identifier(table))
                )
                assert row["n"] == 0
            await b._v7.release_lease_safely(new)

    run_async(scenario())


def test_pg_t34_post_aput_state4_and_post_tx2_state5b_and_tx2_failure_no_success_sse(
    monkeypatch,
):
    async def scenario():
        import app.runtime.agent_runtime as runtime_module

        original = runtime_module.V7RunCommitHook.__init__

        async def fail_tx2(_conn):
            raise RuntimeError("injected tx2 failure")

        def inject(self, *args, **kwargs):
            original(self, *args, **kwargs)
            self.on_before_tx2_commit = fail_tx2

        monkeypatch.setattr(runtime_module.V7RunCommitHook, "__init__", inject)
        async with asyncio.timeout(90), runtime_pair() as (_, pools, a, b):
            tid = str(uuid4())
            ctx = context(thread=tid, conversation=tid)
            handle, events = await run_with_subscription(a, ctx)
            assert [e.kind for e in events if e.kind in ("error", "done")] == ["error", "done"]
            assert all(
                e.data.get("context_commit_status") == "PENDING"
                and e.data.get("reconcilable") is True
                for e in events
                if e.kind in ("error", "done")
            )
            identity = dict(user_id=ctx.user_id, conversation_id=tid, thread_id=tid)
            recovered = await b.reconcile_thread(**identity)
            assert recovered.state == "4"
            outcome = await one(
                pools[0], "SELECT * FROM agent_run_outcomes WHERE run_id=%s", (handle.run_id,)
            )
            assert (outcome["execution_status"], outcome["context_commit_status"]) == (
                "COMPLETED",
                "COMMITTED",
            )
            view = await b.get_run(user_id=ctx.user_id, conversation_id=tid, run_id=handle.run_id)
            assert view.run_status is RunStatus.COMPLETED
            assert (await b.reconcile_thread(**identity)).state == "5b"
            count = await one(
                pools[0],
                "SELECT count(*) AS n FROM context_commit_intent WHERE run_id=%s",
                (handle.run_id,),
            )
            assert count["n"] == 1

    run_async(scenario())


def test_pg_t34_tx1_crash_and_window_c_safe_abort_and_abort_vs_tx2_race(monkeypatch):
    from app.context.v7_repository import CasConflictError, CommitIntentConflictError
    from app.runtime.v7_coordinator import V7RunCommitHook

    async def scenario():
        async with asyncio.timeout(120), runtime_pair() as (_, pools, a, b):
            original_init = V7RunCommitHook.__init__
            fault = {"point": "tx1"}

            async def raise_injected(_conn):
                raise RuntimeError("injected transaction failure")

            def inject(hook, *args, **kwargs):
                original_init(hook, *args, **kwargs)
                if fault["point"] == "tx1":
                    hook.on_before_tx1_commit = raise_injected
                elif fault["point"] == "tx2":
                    hook.on_before_tx2_commit = raise_injected

            monkeypatch.setattr(V7RunCommitHook, "__init__", inject)
            thread = str(uuid4())
            ctx = context(thread=thread, conversation=thread)
            failed, _ = await run_with_subscription(a, ctx)
            count = await one(
                pools[0],
                "SELECT count(*) AS n FROM context_commit_intent WHERE run_id=%s",
                (failed.run_id,),
            )
            assert count["n"] == 0
            fault["point"] = None
            replacement = context(thread=thread, conversation=thread)
            handle, _ = await run_with_subscription(b, replacement, SubmitOptions("new_task"))
            view = await b.get_run(
                user_id=ctx.user_id, conversation_id=thread, run_id=handle.run_id
            )
            assert view.run_status is RunStatus.COMPLETED

            # Force a crash after TX1, before the run_finish regular writes are stored.
            fault["point"] = "writes"
            saver = a._graph.checkpointer
            original_writes = saver.aput_writes
            original_put = saver.aput
            original_prepare = V7RunCommitHook.prepare_completion_commit
            stopped = False

            async def stop_after_prepare(hook, *args, **kwargs):
                nonlocal stopped
                await original_prepare(hook, *args, **kwargs)
                if fault["point"] == "writes":
                    stopped = True

            async def interrupted_writes(config, writes, task_id, task_path=""):
                names = {channel for channel, _ in writes}
                if stopped and names == RUN_FINISH_CHANNELS:
                    raise RuntimeError("injected before pending writes")
                if stopped and any(name in ("__error__", "__interrupt__") for name in names):
                    return None
                return await original_writes(config, writes, task_id, task_path)

            async def interrupted_put(config, checkpoint, metadata, new_versions):
                if stopped and fault["point"] == "writes":
                    raise RuntimeError("injected before completion checkpoint")
                return await original_put(config, checkpoint, metadata, new_versions)

            monkeypatch.setattr(V7RunCommitHook, "prepare_completion_commit", stop_after_prepare)
            monkeypatch.setattr(saver, "aput_writes", interrupted_writes)
            monkeypatch.setattr(saver, "aput", interrupted_put)
            thread = str(uuid4())
            ctx = context(thread=thread, conversation=thread)
            interrupted, _ = await run_with_subscription(a, ctx)
            assert stopped
            intent = await one(
                pools[0],
                "SELECT * FROM context_commit_intent WHERE run_id=%s",
                (interrupted.run_id,),
            )
            assert intent["status"] == "PREPARED"
            identity = dict(user_id=ctx.user_id, conversation_id=thread, thread_id=thread)
            result = await b.reconcile_thread(**identity)
            assert result.state == "2"
            intent = await one(
                pools[0],
                "SELECT * FROM context_commit_intent WHERE commit_id=%s",
                (intent["commit_id"],),
            )
            outcome = await one(
                pools[0],
                "SELECT * FROM agent_run_outcomes WHERE run_id=%s",
                (interrupted.run_id,),
            )
            assert intent["status"] == "ABORTED"
            assert (outcome["execution_status"], outcome["context_commit_status"]) == (
                "FAILED",
                "FAILED",
            )
            assert outcome["error"]["code"] == "context_commit_aborted"
            with pytest.raises(RuntimeRequestError) as exc:
                await b.submit(context(thread=thread, conversation=thread), options=SubmitOptions())
            assert exc.value.code == "explicit_new_task_required"
            replacement, _ = await run_with_subscription(
                b, context(thread=thread, conversation=thread), SubmitOptions("new_task")
            )
            replacement_outcome = await one(
                pools[0],
                "SELECT * FROM agent_run_outcomes WHERE run_id=%s",
                (replacement.run_id,),
            )
            assert replacement_outcome["execution_status"] == "COMPLETED"

            # The graph now reaches the actual checkpoint, but its TX2 is rolled back.
            fault["point"] = "tx2"
            stopped = False
            thread = str(uuid4())
            ctx = context(thread=thread, conversation=thread)
            interrupted, _ = await run_with_subscription(a, ctx)
            intent = await one(
                pools[0],
                "SELECT * FROM context_commit_intent WHERE run_id=%s",
                (interrupted.run_id,),
            )
            assert intent["status"] == "PREPARED"
            recovery_ctx = await b._v7.ensure_and_acquire_lease(
                user_id=ctx.user_id, conversation_id=thread, thread_id=thread
            )
            try:
                saved = await b._graph.checkpointer.aget_tuple(
                    {"configurable": {"thread_id": thread}}
                )
                assert saved.config["configurable"]["checkpoint_id"] != intent["base_checkpoint_id"]

                async def finalize():
                    return await b._v7_recovery._finalize_intent_tx2(
                        ctx=recovery_ctx, intent=intent, saved=saved
                    )

                async def abort():
                    return await b._v7.repo.abort_commit_intent(
                        user_id=ctx.user_id,
                        conversation_id=thread,
                        triplet=recovery_ctx.triplet,
                        owner_instance_id="rt-b",
                        commit_id=intent["commit_id"],
                    )

                results = await asyncio.gather(finalize(), abort(), return_exceptions=True)
                errors = [result for result in results if isinstance(result, Exception)]
                assert len(errors) == 1
                assert isinstance(errors[0], (CasConflictError, CommitIntentConflictError))
                final_intent = await one(
                    pools[0],
                    "SELECT * FROM context_commit_intent WHERE commit_id=%s",
                    (intent["commit_id"],),
                )
                outcome = await one(
                    pools[0],
                    "SELECT * FROM agent_run_outcomes WHERE run_id=%s",
                    (interrupted.run_id,),
                )
                assert outcome["active_commit_id"] is None
                assert (final_intent["status"], outcome["context_commit_status"]) in (
                    ("FINALIZED", "COMMITTED"),
                    ("ABORTED", "FAILED"),
                )
            finally:
                await b._v7.release_lease_safely(recovery_ctx)

    run_async(scenario())


def test_pg_t34_pending_writes_complete_state3_and_partial_state7_freeze_manual_reconcile(
    monkeypatch,
):
    import app.graph.builder as graph_builder
    from app.graph.contracts import GraphProtocolError
    from app.runtime.v7_coordinator import V7RunCommitHook

    original_finish = graph_builder.run_finish_node
    calls = 0

    async def counted_finish(state, runtime):
        nonlocal calls
        calls += 1
        return await original_finish(state, runtime)

    monkeypatch.setattr(graph_builder, "run_finish_node", counted_finish)

    async def scenario():
        async with asyncio.timeout(180), runtime_pair() as (admin_config, pools, a, b):
            saver = a._graph.checkpointer
            real_writes, real_put = saver.aput_writes, saver.aput
            real_prepare = V7RunCommitHook.prepare_completion_commit
            armed = False
            captured = False
            writes_done = asyncio.Event()

            async def arm_after_prepare(hook, *args, **kwargs):
                nonlocal armed
                await real_prepare(hook, *args, **kwargs)
                armed = True

            async def capture_writes(config, writes, task_id, task_path=""):
                await real_writes(config, writes, task_id, task_path)
                names = {name for name, _ in writes}
                if names == RUN_FINISH_CHANNELS:
                    writes_done.set()

            async def interrupt_put(config, checkpoint, metadata, new_versions):
                nonlocal armed, captured
                if armed:
                    await writes_done.wait()
                    armed, captured = False, True
                    raise RuntimeError("injected crash after pending writes")
                return await real_put(config, checkpoint, metadata, new_versions)

            monkeypatch.setattr(saver, "aput_writes", capture_writes)
            monkeypatch.setattr(saver, "aput", interrupt_put)
            monkeypatch.setattr(V7RunCommitHook, "prepare_completion_commit", arm_after_prepare)

            for partial in (False, True):
                captured = False
                writes_done.clear()
                tid = str(uuid4())
                ctx = context(thread=tid, conversation=tid)
                handle, _ = await run_with_subscription(a, ctx)
                assert captured
                before = calls
                intent = await one(
                    pools[0],
                    "SELECT * FROM context_commit_intent WHERE run_id=%s",
                    (handle.run_id,),
                )
                assert intent["status"] == "PREPARED"
                saved = await b._graph.checkpointer.aget_tuple({"configurable": {"thread_id": tid}})
                assert saved.config["configurable"]["checkpoint_id"] == intent["base_checkpoint_id"]
                missing = None
                if partial:
                    async with await psycopg.AsyncConnection.connect(
                        **admin_config, autocommit=True, row_factory=dict_row
                    ) as admin:
                        cur = await admin.execute(
                            "DELETE FROM checkpoint_writes WHERE ctid=(SELECT ctid "
                            "FROM checkpoint_writes WHERE thread_id=%s AND checkpoint_ns='' "
                            "AND checkpoint_id=%s AND idx >= 0 ORDER BY idx DESC LIMIT 1) "
                            "RETURNING *",
                            (tid, intent["base_checkpoint_id"]),
                        )
                        missing = await cur.fetchone()
                        assert missing is not None
                identity = dict(user_id=ctx.user_id, conversation_id=tid, thread_id=tid)
                result = await b.reconcile_thread(**identity)
                if partial:
                    assert result.state == "7_frozen"
                    outcome = await one(
                        pools[0],
                        "SELECT * FROM agent_run_outcomes WHERE run_id=%s",
                        (handle.run_id,),
                    )
                    assert (outcome["execution_status"], outcome["context_commit_status"]) == (
                        "FAILED",
                        "PENDING",
                    )
                    assert outcome["error"]["code"] == "context_commit_rejected"
                    view = await b.get_run(
                        user_id=ctx.user_id, conversation_id=tid, run_id=handle.run_id
                    )
                    assert view.run_status is RunStatus.FAILED
                    assert view.error["context_commit_status"] == "PENDING"
                    assert view.error["reconcilable"] is True
                    with pytest.raises(RuntimeRequestError) as exc:
                        await b.submit(
                            context(thread=tid, conversation=tid), options=SubmitOptions()
                        )
                    assert exc.value.code == "context_commit_rejected"
                    assert (await b.reconcile_thread(**identity)).state == "7_frozen"
                    lease = await b._v7.ensure_and_acquire_lease(**identity)
                    try:
                        with pytest.raises(GraphProtocolError, match="existing regular writes"):
                            await b.manual_reconcile_abort(ctx=lease, commit_id=intent["commit_id"])
                        async with await psycopg.AsyncConnection.connect(
                            **admin_config, autocommit=True
                        ) as admin:
                            columns = list(missing)
                            await admin.execute(
                                sql.SQL("INSERT INTO checkpoint_writes ({}) VALUES ({})").format(
                                    sql.SQL(",").join(map(sql.Identifier, columns)),
                                    sql.SQL(",").join(sql.Placeholder() for _ in columns),
                                ),
                                tuple(missing[column] for column in columns),
                            )
                        result = await b.manual_reconcile_unfreeze_and_recover(
                            ctx=lease, commit_id=intent["commit_id"]
                        )
                    finally:
                        await b._v7.release_lease_safely(lease)
                assert result.state == "3"
                assert calls == before
                outcome = await one(
                    pools[0],
                    "SELECT * FROM agent_run_outcomes WHERE run_id=%s",
                    (handle.run_id,),
                )
                assert (outcome["execution_status"], outcome["context_commit_status"]) == (
                    "COMPLETED",
                    "COMMITTED",
                )

    run_async(scenario())


def test_pg_t34_refund_succeeded_before_crash_and_readonly_reconcile_no_duplicate_effect():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from app.domain.refunds import (
        MockRefundService,
        OriginalRefundCall,
        RefundBusinessContext,
        application_subject,
    )
    from app.tools.executor import ToolExecutor
    from app.tools.models import PolicyDecision
    from app.tools.policy import ToolPolicy
    from app.workflows.approvals import (
        ApprovalService,
        InterruptBindingRequest,
        LocalDemoApprovalActor,
    )

    async def scenario():
        async with asyncio.timeout(90), runtime_pair() as (admin, pools, a, b):

            async def prepare(runtime, tid, *, pending=False):
                ctx = context(thread=tid, conversation=tid)
                identity = dict(user_id=ctx.user_id, conversation_id=tid, thread_id=tid)
                lease = await runtime._v7.ensure_and_acquire_lease(**identity)
                run_id, task_id = str(uuid4()), str(uuid4())
                operation, application, approval = uuid4(), uuid4(), uuid4()
                order = str(uuid4())
                await runtime._v7.admit_run(ctx=lease, run_id=run_id, task_id=task_id)
                async with await psycopg.AsyncConnection.connect(**admin, autocommit=True) as conn:
                    await conn.execute(
                        "INSERT INTO demo_orders VALUES (%s,%s,10,'USD','paid',false,now())",
                        (order, ctx.user_id),
                    )
                call = OriginalRefundCall(
                    "call", "refund_order", "1", {"order_id": order}, {"order_id": order}
                )
                business = RefundBusinessContext(
                    ctx.user_id,
                    task_id,
                    run_id,
                    tid,
                    tid,
                    task_id,
                    str(operation),
                    str(application),
                    str(approval),
                    call.call_digest(),
                )
                service, approvals = MockRefundService(pools[0]), ApprovalService(pools[0])
                with fencing_scope(lease):
                    await service.prepare_application(context=business, original_call=call)
                    row = await one(
                        pools[0],
                        "SELECT * FROM refund_requests WHERE application_id=%s",
                        (application,),
                    )
                    registered = await approvals.register_pending(
                        approval_id=str(approval), subject=application_subject(row)
                    )
                    if not pending:
                        await approvals.bind_interrupt(
                            str(approval),
                            InterruptBindingRequest(
                                "interrupt",
                                "child",
                                "checkpoint",
                                registered["subject_digest"],
                                "PENDING",
                            ),
                        )
                        await approvals.decide(
                            str(approval),
                            actor=LocalDemoApprovalActor().get_actor(),
                            decision="APPROVED",
                            expected_subject_digest=registered["subject_digest"],
                        )
                return (
                    ctx,
                    identity,
                    lease,
                    run_id,
                    task_id,
                    operation,
                    application,
                    approval,
                    order,
                    business,
                    call,
                )

            tid = str(uuid4())
            (
                ctx,
                identity,
                lease,
                run_id,
                task_id,
                operation,
                application,
                approval,
                order,
                business,
                call,
            ) = await prepare(b, tid)
            try:
                with fencing_scope(lease):
                    await MockRefundService(pools[0]).execute_original(
                        context=business, order_id=order
                    )
                refund = await one(
                    pools[0],
                    "SELECT * FROM refund_requests WHERE application_id=%s",
                    (application,),
                )
                assert refund["execution_result"]["amount"] == "10.00"
                async with await psycopg.AsyncConnection.connect(**admin, autocommit=True) as conn:
                    from psycopg.types.json import Jsonb

                    await conn.execute(
                        "UPDATE agent_run_outcomes SET execution_status='FAILED', "
                        "task_status='failed', error=%s, ended_at=now() WHERE run_id=%s",
                        (Jsonb({"code": "agent_execution_failed"}), run_id),
                    )
            finally:
                await b._v7.release_lease_safely(lease)

            async def layer2_must_not_run(*args, **kwargs):
                raise AssertionError("Layer 2 must not run when Layer 1 short-circuits")

            b._v7_recovery._inspect_refund_checkpoint = layer2_must_not_run
            recovered = await b.reconcile_thread(**identity)
            assert recovered.state == "5a_reconcile_required"
            outcome = await one(
                pools[0], "SELECT * FROM agent_run_outcomes WHERE run_id=%s", (run_id,)
            )
            assert outcome["execution_status"] == "FAILED"
            assert outcome["error"]["code"] == "run_interrupted_reconcile_required"
            with pytest.raises(RuntimeRequestError):
                await b.submit(ctx, options=SubmitOptions("new_task"))

            pending_tid = str(uuid4())
            (
                pending_ctx,
                pending_identity,
                pending_lease,
                pending_run,
                _,
                _,
                _,
                pending_approval,
                _,
                _,
                _,
            ) = await prepare(a, pending_tid, pending=True)
            async with await psycopg.AsyncConnection.connect(**admin, autocommit=True) as conn:
                await conn.execute(
                    "UPDATE agent_run_outcomes SET execution_status='FAILED', "
                    "task_status='failed', ended_at=now() WHERE run_id=%s",
                    (pending_run,),
                )
            await a._v7.release_lease_safely(pending_lease)
            takeover = await b._v7.ensure_and_acquire_lease(**pending_identity)
            try:
                approval_row = await one(
                    pools[0], "SELECT * FROM approvals WHERE approval_id=%s", (pending_approval,)
                )
                with fencing_scope(pending_lease), pytest.raises(StaleFencingTokenError):
                    await ApprovalService(pools[0]).bind_interrupt(
                        str(pending_approval),
                        InterruptBindingRequest(
                            "interrupt",
                            "child",
                            "checkpoint",
                            approval_row["subject_digest"],
                            "PENDING",
                        ),
                    )
                bound_row = await one(
                    pools[0],
                    "SELECT interrupt_id FROM approvals WHERE approval_id=%s",
                    (pending_approval,),
                )
                assert bound_row["interrupt_id"] is None
            finally:
                await b._v7.release_lease_safely(takeover)
            with pytest.raises(RuntimeRequestError) as exc:
                await b.submit(pending_ctx, options=SubmitOptions("new_task"))
            assert exc.value.code == "execution_uncertain"
            pending_recovery = await b.reconcile_thread(**pending_identity)
            assert (pending_recovery.state, pending_recovery.error_code) == (
                "5a_unknown",
                "state_unavailable",
            )

            expired_tid = str(uuid4())
            (
                _,
                _,
                expired_lease,
                _,
                _,
                _,
                _,
                _,
                expired_order,
                expired_business,
                _,
            ) = await prepare(a, expired_tid)
            try:
                async with await psycopg.AsyncConnection.connect(**admin, autocommit=True) as conn:
                    await conn.execute(
                        "UPDATE session_leases SET lease_expires_at=clock_timestamp() "
                        "- interval '1 second' WHERE thread_id=%s",
                        (expired_tid,),
                    )
                with fencing_scope(expired_lease), pytest.raises(StaleFencingTokenError):
                    await MockRefundService(pools[0]).execute_original(
                        context=expired_business, order_id=expired_order
                    )
            finally:
                await a._v7.release_lease_safely(expired_lease)

            stale_tid = str(uuid4())
            (
                _,
                stale_identity,
                lease_a,
                _,
                _,
                _,
                stale_application,
                _,
                stale_order,
                stale_business,
                _,
            ) = await prepare(a, stale_tid)
            assert lease_a.triplet.fencing_token == 1
            await a._v7.release_lease_safely(lease_a)
            lease_b = await b._v7.ensure_and_acquire_lease(**stale_identity)
            try:
                assert lease_b.triplet.fencing_token == 2
                with fencing_scope(lease_a), pytest.raises(StaleFencingTokenError):
                    await MockRefundService(pools[0]).execute_original(
                        context=stale_business, order_id=stale_order
                    )
                row = await one(
                    pools[0],
                    "SELECT status FROM refund_requests WHERE application_id=%s",
                    (stale_application,),
                )
                order_row = await one(
                    pools[0],
                    "SELECT is_refunded FROM demo_orders WHERE order_id=%s",
                    (stale_order,),
                )
                assert row["status"] == "PENDING" and order_row["is_refunded"] is False
            finally:
                await b._v7.release_lease_safely(lease_b)

            lease = await b._v7.ensure_and_acquire_lease(**identity)
            try:
                kwargs = dict(
                    ctx=lease,
                    source_run_id=run_id,
                    task_id=task_id,
                    operation_id=operation,
                    source_approval_id=approval,
                    source_application_id=application,
                    source_call_id="call",
                    expected_call_digest=refund["args_digest"],
                    checkpoint_ns="child",
                    checkpoint_id="checkpoint",
                    reconcile_run_id=str(uuid4()),
                )
                first, binding, recovery = await b._v7_recovery.admit_or_takeover_reconcile_run(
                    **kwargs
                )
                second, _, _ = await b._v7_recovery.admit_or_takeover_reconcile_run(**kwargs)
                assert first == second == binding["reconcile_run_id"]
                assert recovery.allow_model is False
                outcome = await one(
                    pools[0], "SELECT * FROM agent_run_outcomes WHERE run_id=%s", (first,)
                )
                assert outcome["execution_mode"] == "RECONCILE"
                count = await one(
                    pools[0],
                    "SELECT count(*) AS n FROM reconcile_run_bindings WHERE operation_id=%s",
                    (operation,),
                )
                assert count["n"] == 1
                for name in (
                    "refund_order",
                    "prepare_refund_application",
                    "register_refund_approval",
                    "close_refund_application",
                    "write_preferences",
                ):
                    handler = AsyncMock()
                    definition = SimpleNamespace(
                        metadata=SimpleNamespace(
                            name=name, has_business_side_effects=False, read_only=True
                        ),
                        handler=handler,
                    )
                    registry = SimpleNamespace(get=lambda _, definition=definition: definition)
                    scope = SimpleNamespace(
                        run_usage=lambda: None, remaining_active_seconds=lambda: 10
                    )
                    execution_context = SimpleNamespace(execution_mode="reconcile", scope=scope)
                    executor = ToolExecutor(registry, ToolPolicy())
                    call = SimpleNamespace(name=name, raw_args={}, call_id="forged")
                    decision = await executor.assess(call, context=execution_context)
                    assert decision.decision is PolicyDecision.DENY
                    assert decision.code == "reconcile_read_only"
                    execution = await executor.execute(call, context=execution_context)
                    assert execution.status == "policy_denied"
                    handler.assert_not_awaited()
                count = await one(
                    pools[0],
                    "SELECT count(*) AS n FROM refund_requests "
                    "WHERE operation_id=%s AND status='SUCCEEDED'",
                    (operation,),
                )
                assert count["n"] == 1
            finally:
                await b._v7.release_lease_safely(lease)

    run_async(scenario())


def test_pg_t34_legacy_bootstrap_priority1_and_override_migration():
    from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

    from app.context.frontier import compute_summary_content_hash
    from app.runtime.models import TaskStatus
    from app.runtime.v7_coordinator import resolve_override_state

    async def scenario():
        async with asyncio.timeout(90), runtime_pair() as (admin, pools, _, b):
            tid = str(uuid4())
            ctx = context(thread=tid, conversation=tid)
            identity = dict(user_id=ctx.user_id, conversation_id=tid, thread_id=tid)
            sid, old_task, old_run = str(uuid4()), str(uuid4()), str(uuid4())
            summary_text = "Legacy compacted history."
            summary_hash = compute_summary_content_hash(summary_text)
            lease = await b._v7.ensure_and_acquire_lease(**identity)
            try:
                async with await psycopg.AsyncConnection.connect(**admin, autocommit=True) as conn:
                    await conn.execute(
                        "INSERT INTO context_summary(user_id,conversation_id,thread_generation,"
                        "summary_id,version,text,archive_refs,message_ids,input_hash,"
                        "source_checkpoint_id,policy_version,model_version,prompt_version) "
                        "VALUES (%s,%s,1,%s,1,%s,%s,%s,%s,%s,'p','m','v')",
                        (
                            ctx.user_id,
                            tid,
                            sid,
                            summary_text,
                            [],
                            ["m1"],
                            summary_hash,
                            "legacy-source",
                        ),
                    )
                values = {
                    "messages": [
                        HumanMessage(id="m1", content="hi"),
                        AIMessage(id="m2", content="hello"),
                    ],
                    "public_message_metadata": {
                        mid: {"task_id": old_task, "run_id": old_run, "task_status": "completed"}
                        for mid in ("m1", "m2")
                    },
                    "task_status": TaskStatus.NEEDS_INPUT,
                    "user_id": ctx.user_id,
                    "conversation_id": tid,
                    "workflow_id": old_task,
                    "model_call_usage": {"model_attempts": 0},
                    "run_usage": {"tool_calls": 0, "active_elapsed_ms": 0},
                    "pending_task": {
                        "user_id": ctx.user_id,
                        "conversation_id": tid,
                        "task_id": old_task,
                        "workflow_id": old_task,
                        "task_type": "order_query",
                        "task_goal": "Find order",
                        "missing_fields": ["order_id"],
                        "clarification_question": "Which order?",
                    },
                    "task_message_ids": ["m1", "m2"],
                    "task_id": old_task,
                    "run_id": old_run,
                    "context_history": [
                        [
                            SystemMessage(id=f"summary:{sid}", content=summary_text),
                            AIMessage(id="m2", content="hello"),
                        ]
                    ],
                    "context_ref": None,
                }
                checkpoint = empty_checkpoint()
                checkpoint["channel_values"] = values
                checkpoint["channel_versions"] = {
                    key: "00000000000000000000000000000001.0.0" for key in values
                }
                with fencing_scope(lease):
                    await b._graph.checkpointer.aput(
                        {"configurable": {"thread_id": tid, "checkpoint_ns": ""}},
                        checkpoint,
                        {"source": "loop", "step": 0},
                        checkpoint["channel_versions"],
                    )
                for table in ("context_history_anchor", "context_run_override"):
                    count = await one(
                        pools[1],
                        sql.SQL("SELECT count(*) AS n FROM {} WHERE thread_id=%s").format(
                            sql.Identifier(table)
                        ),
                        (tid,),
                    )
                    assert count["n"] == 0
                saved = await b._graph.checkpointer.aget_tuple({"configurable": {"thread_id": tid}})
                checkpoint_id = saved.config["configurable"]["checkpoint_id"]
                expected_frontier, _, _ = compute_checkpoint_frontier(
                    saved.checkpoint["channel_values"]
                )

                async def summary_loader(summary_id):
                    row = await one(
                        pools[1],
                        "SELECT text FROM context_summary WHERE user_id=%s "
                        "AND conversation_id=%s AND thread_generation=1 AND summary_id=%s",
                        (ctx.user_id, tid, summary_id),
                    )
                    return row["text"] if row else None

                anchor = await b._v7.bootstrap_legacy_anchor_if_needed(
                    ctx=lease,
                    checkpoint_id=checkpoint_id,
                    values=saved.checkpoint["channel_values"],
                    summary_loader=summary_loader,
                )
                assert (anchor["anchor_revision"], anchor["status"], anchor["frontier_hash"]) == (
                    1,
                    "COMMITTED",
                    expected_frontier.frontier_hash,
                )
                async with pools[1].connection() as conn:
                    rows = await (
                        await conn.execute(
                            "SELECT * FROM context_run_override WHERE thread_id=%s", (tid,)
                        )
                    ).fetchall()
                assert len(rows) == 1
                override_row = rows[0]
                assert (
                    override_row["legacy_migrated"],
                    override_row["status"],
                    override_row["bound_checkpoint_id"],
                    override_row["summary_id"],
                    override_row["summary_content_hash"],
                ) == (
                    True,
                    "CHECKPOINT_BOUND",
                    checkpoint_id,
                    sid,
                    summary_hash,
                )
                assert resolve_override_state(
                    root_override_id=None,
                    child_override_id=None,
                    db_override=override_row,
                    task_id=old_task,
                    current_checkpoint_id=checkpoint_id,
                    current_frontier_hash=anchor["frontier_hash"],
                ) == {"action": "use_legacy", "override_id": override_row["override_id"]}
            finally:
                await b._v7.release_lease_safely(lease)

            handle, _ = await run_with_subscription(b, ctx, SubmitOptions("new_task"))
            anchor, outcome, _ = await t34_rows(pools[1], tid, handle.run_id)
            assert (outcome["execution_status"], outcome["context_commit_status"]) == (
                "COMPLETED",
                "COMMITTED",
            )
            assert (anchor["anchor_revision"], anchor["status"]) == (2, "COMMITTED")

    run_async(scenario())


def test_pg_t34_hitl_interrupt_resume_state5a_and_conflict_block_tombstone():
    from uuid import UUID

    from test_refund_full_controlled import Provider

    from app.agents.types import TaskType
    from app.domain.orders import MockOrderService, OrderRepository
    from app.domain.refunds import MockRefundService
    from app.graph.specialists.refund.builder import build_refund_graph
    from app.tools.executor import ToolExecutor
    from app.tools.implementations.orders import order_tools
    from app.tools.implementations.refunds import refund_node_tools, refund_order_tool
    from app.tools.policy import ToolPolicy
    from app.tools.registry import ToolRegistry
    from app.workflows.approvals import ApprovalReference, ApprovalService, LocalDemoApprovalActor

    scopes = frozenset({"orders:read", "refunds:request"})

    def make_refund_runtime(pool, order_pool, owner, order_id, *, resumed=False):
        class OrderProvider(Provider):
            def __init__(self):
                super().__init__()
                self.order_tool_calls = int(resumed)
                self.structured_model = ControlledModel(
                    [route(TaskType.REFUND_APPLY, entities={"order_id": order_id})]
                )

            async def ainvoke(self, messages):
                from langchain_core.messages import AIMessage, ToolMessage

                if any(isinstance(message, ToolMessage) for message in messages):
                    return AIMessage(content="Refund completed.")
                result = await super().ainvoke(messages)
                if result.tool_calls:
                    result.tool_calls[0]["args"]["order_id"] = order_id
                return result

        orders = MockOrderService(OrderRepository(order_pool))
        refunds, approvals = MockRefundService(pool), ApprovalService(pool)
        registry = ToolRegistry()
        for definition in (
            *order_tools(orders, timeout_seconds=1, max_retries=0),
            *refund_node_tools(refunds, approvals, timeout_seconds=1),
            refund_order_tool(refunds, timeout_seconds=1),
        ):
            registry.register(definition)
        registry.freeze()
        gateway = ModelGateway(
            OrderProvider(), ModelCallLimits(8, 5, 0), context_window=8192, output_reserve=128
        )
        executor = ToolExecutor(registry, ToolPolicy(), approval_service=approvals)
        specialist = build_refund_graph(
            gateway=gateway,
            registry=registry,
            executor=executor,
            approval_service=approvals,
            refund_service=refunds,
        )
        other = successful_specialist()
        graph = build_supervisor_graph(
            gateway=gateway,
            checkpointer=FencedPostgresSaver(pool),
            specialists={
                AgentType.ORDER: other,
                AgentType.REFUND: specialist,
                AgentType.KNOWLEDGE: other,
            },
        )
        runtime = AgentRuntime(
            graph,
            run_limits=RunLimits(30, 12),
            v7_repository=V7ContextRepository(pool),
            owner_instance_id=owner,
            approval_service=approvals,
            refund_service=refunds,
            scope_resolver=lambda _u: scopes,
        )
        return runtime, approvals

    async def scenario():
        async with (
            asyncio.timeout(180),
            disposable_runtime_db() as (admin, pools),
            AsyncConnectionPool(
                open=False, kwargs={**pools[0].kwargs, "row_factory": tuple_row}
            ) as order_pool,
        ):
            for part in (1, 2, 3):
                tid, order_id = str(uuid4()), f"order-{uuid4()}"
                ctx = replace(
                    context(thread=tid, conversation=tid, message=f"Refund order {order_id}"),
                    permission_scopes=scopes,
                )
                identity = dict(user_id=ctx.user_id, conversation_id=tid, thread_id=tid)
                async with await psycopg.AsyncConnection.connect(**admin, autocommit=True) as conn:
                    await conn.execute(
                        "INSERT INTO demo_orders VALUES (%s,%s,10,'CNY','paid',false,now())",
                        (order_id, ctx.user_id),
                    )
                a, approvals = make_refund_runtime(pools[0], order_pool, f"rt-a-{part}", order_id)
                b, _ = make_refund_runtime(
                    pools[1], order_pool, f"rt-b-{part}", order_id, resumed=True
                )
                try:
                    handle, _ = await run_with_subscription(a, ctx)
                    outcome = await one(
                        pools[0],
                        "SELECT * FROM agent_run_outcomes WHERE run_id=%s",
                        (handle.run_id,),
                    )
                    approval = await one(
                        pools[0],
                        "SELECT * FROM approvals WHERE "
                        "application_id IN (SELECT application_id FROM "
                        "refund_requests WHERE thread_id=%s)",
                        (tid,),
                    )
                    refund = await one(
                        pools[0], "SELECT * FROM refund_requests WHERE thread_id=%s", (tid,)
                    )
                    lease_row = await one(
                        pools[0], "SELECT * FROM session_leases WHERE thread_id=%s", (tid,)
                    )
                    assert outcome["execution_status"] == "WAITING_APPROVAL"
                    assert approval["interrupt_id"] is not None
                    assert refund["status"] == "PENDING" and lease_row["status"] == "RELEASED"
                    if part == 1:
                        actor = LocalDemoApprovalActor().get_actor()
                        await b.decide_approval(
                            ApprovalReference(str(approval["approval_id"])),
                            actor=actor,
                            decision="APPROVED",
                            expected_subject_digest=approval["subject_digest"],
                        )
                        accepted = await b.resume_approval(
                            ApprovalReference(str(approval["approval_id"])), actor=actor
                        )
                        await b._records[accepted.run_id].task
                        refund = await one(
                            pools[1], "SELECT * FROM refund_requests WHERE thread_id=%s", (tid,)
                        )
                        order = await one(
                            pools[1], "SELECT * FROM demo_orders WHERE order_id=%s", (order_id,)
                        )
                        outcome = await one(
                            pools[1],
                            "SELECT * FROM agent_run_outcomes WHERE run_id=%s",
                            (accepted.run_id,),
                        )
                        anchor = await one(
                            pools[1],
                            "SELECT * FROM context_history_anchor WHERE "
                            "thread_id=%s AND status='COMMITTED'",
                            (tid,),
                        )
                        assert refund["status"] == "SUCCEEDED" and order["is_refunded"] is True
                        assert (outcome["execution_status"], outcome["context_commit_status"]) == (
                            "COMPLETED",
                            "COMMITTED",
                        )
                        saved = await b._graph.checkpointer.aget_tuple(
                            {"configurable": {"thread_id": tid}}
                        )
                        expected_frontier, _, _ = compute_checkpoint_frontier(
                            saved.checkpoint["channel_values"]
                        )
                        assert (anchor["anchor_revision"], anchor["status"]) == (2, "COMMITTED")
                        assert anchor["frontier_hash"] == expected_frontier.frontier_hash
                        continue
                    async with await psycopg.AsyncConnection.connect(
                        **admin, autocommit=True
                    ) as conn:
                        async with conn.transaction():
                            if part == 2:
                                await conn.execute(
                                    "UPDATE approvals SET interrupt_id=NULL, "
                                    "checkpoint_ns=NULL, checkpoint_id=NULL "
                                    "WHERE approval_id=%s",
                                    (approval["approval_id"],),
                                )
                            else:
                                await conn.execute(
                                    "DELETE FROM approvals WHERE approval_id=%s",
                                    (approval["approval_id"],),
                                )
                                await conn.execute(
                                    "UPDATE refund_requests SET status='REJECTED', "
                                    "rejection_code='test_conflict' WHERE "
                                    "application_id=%s",
                                    (refund["application_id"],),
                                )
                            await conn.execute(
                                "UPDATE agent_run_outcomes SET execution_status='RUNNING', "
                                "task_status='running', ended_at=NULL WHERE run_id=%s",
                                (handle.run_id,),
                            )
                    reservation_config = {
                        "configurable": {
                            "thread_id": tid,
                            "checkpoint_ns": "v203-reservation:" + outcome["task_id"],
                        }
                    }
                    if part == 2:
                        lease = await a._v7.ensure_and_acquire_lease(**identity)
                        try:
                            saved = await a._graph.checkpointer.aget_tuple(reservation_config)
                            assert saved is not None
                            checkpoint = empty_checkpoint()
                            checkpoint["channel_values"] = {
                                **saved.checkpoint["channel_values"],
                                "inflight": True,
                            }
                            checkpoint["channel_versions"] = {
                                key: checkpoint["id"] for key in checkpoint["channel_values"]
                            }
                            with fencing_scope(lease):
                                await a._graph.checkpointer.aput(
                                    saved.config,
                                    checkpoint,
                                    {"source": "update", "step": -1, "parents": {}},
                                    checkpoint["channel_versions"],
                                )
                        finally:
                            await a._v7.release_lease_safely(lease)
                    result = await b.reconcile_thread(**identity)
                    outcome = await one(
                        pools[1],
                        "SELECT * FROM agent_run_outcomes WHERE run_id=%s",
                        (handle.run_id,),
                    )
                    if part == 2:
                        assert result.state == "5a_waiting_approval"
                        approval = await one(
                            pools[1],
                            "SELECT * FROM approvals WHERE approval_id=%s",
                            (approval["approval_id"],),
                        )
                        assert all(
                            approval[k] is not None
                            for k in ("interrupt_id", "checkpoint_ns", "checkpoint_id")
                        )
                        assert outcome["execution_status"] == "WAITING_APPROVAL"
                        saved = await b._graph.checkpointer.aget_tuple(reservation_config)
                        assert saved.checkpoint["channel_values"]["inflight"] is False
                        actor = LocalDemoApprovalActor().get_actor()
                        await b.decide_approval(
                            ApprovalReference(str(approval["approval_id"])),
                            actor=actor,
                            decision="APPROVED",
                            expected_subject_digest=approval["subject_digest"],
                        )
                        accepted = await b.resume_approval(
                            ApprovalReference(str(approval["approval_id"])), actor=actor
                        )
                        await b._records[accepted.run_id].task
                        refund = await one(
                            pools[1],
                            "SELECT status FROM refund_requests WHERE thread_id=%s",
                            (tid,),
                        )
                        outcome = await one(
                            pools[1],
                            "SELECT * FROM agent_run_outcomes WHERE run_id=%s",
                            (accepted.run_id,),
                        )
                        assert refund["status"] == "SUCCEEDED"
                        assert (outcome["execution_status"], outcome["context_commit_status"]) == (
                            "COMPLETED",
                            "COMMITTED",
                        )
                        continue
                    assert result.state == "5a_conflict"
                    block = await one(
                        pools[1],
                        "SELECT * FROM approval_conflict_blocks WHERE block_id=%s",
                        (result.conflict_block_id,),
                    )
                    assert (block["status"], block["version"]) == ("ACTIVE", 1)
                    assert outcome["execution_status"] == "FAILED"
                    assert outcome["error"]["code"] == "approval_interrupt_conflict"
                    with pytest.raises(RuntimeRequestError) as exc:
                        await b.submit(ctx, options=SubmitOptions())
                    assert exc.value.code == "approval_interrupt_conflict"
                    lease = await b._v7.ensure_and_acquire_lease(**identity)
                    try:
                        for version, status in ((1, "RECONCILING"), (2, "TERMINATED")):
                            await b._v7_recovery.transition_conflict_block(
                                ctx=lease,
                                block_id=UUID(str(result.conflict_block_id)),
                                expected_version=version,
                                target_status=status,
                            )
                    finally:
                        await b._v7.release_lease_safely(lease)
                    block = await one(
                        pools[1],
                        "SELECT * FROM approval_conflict_blocks WHERE block_id=%s",
                        (result.conflict_block_id,),
                    )
                    assert block["status"] == "TERMINATED"
                    normal = make_runtime(pools[1], "rt-b2")
                    try:
                        final, _ = await run_with_subscription(
                            normal, context(thread=tid, conversation=tid), SubmitOptions("new_task")
                        )
                        outcome = await one(
                            pools[1],
                            "SELECT * FROM agent_run_outcomes WHERE run_id=%s",
                            (final.run_id,),
                        )
                        assert (outcome["execution_status"], outcome["context_commit_status"]) == (
                            "COMPLETED",
                            "COMMITTED",
                        )
                    finally:
                        await normal.shutdown()
                finally:
                    await a.shutdown()
                    await b.shutdown()

    run_async(scenario())


def test_pg_t34_override_runtime_lifecycle_and_clarification_get_run():
    from runtime_support import clarify

    from app.context.frontier import compute_summary_content_hash

    def set_model(runtime, outputs, *, fail=False):
        async def specialist(state):
            if fail:
                raise RuntimeError("specialist failed")
            return await successful_specialist().ainvoke(state)

        builder = StateGraph(SpecialistState, context_schema=RunExecutionContext)
        builder.add_node("answer", specialist)
        builder.add_edge(START, "answer")
        builder.add_edge("answer", END)
        graph = builder.compile()
        runtime._graph = build_supervisor_graph(
            gateway=ModelGateway(ControlledModel(outputs), ModelCallLimits(8, 5, 0)),
            specialists={
                role: graph for role in (AgentType.ORDER, AgentType.REFUND, AgentType.KNOWLEDGE)
            },
            checkpointer=runtime._graph.checkpointer,
        )
        runtime._v7_recovery._graph = runtime._graph

    async def scenario():
        async with asyncio.timeout(180), runtime_pair() as (admin, pools, a, b):
            for failure in (False, True):
                tid = str(uuid4())
                ctx = context(thread=tid, conversation=tid)
                set_model(a, [route()])
                await run_with_subscription(a, ctx)
                anchor = await one(
                    pools[0],
                    "SELECT * FROM context_history_anchor WHERE thread_id=%s "
                    "AND status='COMMITTED'",
                    (tid,),
                )
                assert anchor["anchor_revision"] == 1
                saved = await a._graph.checkpointer.aget_tuple({"configurable": {"thread_id": tid}})
                cp = saved.config["configurable"]["checkpoint_id"]
                summary = "Prior task summary."
                async with await psycopg.AsyncConnection.connect(**admin, autocommit=True) as conn:
                    await conn.execute(
                        "INSERT INTO context_summary(user_id,conversation_id,thread_generation,"
                        "summary_id,version,text,archive_refs,message_ids,input_hash,"
                        "source_checkpoint_id,policy_version,model_version,prompt_version) "
                        "VALUES (%s,%s,1,'override-summary',1,%s,%s,%s,%s,%s,'p','m','v')",
                        (
                            ctx.user_id,
                            tid,
                            summary,
                            [],
                            [],
                            compute_summary_content_hash(summary),
                            cp,
                        ),
                    )
                override_id = str(uuid4())

                async def prepare(
                    _messages,
                    tid=tid,
                    override_id=override_id,
                    anchor=anchor,
                    cp=cp,
                    summary=summary,
                    failure=failure,
                ):
                    record = next(
                        r for r in reversed(list(a._records.values())) if r.context.thread_id == tid
                    )
                    scope = record.execution.scope
                    await a._v7.prepare_override(
                        ctx=record.fencing_context,
                        override_id=override_id,
                        task_id=record.execution.context.task_id,
                        generation=1,
                        created_by_run_id=record.context.run_id,
                        last_used_run_id=record.context.run_id,
                        base_epoch_id=anchor["epoch_id"],
                        base_frontier_hash=anchor["frontier_hash"],
                        base_checkpoint_id=cp,
                        summary_id="override-summary",
                        summary_content_hash=compute_summary_content_hash(summary),
                        covered_message_ids=[],
                        remainder_message_ids=[],
                        override_frontier_hash=anchor["frontier_hash"],
                    )
                    scope.active_override_id = override_id
                    return route() if failure else clarify()

                set_model(a, [prepare], fail=failure)
                handle, _ = await run_with_subscription(
                    a, context(thread=tid, conversation=tid), SubmitOptions("new_task")
                )
                outcome = await one(
                    pools[0], "SELECT * FROM agent_run_outcomes WHERE run_id=%s", (handle.run_id,)
                )
                override = await one(
                    pools[0],
                    "SELECT * FROM context_run_override WHERE override_id=%s",
                    (override_id,),
                )
                if failure:
                    assert outcome["execution_status"] == "FAILED"
                    assert override["status"] == "DISCARDED"
                    continue
                assert outcome["execution_status"] == "WAITING_INPUT"
                assert outcome["final_answer"] == "What do you need?"
                assert override["status"] == "CHECKPOINT_BOUND"
                view = await b.get_run(
                    user_id=ctx.user_id, conversation_id=tid, run_id=handle.run_id
                )
                assert view.run_status is RunStatus.WAITING_INPUT
                assert view.final_answer == outcome["final_answer"]
                continued, _ = await run_with_subscription(
                    b, context(thread=tid, conversation=tid), SubmitOptions()
                )
                outcome = await one(
                    pools[1],
                    "SELECT * FROM agent_run_outcomes WHERE run_id=%s",
                    (continued.run_id,),
                )
                override = await one(
                    pools[1],
                    "SELECT * FROM context_run_override WHERE override_id=%s",
                    (override_id,),
                )
                intent = await one(
                    pools[1],
                    "SELECT * FROM context_commit_intent WHERE run_id=%s "
                    "AND commit_kind='TASK_COMPLETION'",
                    (continued.run_id,),
                )
                assert (outcome["execution_status"], outcome["context_commit_status"]) == (
                    "COMPLETED",
                    "COMMITTED",
                )
                assert str(intent["source_override_id"]) == override_id
                assert override["status"] == "PUBLISHED"

    run_async(scenario())


def test_pg_t34_repair_approval_binding_fencing_and_lock_wait_expiry():
    from test_refund_full_controlled import Provider

    from app.agents.types import TaskType
    from app.domain.orders import MockOrderService, OrderRepository
    from app.domain.refunds import MockRefundService
    from app.graph.specialists.refund.builder import build_refund_graph
    from app.infrastructure.fenced_checkpoint import (
        MissingFencingContextError,
        get_fencing_context,
    )
    from app.tools.executor import ToolExecutor
    from app.tools.implementations.orders import order_tools
    from app.tools.implementations.refunds import refund_node_tools, refund_order_tool
    from app.tools.policy import ToolPolicy
    from app.tools.registry import ToolRegistry
    from app.workflows.approvals import (
        ApprovalReference,
        ApprovalService,
        InterruptBindingRequest,
        LocalDemoApprovalActor,
    )

    scopes = frozenset({"orders:read", "refunds:request"})

    def make_refund_runtime(pool, order_pool, owner, order_id, *, resumed=False):
        class OrderProvider(Provider):
            def __init__(self):
                super().__init__()
                self.order_tool_calls = int(resumed)
                self.structured_model = ControlledModel(
                    [route(TaskType.REFUND_APPLY, entities={"order_id": order_id})]
                )

            async def ainvoke(self, messages):
                from langchain_core.messages import AIMessage, ToolMessage

                if any(isinstance(message, ToolMessage) for message in messages):
                    return AIMessage(content="Refund completed.")
                result = await super().ainvoke(messages)
                if result.tool_calls:
                    result.tool_calls[0]["args"]["order_id"] = order_id
                return result

        orders = MockOrderService(OrderRepository(order_pool))
        refunds, approvals = MockRefundService(pool), ApprovalService(pool)
        registry = ToolRegistry()
        for definition in (
            *order_tools(orders, timeout_seconds=1, max_retries=0),
            *refund_node_tools(refunds, approvals, timeout_seconds=1),
            refund_order_tool(refunds, timeout_seconds=1),
        ):
            registry.register(definition)
        registry.freeze()
        gateway = ModelGateway(
            OrderProvider(), ModelCallLimits(8, 5, 0), context_window=8192, output_reserve=128
        )
        executor = ToolExecutor(registry, ToolPolicy(), approval_service=approvals)
        specialist = build_refund_graph(
            gateway=gateway,
            registry=registry,
            executor=executor,
            approval_service=approvals,
            refund_service=refunds,
        )
        other = successful_specialist()
        graph = build_supervisor_graph(
            gateway=gateway,
            checkpointer=FencedPostgresSaver(pool),
            specialists={
                AgentType.ORDER: other,
                AgentType.REFUND: specialist,
                AgentType.KNOWLEDGE: other,
            },
        )
        runtime = AgentRuntime(
            graph,
            run_limits=RunLimits(30, 12),
            v7_repository=V7ContextRepository(pool),
            owner_instance_id=owner,
            approval_service=approvals,
            refund_service=refunds,
            scope_resolver=lambda _u: scopes,
        )
        return runtime, approvals

    async def scenario():
        async with (
            asyncio.timeout(180),
            disposable_runtime_db() as (admin, pools),
            AsyncConnectionPool(
                open=False, kwargs={**pools[0].kwargs, "row_factory": tuple_row}
            ) as order_pool,
        ):
            for part in range(1, 5):
                tid, order_id = str(uuid4()), f"order-{uuid4()}"
                ctx = replace(
                    context(thread=tid, conversation=tid, message=f"Refund order {order_id}"),
                    permission_scopes=scopes,
                )
                identity = dict(user_id=ctx.user_id, conversation_id=tid, thread_id=tid)
                async with await psycopg.AsyncConnection.connect(**admin, autocommit=True) as conn:
                    await conn.execute(
                        "INSERT INTO demo_orders VALUES (%s,%s,10,'CNY','paid',false,now())",
                        (order_id, ctx.user_id),
                    )
                a, _ = make_refund_runtime(pools[0], order_pool, f"repair-a-{part}", order_id)
                b, service = make_refund_runtime(
                    pools[1], order_pool, f"repair-b-{part}", order_id, resumed=True
                )
                held = None
                try:
                    await run_with_subscription(a, ctx)
                    approval = await one(
                        pools[0], "SELECT * FROM approvals WHERE thread_id=%s", (tid,)
                    )
                    assert approval["interrupt_id"] and approval["thread_generation"] == 1
                    async with await psycopg.AsyncConnection.connect(
                        **admin, autocommit=True
                    ) as conn:
                        await conn.execute(
                            "UPDATE approvals SET interrupt_id=NULL, checkpoint_ns=NULL, "
                            "checkpoint_id=NULL WHERE approval_id=%s",
                            (approval["approval_id"],),
                        )
                    reference = ApprovalReference(str(approval["approval_id"]))
                    actor = LocalDemoApprovalActor().get_actor()
                    original = service.bind_interrupt
                    if part == 2:
                        held = await a._v7.ensure_and_acquire_lease(**identity)
                    elif part == 3:

                        async def takeover(
                            *args, tid=tid, a=a, identity=identity, original=original
                        ):
                            nonlocal held
                            async with await psycopg.AsyncConnection.connect(
                                **admin, autocommit=True
                            ) as conn:
                                await conn.execute(
                                    "UPDATE session_leases SET lease_expires_at=now() - "
                                    "interval '5 seconds' WHERE thread_id=%s",
                                    (tid,),
                                )
                            held = await a._v7.ensure_and_acquire_lease(**identity)
                            return await original(*args)

                        service.bind_interrupt = takeover
                    elif part == 4:

                        async def lock_wait(*args, tid=tid, original=original):
                            async with await psycopg.AsyncConnection.connect(
                                **admin, autocommit=True
                            ) as setup:
                                await setup.execute(
                                    "UPDATE session_leases SET "
                                    "lease_expires_at=clock_timestamp() + "
                                    "interval '2 seconds' WHERE thread_id=%s",
                                    (tid,),
                                )
                            async with await psycopg.AsyncConnection.connect(**admin) as conn:
                                await conn.execute(
                                    "SELECT 1 FROM session_leases WHERE thread_id=%s FOR UPDATE",
                                    (tid,),
                                )
                                pending = asyncio.create_task(original(*args))
                                await wait_for_session_lease_lock_wait_and_expiry(admin, tid)
                                await conn.commit()
                                return await pending

                        service.bind_interrupt = lock_wait
                    if part == 1:
                        result = await b.repair_approval_binding(reference, actor=actor)
                        assert result["binding_status"] == "bound" and result["repaired"] is True
                    else:
                        with pytest.raises(RuntimeRequestError) as exc:
                            await b.repair_approval_binding(reference, actor=actor)
                        assert exc.value.code == (
                            "thread_busy" if part == 2 else "state_unavailable"
                        )
                    row = await one(
                        pools[1],
                        "SELECT * FROM approvals WHERE approval_id=%s",
                        (approval["approval_id"],),
                    )
                    lease = await one(
                        pools[1], "SELECT * FROM session_leases WHERE thread_id=%s", (tid,)
                    )
                    if part == 1:
                        assert all(
                            row[key] for key in ("interrupt_id", "checkpoint_ns", "checkpoint_id")
                        )
                        assert lease["status"] == "RELEASED"
                    else:
                        assert row["interrupt_id"] is None
                    if part == 3:
                        assert lease["status"] == "ACTIVE"
                        assert lease["fencing_token"] == held.fencing_token
                        assert lease["owner_instance_id"] == held.owner_instance_id
                    assert tid not in b._claims and get_fencing_context() is None
                    if part == 4:
                        binding = InterruptBindingRequest(
                            "i", "ns", "cp", approval["subject_digest"], "PENDING"
                        )
                        with pytest.raises(MissingFencingContextError):
                            await ApprovalService(pools[1]).bind_interrupt(
                                reference.approval_id, binding
                            )
                        row = await one(
                            pools[1],
                            "SELECT * FROM approvals WHERE approval_id=%s",
                            (approval["approval_id"],),
                        )
                        assert row["interrupt_id"] is None
                finally:
                    if held is not None:
                        await a._v7.release_lease_safely(held)
                    await a.shutdown()
                    await b.shutdown()

    run_async(scenario())


def test_pg_t34_approval_decide_prepare_resume_and_refund_reject_fencing():
    from test_refund_full_controlled import Provider

    from app.agents.types import TaskType
    from app.domain.orders import MockOrderService, OrderRepository
    from app.domain.refunds import MockRefundService, OriginalRefundCall, RefundBusinessContext
    from app.graph.specialists.refund.builder import build_refund_graph
    from app.infrastructure.fenced_checkpoint import (
        MissingFencingContextError,
        get_fencing_context,
    )
    from app.tools.executor import ToolExecutor
    from app.tools.implementations.orders import order_tools
    from app.tools.implementations.refunds import refund_node_tools, refund_order_tool
    from app.tools.policy import ToolPolicy
    from app.tools.registry import ToolRegistry
    from app.workflows.approvals import (
        ApprovalReference,
        ApprovalService,
        LocalDemoApprovalActor,
    )

    scopes = frozenset({"orders:read", "refunds:request"})

    def make_refund_runtime(pool, order_pool, owner, order_id, *, resumed=False):
        class OrderProvider(Provider):
            def __init__(self):
                super().__init__()
                self.order_tool_calls = int(resumed)
                self.structured_model = ControlledModel(
                    [route(TaskType.REFUND_APPLY, entities={"order_id": order_id})]
                )

            async def ainvoke(self, messages):
                from langchain_core.messages import AIMessage, ToolMessage

                if any(isinstance(message, ToolMessage) for message in messages):
                    return AIMessage(content="Refund completed.")
                result = await super().ainvoke(messages)
                if result.tool_calls:
                    result.tool_calls[0]["args"]["order_id"] = order_id
                return result

        orders = MockOrderService(OrderRepository(order_pool))
        refunds, approvals = MockRefundService(pool), ApprovalService(pool)
        registry = ToolRegistry()
        for definition in (
            *order_tools(orders, timeout_seconds=1, max_retries=0),
            *refund_node_tools(refunds, approvals, timeout_seconds=1),
            refund_order_tool(refunds, timeout_seconds=1),
        ):
            registry.register(definition)
        registry.freeze()
        gateway = ModelGateway(
            OrderProvider(), ModelCallLimits(8, 5, 0), context_window=8192, output_reserve=128
        )
        executor = ToolExecutor(registry, ToolPolicy(), approval_service=approvals)
        specialist = build_refund_graph(
            gateway=gateway,
            registry=registry,
            executor=executor,
            approval_service=approvals,
            refund_service=refunds,
        )
        other = successful_specialist()
        graph = build_supervisor_graph(
            gateway=gateway,
            checkpointer=FencedPostgresSaver(pool),
            specialists={
                AgentType.ORDER: other,
                AgentType.REFUND: specialist,
                AgentType.KNOWLEDGE: other,
            },
        )
        runtime = AgentRuntime(
            graph,
            run_limits=RunLimits(30, 12),
            v7_repository=V7ContextRepository(pool),
            owner_instance_id=owner,
            approval_service=approvals,
            refund_service=refunds,
            scope_resolver=lambda _u: scopes,
        )
        return runtime, approvals

    async def scenario():
        async with asyncio.timeout(90), runtime_pair() as (admin, pools, a, b):
            tid, order = str(uuid4()), str(uuid4())
            lease = await a._v7.ensure_and_acquire_lease(
                user_id="user", conversation_id=tid, thread_id=tid
            )
            call = OriginalRefundCall(
                "call", "refund_order", "1", {"order_id": order}, {"order_id": order}
            )
            task = str(uuid4())
            business = RefundBusinessContext(
                "user",
                task,
                str(uuid4()),
                tid,
                tid,
                task,
                str(uuid4()),
                str(uuid4()),
                None,
                call.call_digest(),
            )
            async with await psycopg.AsyncConnection.connect(**admin, autocommit=True) as conn:
                await conn.execute(
                    "INSERT INTO demo_orders VALUES (%s,%s,10,'USD','paid',false,now())",
                    (order, "user"),
                )
            service = MockRefundService(pools[0])
            try:
                with pytest.raises(MissingFencingContextError):
                    await service.prepare_application(context=business, original_call=call)
                assert (
                    await one(
                        pools[0],
                        "SELECT * FROM refund_requests WHERE application_id=%s",
                        (business.application_id,),
                    )
                    is None
                )
                with fencing_scope(lease):
                    await service.prepare_application(context=business, original_call=call)
                with pytest.raises(MissingFencingContextError):
                    await service.reject_application(context=business, reason_code="denied")
                with fencing_scope(lease):
                    result = await service.reject_application(
                        context=business, reason_code="denied"
                    )
                    assert result["status"] == "REJECTED"
            finally:
                await a._v7.release_lease_safely(lease)

    async def approval_scenarios():

        async with (
            asyncio.timeout(180),
            disposable_runtime_db() as (admin, pools),
            AsyncConnectionPool(
                open=False, kwargs={**pools[0].kwargs, "row_factory": tuple_row}
            ) as order_pool,
        ):
            for part in ("valid", "unfenced", "expired", "takeover", "decide_wait", "reject_wait"):
                tid, order_id = str(uuid4()), f"order-{uuid4()}"
                ctx = replace(
                    context(thread=tid, conversation=tid, message=f"Refund order {order_id}"),
                    permission_scopes=scopes,
                )
                identity = dict(user_id=ctx.user_id, conversation_id=tid, thread_id=tid)
                async with await psycopg.AsyncConnection.connect(**admin, autocommit=True) as conn:
                    await conn.execute(
                        "INSERT INTO demo_orders VALUES (%s,%s,10,'CNY','paid',false,now())",
                        (order_id, ctx.user_id),
                    )
                a, _ = make_refund_runtime(pools[0], order_pool, f"decision-a-{part}", order_id)
                b, service = make_refund_runtime(
                    pools[1], order_pool, f"decision-b-{part}", order_id, resumed=True
                )
                held = None
                try:
                    await run_with_subscription(a, ctx)
                    approval = await one(
                        pools[0], "SELECT * FROM approvals WHERE thread_id=%s", (tid,)
                    )
                    assert approval["interrupt_id"] and approval["thread_generation"] == 1
                    reference = ApprovalReference(str(approval["approval_id"]))
                    actor = LocalDemoApprovalActor().get_actor()

                    async def decide(b=b, reference=reference, actor=actor, approval=approval):
                        return await b.decide_approval(
                            reference,
                            actor=actor,
                            decision="APPROVED",
                            expected_subject_digest=approval["subject_digest"],
                        )

                    if part == "valid":
                        await decide()
                    elif part == "unfenced":
                        with pytest.raises(MissingFencingContextError):
                            await ApprovalService(pools[1]).decide(
                                reference.approval_id,
                                actor=actor,
                                decision="APPROVED",
                                expected_subject_digest=approval["subject_digest"],
                            )
                        with pytest.raises(MissingFencingContextError):
                            await ApprovalService(pools[1]).prepare_resume(
                                reference.approval_id,
                                interrupt_id=approval["interrupt_id"],
                                checkpoint_ns=approval["checkpoint_ns"],
                            )
                    elif part == "expired":
                        held = await a._v7.ensure_and_acquire_lease(**identity)
                        async with await psycopg.AsyncConnection.connect(
                            **admin, autocommit=True
                        ) as conn:
                            await conn.execute(
                                "UPDATE approvals SET created_at = created_at - "
                                "interval '31 minutes', expires_at = expires_at - "
                                "interval '31 minutes' WHERE approval_id = %s",
                                (approval["approval_id"],),
                            )
                            await conn.execute(
                                "UPDATE session_leases SET lease_expires_at=clock_timestamp()-"
                                "interval '5 seconds' WHERE thread_id=%s",
                                (tid,),
                            )
                        with fencing_scope(held), pytest.raises(StaleFencingTokenError):
                            await service.prepare_resume(
                                reference.approval_id,
                                interrupt_id=approval["interrupt_id"],
                                checkpoint_ns=approval["checkpoint_ns"],
                            )
                        assert (
                            await one(
                                pools[1],
                                "SELECT decision FROM approvals WHERE approval_id=%s",
                                (approval["approval_id"],),
                            )
                        )["decision"] == "PENDING"
                        active = await b._v7.ensure_and_acquire_lease(**identity)
                        try:
                            with fencing_scope(active):
                                expired = await service.prepare_resume(
                                    reference.approval_id,
                                    interrupt_id=approval["interrupt_id"],
                                    checkpoint_ns=approval["checkpoint_ns"],
                                )
                            assert expired["decision"] == "EXPIRED"
                        finally:
                            await b._v7.release_lease_safely(active)
                    elif part == "takeover":
                        original = service.decide

                        async def takeover(
                            *args, tid=tid, a=a, identity=identity, original=original, **kwargs
                        ):
                            nonlocal held
                            previous = get_fencing_context()
                            assert previous is not None
                            async with await psycopg.AsyncConnection.connect(
                                **admin, autocommit=True
                            ) as conn:
                                await conn.execute(
                                    "UPDATE session_leases SET lease_expires_at=clock_timestamp()-"
                                    "interval '5 seconds' WHERE thread_id=%s",
                                    (tid,),
                                )
                            held = await a._v7.ensure_and_acquire_lease(**identity)
                            assert held.fencing_token == previous.fencing_token + 1
                            return await original(*args, **kwargs)

                        service.decide = takeover
                        with pytest.raises(RuntimeRequestError) as exc:
                            await decide()
                        assert exc.value.code == "state_unavailable"
                    elif part == "decide_wait":
                        original = service.decide

                        async def lock_wait(*args, tid=tid, original=original, **kwargs):
                            async with await psycopg.AsyncConnection.connect(
                                **admin, autocommit=True
                            ) as setup:
                                await setup.execute(
                                    "UPDATE session_leases SET lease_expires_at=clock_timestamp()+"
                                    "interval '2 seconds' WHERE thread_id=%s",
                                    (tid,),
                                )
                            async with await psycopg.AsyncConnection.connect(**admin) as blocker:
                                await blocker.execute(
                                    "SELECT 1 FROM session_leases WHERE thread_id=%s FOR UPDATE",
                                    (tid,),
                                )
                                pending = asyncio.create_task(original(*args, **kwargs))
                                await wait_for_session_lease_lock_wait_and_expiry(admin, tid)
                                await blocker.commit()
                                return await pending

                        service.decide = lock_wait
                        with pytest.raises(RuntimeRequestError) as exc:
                            await decide()
                        assert exc.value.code == "state_unavailable"
                    else:
                        held = await a._v7.ensure_and_acquire_lease(**identity)
                        app = await one(
                            pools[0],
                            "SELECT * FROM refund_requests WHERE application_id=%s",
                            (approval["application_id"],),
                        )
                        business = RefundBusinessContext(
                            app["user_id"],
                            app["task_id"],
                            str(uuid4()),
                            app["conversation_id"],
                            str(app["thread_id"]),
                            app["workflow_id"],
                            str(app["operation_id"]),
                            str(app["application_id"]),
                            str(approval["approval_id"]),
                            OriginalRefundCall(
                                app["call_id"],
                                app["tool_name"],
                                app["tool_version"],
                                app["raw_args"],
                                app["canonical_args"],
                            ).call_digest(),
                        )
                        async with await psycopg.AsyncConnection.connect(
                            **admin, autocommit=True
                        ) as setup:
                            await setup.execute(
                                "UPDATE session_leases SET lease_expires_at=clock_timestamp()+"
                                "interval '2 seconds' WHERE thread_id=%s",
                                (tid,),
                            )
                        async with await psycopg.AsyncConnection.connect(**admin) as blocker:
                            await blocker.execute(
                                "SELECT 1 FROM session_leases WHERE thread_id=%s FOR UPDATE", (tid,)
                            )

                            async def reject(held=held, business=business):
                                with fencing_scope(held):
                                    await MockRefundService(pools[1]).reject_application(
                                        context=business, reason_code="denied"
                                    )

                            pending = asyncio.create_task(reject())
                            await wait_for_session_lease_lock_wait_and_expiry(admin, tid)
                            await blocker.commit()
                            with pytest.raises(StaleFencingTokenError):
                                await pending
                        assert (
                            await one(
                                pools[1],
                                "SELECT status FROM refund_requests WHERE application_id=%s",
                                (app["application_id"],),
                            )
                        )["status"] == "PENDING"
                    row = await one(
                        pools[1],
                        "SELECT decision FROM approvals WHERE approval_id=%s",
                        (approval["approval_id"],),
                    )
                    assert row["decision"] == {"valid": "APPROVED", "expired": "EXPIRED"}.get(
                        part, "PENDING"
                    )
                    lease = await one(
                        pools[1], "SELECT * FROM session_leases WHERE thread_id=%s", (tid,)
                    )
                    if part in ("valid", "expired"):
                        assert lease["status"] == "RELEASED"
                    if part == "takeover":
                        assert (
                            lease["status"] == "ACTIVE"
                            and lease["fencing_token"] == held.fencing_token
                        )
                        assert lease["owner_instance_id"] == held.owner_instance_id
                    assert tid not in b._claims and get_fencing_context() is None
                finally:
                    if held is not None:
                        await a._v7.release_lease_safely(held)
                    await a.shutdown()
                    await b.shutdown()

    run_async(approval_scenarios())
    run_async(scenario())
