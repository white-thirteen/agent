"""Fast checks for fencing context and the saver public boundary."""

import asyncio
from dataclasses import FrozenInstanceError
from uuid import uuid4

import pytest
from langgraph.checkpoint.base import empty_checkpoint
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg_pool import AsyncConnectionPool

from app.infrastructure.fenced_checkpoint import (
    FORBIDDEN_METHODS,
    PUBLIC_METHOD_POLICY,
    RESTRICTED_ADMIN_METHODS,
    FencedPostgresSaver,
    FencedSaverConfigurationError,
    FencedSaverOperationForbiddenError,
    FencingContext,
    FencingThreadMismatchError,
    MissingFencingContextError,
    fencing_scope,
    get_fencing_context,
    parse_canonical_thread_id,
    require_fencing_context,
)
from scripts import run_async


def test_context_validation_and_canonical_ids():
    thread = uuid4()
    ctx = FencingContext(thread, 1, 2, user_id="u", conversation_id="c")
    assert FencingContext.from_triplet(ctx.triplet).triplet == ctx.triplet
    with pytest.raises(FrozenInstanceError):
        ctx.fencing_token = 3
    for generation, token in [(True, 1), (0, 1), (-1, 1), (1, True), (1, 0), (1, -1)]:
        with pytest.raises(ValueError):
            FencingContext(thread, generation, token)
    with pytest.raises(ValueError):
        FencingContext(str(thread), 1, 1)
    with pytest.raises(ValueError):
        FencingContext(thread, 1, 1, user_id="u")
    for raw in (str(thread).upper(), thread.hex, "invalid", thread):
        with pytest.raises(FencingThreadMismatchError):
            parse_canonical_thread_id(raw)
    assert parse_canonical_thread_id(str(thread)) == thread


def test_scope_cleanup_and_task_isolation():
    async def scenario():
        first, second = FencingContext(uuid4(), 1, 1), FencingContext(uuid4(), 2, 3)
        with fencing_scope(first):
            with fencing_scope(second):
                assert get_fencing_context() == second
            assert get_fencing_context() == first
            with pytest.raises(asyncio.CancelledError), fencing_scope(second):
                raise asyncio.CancelledError
            assert get_fencing_context() == first
        assert get_fencing_context() is None

        async def worker(ctx):
            with fencing_scope(ctx):
                await asyncio.sleep(0)
                assert require_fencing_context(expected_thread_id=str(ctx.thread_id)) == ctx

        await asyncio.gather(
            asyncio.create_task(worker(first)), asyncio.create_task(worker(second))
        )
        assert get_fencing_context() is None

    run_async(scenario())


def test_governance_and_guards():
    async def scenario():
        actual = {
            n
            for n in dir(AsyncPostgresSaver)
            if not n.startswith("_") and callable(getattr(AsyncPostgresSaver, n))
        }
        assert len(actual) == 24 and actual == PUBLIC_METHOD_POLICY
        pool = AsyncConnectionPool(open=False, kwargs={"autocommit": False})
        saver = FencedPostgresSaver(pool)
        assert saver.supports_pipeline is False
        for name in FORBIDDEN_METHODS | RESTRICTED_ADMIN_METHODS:
            with pytest.raises(FencedSaverOperationForbiddenError):
                result = getattr(saver, name)()
                if asyncio.iscoroutine(result):
                    await result
        clone = saver.with_allowlist([("tests", "Dummy")])
        assert isinstance(clone, FencedPostgresSaver) and clone.conn is pool
        assert clone.pipe is None and clone.supports_pipeline is False
        with pytest.raises(FencedSaverOperationForbiddenError):
            async with saver._cursor(pipeline=True):
                pass
        config = {
            "configurable": {"thread_id": str(uuid4()), "checkpoint_ns": "", "checkpoint_id": "id"}
        }
        with pytest.raises(MissingFencingContextError):
            await saver.aput(config, empty_checkpoint(), {}, {})
        with pytest.raises(MissingFencingContextError):
            await saver.aput_writes(config, [], "task")
        with fencing_scope(FencingContext(uuid4(), 1, 1)):
            with pytest.raises(FencingThreadMismatchError):
                await saver.aput(config, empty_checkpoint(), {}, {})
        with pytest.raises(FencedSaverConfigurationError):
            FencedPostgresSaver(pool, pipe=object())
        with pytest.raises(FencedSaverConfigurationError):
            FencedPostgresSaver(object())
        with pytest.raises(FencedSaverConfigurationError):
            FencedPostgresSaver(AsyncConnectionPool(open=False, kwargs={"autocommit": True}))

    run_async(scenario())


def test_graph_context_propagates_through_child_interrupt_and_resume():
    from typing import TypedDict

    from langgraph.checkpoint.memory import MemorySaver
    from langgraph.graph import END, START, StateGraph
    from langgraph.types import Command, interrupt

    class State(TypedDict, total=False):
        value: str

    class GuardedMemory(MemorySaver):
        def __init__(self):
            super().__init__()
            self.checkpoints = set()
            self.write_namespaces = set()

        async def aput(self, config, checkpoint, metadata, new_versions):
            require_fencing_context(expected_thread_id=config["configurable"]["thread_id"])
            self.checkpoints.add(config["configurable"]["checkpoint_ns"])
            result = await super().aput(config, checkpoint, metadata, new_versions)
            assert "fencing_token_ignored" not in result["configurable"]
            return result

        async def aput_writes(self, config, writes, task_id, task_path=""):
            require_fencing_context(expected_thread_id=config["configurable"]["thread_id"])
            self.write_namespaces.add(config["configurable"]["checkpoint_ns"])
            await super().aput_writes(config, writes, task_id, task_path)

    async def scenario():
        saver = GuardedMemory()
        child = StateGraph(State)
        child.add_node("ask", lambda state: {"value": interrupt("continue?")})
        child.add_edge(START, "ask")
        child.add_edge("ask", END)
        root = StateGraph(State)
        root.add_node("child", child.compile(checkpointer=True))
        root.add_edge(START, "child")
        root.add_edge("child", END)
        graph = root.compile(checkpointer=saver)
        ctx = FencingContext(uuid4(), 1, 1)
        config = {
            "configurable": {
                "thread_id": str(ctx.thread_id),
                "fencing_token_ignored": "should-not-be-used",
            }
        }
        with fencing_scope(ctx):
            await graph.ainvoke({"value": "initial"}, config, durability="sync")
            result = await graph.ainvoke(Command(resume="resumed"), config, durability="sync")
        assert result["value"] == "resumed"
        assert "" in saver.checkpoints and any(saver.checkpoints - {""})
        assert "" in saver.write_namespaces and any(saver.write_namespaces - {""})
        with pytest.raises(MissingFencingContextError):
            await graph.ainvoke({"value": "again"}, config, durability="sync")

        def fail(state):
            raise RuntimeError("node failure")

        failing = StateGraph(State)
        failing.add_node("fail", fail)
        failing.add_edge(START, "fail")
        failing.add_edge("fail", END)
        with pytest.raises(RuntimeError), fencing_scope(ctx):
            await failing.compile(checkpointer=saver).ainvoke(
                {"value": "x"}, config, durability="sync"
            )
        assert get_fencing_context() is None

    run_async(scenario())


def test_unbound_bypasses_clone_and_pool_configuration():
    from types import SimpleNamespace

    from app.infrastructure.fenced_checkpoint import open_fenced_checkpoint_pool
    from app.infrastructure.postgres import DatabaseUnavailableError

    async def scenario():
        pool = AsyncConnectionPool(open=False, kwargs={"autocommit": False})
        saver = FencedPostgresSaver(pool)
        clone = saver.with_allowlist([("tests", "Dummy")])
        config = {
            "configurable": {"thread_id": str(uuid4()), "checkpoint_ns": "", "checkpoint_id": "id"}
        }
        for instance in (saver, clone):
            for name in FORBIDDEN_METHODS | RESTRICTED_ADMIN_METHODS:
                with pytest.raises(FencedSaverOperationForbiddenError):
                    result = getattr(instance, name)()
                    if asyncio.iscoroutine(result):
                        await result
            with pytest.raises(FencedSaverOperationForbiddenError):
                async with instance._cursor(pipeline=True):
                    pass
            with pytest.raises(MissingFencingContextError):
                await instance.aput(config, empty_checkpoint(), {}, {})
            with pytest.raises(MissingFencingContextError):
                await instance.aput_writes(config, [], "task")
        with pytest.raises(FencedSaverOperationForbiddenError):
            await AsyncPostgresSaver.aput(saver, config, empty_checkpoint(), {}, {})
        with pytest.raises(FencedSaverOperationForbiddenError):
            await AsyncPostgresSaver.aput_writes(saver, config, [], "task")
        with pytest.raises(FencedSaverOperationForbiddenError):
            await AsyncPostgresSaver.adelete_thread(saver, config["configurable"]["thread_id"])
        with fencing_scope(FencingContext(uuid4(), 1, 1)):
            with pytest.raises(FencingThreadMismatchError):
                await clone.aput_writes(config, [], "task")
            config["configurable"]["thread_id"] = uuid4().hex
            with pytest.raises(FencingThreadMismatchError):
                await clone.aput_writes(config, [], "task")
        with pytest.raises(DatabaseUnavailableError):
            await open_fenced_checkpoint_pool(SimpleNamespace(database_url=None))

    run_async(scenario())
