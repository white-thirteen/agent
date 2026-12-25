"""Disposable PostgreSQL smoke test for the fenced saver."""

import asyncio
import hashlib
import os
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from langgraph.checkpoint.base import empty_checkpoint
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from app.context.v7_repository import StaleFencingTokenError, grant_runtime_least_privileges
from app.infrastructure.fenced_checkpoint import (
    FencedPostgresSaver,
    FencingContext,
    fencing_scope,
)
from scripts import run_async

FORBIDDEN = {"agent_demo", "agent_demo_test"}
ROOT = Path(__file__).resolve().parents[1]


OPTIONS = "-c lock_timeout=5000 -c statement_timeout=10000"


@asynccontextmanager
async def disposable_fenced_db():
    admin_url = os.environ.get("AGENT_DISPOSABLE_PG_ADMIN_URL")
    runtime_url = os.environ.get("AGENT_DISPOSABLE_PG_RUNTIME_URL")
    if not admin_url or not runtime_url:
        pytest.skip("Disposable PostgreSQL connection settings are absent")
    admin_config = conninfo_to_dict(admin_url)
    runtime_config = conninfo_to_dict(runtime_url)
    assert admin_config.get("dbname") not in FORBIDDEN
    assert runtime_config.get("dbname") not in FORBIDDEN
    admin_config.update(connect_timeout=5, options=OPTIONS)
    runtime_config.update(connect_timeout=5, options=OPTIONS)
    name = "v703_t33_" + uuid4().hex[:12]
    assert name not in FORBIDDEN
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
                for path in sorted((ROOT / "migrations").glob("[0-9]*_*.sql")):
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
            pool = AsyncConnectionPool(
                open=False,
                max_size=10,
                kwargs={
                    **runtime_config,
                    "autocommit": False,
                    "row_factory": dict_row,
                    "prepare_threshold": 0,
                },
            )
            await pool.open()
            try:
                yield admin_config, pool
            finally:
                await pool.close()
        finally:
            await admin.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE datname=%s AND pid <> pg_backend_pid()",
                (name,),
            )
            await admin.execute(sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(name)))


async def seed_thread(admin_config):
    thread = uuid4()
    async with await psycopg.AsyncConnection.connect(**admin_config, autocommit=True) as conn:
        await conn.execute(
            "INSERT INTO thread_lifecycle_generations"
            "(thread_id,current_generation,lifecycle_state) "
            "VALUES (%s,1,'ACTIVE')",
            (thread,),
        )
        await conn.execute(
            "INSERT INTO sessions(user_id,conversation_id,thread_id) VALUES (%s,%s,%s)",
            ("user", str(thread), thread),
        )
        await conn.execute(
            "INSERT INTO session_leases(thread_id,thread_generation,fencing_token, "
            "owner_instance_id,status,lease_expires_at) "
            "VALUES (%s,1,1,'owner','ACTIVE',clock_timestamp() + interval '1 hour')",
            (thread,),
        )
    return FencingContext(thread, 1, 1, "owner", "user", str(thread))


def test_pg_rejects_expired_and_wrong_token():
    async def scenario():
        async with asyncio.timeout(30), disposable_fenced_db() as (admin_config, pool):
            ctx = await seed_thread(admin_config)
            saver = FencedPostgresSaver(pool)
            config = {"configurable": {"thread_id": str(ctx.thread_id), "checkpoint_ns": ""}}
            writes_config = {"configurable": {**config["configurable"], "checkpoint_id": "missing"}}
            with fencing_scope(FencingContext(ctx.thread_id, 1, 2)):
                with pytest.raises(StaleFencingTokenError):
                    await saver.aput(config, empty_checkpoint(), {}, {})
                with pytest.raises(StaleFencingTokenError):
                    await saver.aput_writes(writes_config, [("x", 1)], "task")
            async with await psycopg.AsyncConnection.connect(
                **admin_config, autocommit=True
            ) as admin:
                await admin.execute(
                    "UPDATE session_leases SET lease_expires_at="
                    "clock_timestamp()-interval '1 second' "
                    "WHERE thread_id=%s",
                    (ctx.thread_id,),
                )
            with fencing_scope(ctx):
                with pytest.raises(StaleFencingTokenError):
                    await saver.aput(config, empty_checkpoint(), {}, {})
                with pytest.raises(StaleFencingTokenError):
                    await saver.aput_writes(writes_config, [("x", 1)], "task")
            async with pool.connection() as conn:
                for table in ("checkpoints", "checkpoint_writes"):
                    cur = await conn.execute(
                        sql.SQL("SELECT count(*) AS n FROM {}").format(sql.Identifier(table))
                    )
                    assert (await cur.fetchone())["n"] == 0

    run_async(scenario())


def test_pg_thread_isolation_concurrent_writes():
    from app.infrastructure.fenced_checkpoint import FencingThreadMismatchError

    async def scenario():
        async with asyncio.timeout(30), disposable_fenced_db() as (admin_config, pool):
            first, second = await seed_thread(admin_config), await seed_thread(admin_config)
            saver = FencedPostgresSaver(pool)

            async def write(ctx):
                config = {"configurable": {"thread_id": str(ctx.thread_id), "checkpoint_ns": ""}}
                with fencing_scope(ctx):
                    return await saver.aput(config, empty_checkpoint(), {}, {})

            results = await asyncio.gather(write(first), write(second))
            for result in results:
                assert await saver.aget(result) is not None
            with fencing_scope(first), pytest.raises(FencingThreadMismatchError):
                await saver.aput(results[1], empty_checkpoint(), {}, {})
            async with pool.connection() as conn:
                cur = await conn.execute("SELECT count(*) AS n FROM checkpoints")
                assert (await cur.fetchone())["n"] == 2

    run_async(scenario())


def test_pg_public_method_bypass_protection_and_least_privilege():
    from app.infrastructure.fenced_checkpoint import (
        FORBIDDEN_METHODS,
        RESTRICTED_ADMIN_METHODS,
        FencedSaverOperationForbiddenError,
    )

    async def scenario():
        async with asyncio.timeout(30), disposable_fenced_db() as (admin_config, pool):
            ctx = await seed_thread(admin_config)
            saver = FencedPostgresSaver(pool)
            config = {"configurable": {"thread_id": str(ctx.thread_id), "checkpoint_ns": ""}}
            with fencing_scope(ctx):
                saved = await saver.aput(config, empty_checkpoint(), {}, {})
            for instance in (saver, saver.with_allowlist([("tests", "Dummy")])):
                for name in FORBIDDEN_METHODS | RESTRICTED_ADMIN_METHODS:
                    with pytest.raises(FencedSaverOperationForbiddenError):
                        result = getattr(instance, name)()
                        if asyncio.iscoroutine(result):
                            await result
            clone = saver.with_allowlist([("tests", "Dummy")])
            with fencing_scope(ctx):
                await clone.aput_writes(saved, [("x", "value")], "task")
            with fencing_scope(FencingContext(ctx.thread_id, 1, 2)):
                with pytest.raises(StaleFencingTokenError):
                    await clone.aput(config, empty_checkpoint(), {}, {})
                with pytest.raises(StaleFencingTokenError):
                    await clone.aput_writes(saved, [("x", "value")], "task")
            with pytest.raises(FencedSaverOperationForbiddenError):
                await AsyncPostgresSaver.aput(saver, config, empty_checkpoint(), {}, {})
            with pytest.raises(FencedSaverOperationForbiddenError):
                await AsyncPostgresSaver.aput_writes(saver, saved, [("x", 1)], "task")
            with pytest.raises(
                (
                    psycopg.errors.ReadOnlySqlTransaction,
                    psycopg.errors.InsufficientPrivilege,
                    FencedSaverOperationForbiddenError,
                )
            ):
                await AsyncPostgresSaver.setup(saver)
            with pytest.raises(FencedSaverOperationForbiddenError):
                await AsyncPostgresSaver.adelete_thread(saver, str(ctx.thread_id))
            with pytest.raises(
                (psycopg.errors.ReadOnlySqlTransaction, FencedSaverOperationForbiddenError)
            ):
                await AsyncPostgresSaver.aprune(saver, [str(ctx.thread_id)], strategy="delete")
            for statement in (
                "CREATE TABLE illegal_t33 (x int)",
                "DELETE FROM thread_lifecycle_generations",
            ):
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    async with pool.connection() as conn, conn.transaction():
                        await conn.execute(statement)
            assert await saver.aget(saved) is not None

    run_async(scenario())


def test_pg_aput_aput_writes_roundtrip_and_reads():
    async def scenario():
        async with asyncio.timeout(30), disposable_fenced_db() as (admin_config, pool):
            ctx = await seed_thread(admin_config)
            saver = FencedPostgresSaver(pool)
            config = {"configurable": {"thread_id": str(ctx.thread_id), "checkpoint_ns": ""}}
            first, second = empty_checkpoint(), empty_checkpoint()
            with fencing_scope(ctx):
                one = await saver.aput(config, first, {"source": "input", "step": 1}, {})
                two = await saver.aput(one, second, {"source": "loop", "step": 2}, {})
                await saver.aput_writes(two, [("messages", "hello")], "task")
            record = await saver.aget_tuple(two)
            assert record.checkpoint["id"] == second["id"]
            assert record.parent_config["configurable"]["checkpoint_id"] == first["id"]
            assert record.pending_writes == [("task", "messages", "hello")]
            assert (await saver.aget(two))["id"] == second["id"]
            rows = [row async for row in saver.alist(config, filter={"step": 2}, limit=1)]
            assert len(rows) == 1 and rows[0].checkpoint["id"] == second["id"]
            earlier = [row async for row in saver.alist(config, before=two, limit=1)]
            assert earlier[0].checkpoint["id"] == first["id"]
            await saver.aget_delta_channel_history(config=two, channels=["messages"])
            assert (await asyncio.to_thread(saver.get_tuple, two)).checkpoint["id"] == second["id"]
            assert (await asyncio.to_thread(saver.get, two))["id"] == second["id"]
            assert len(await asyncio.to_thread(lambda: list(saver.list(config, limit=1)))) == 1
            await asyncio.to_thread(
                saver.get_delta_channel_history, config=two, channels=["messages"]
            )
            with pytest.raises(asyncio.InvalidStateError):
                saver.get_tuple(two)
            async with await psycopg.AsyncConnection.connect(**admin_config, autocommit=True) as c:
                result = await c.execute(
                    "SELECT count(*) FROM pg_stat_activity WHERE datname=%s "
                    "AND state='idle in transaction'",
                    (admin_config["dbname"],),
                )
                assert (await result.fetchone())[0] == 0

    run_async(scenario())


def test_pg_langgraph_root_and_child_contextvar_propagation():
    from typing import TypedDict

    from langgraph.graph import END, START, StateGraph
    from langgraph.types import Command, interrupt

    from app.infrastructure.checkpoint import checkpoint_serializer
    from app.infrastructure.fenced_checkpoint import MissingFencingContextError

    class State(TypedDict, total=False):
        value: str

    async def scenario():
        async with asyncio.timeout(30), disposable_fenced_db() as (admin_config, pool):
            ctx = await seed_thread(admin_config)
            child = StateGraph(State)
            child.add_node("ask", lambda state: {"value": interrupt({"need": "ok"})})
            child.add_edge(START, "ask")
            child.add_edge("ask", END)
            root = StateGraph(State)
            root.add_node("child", child.compile(checkpointer=True))
            root.add_edge(START, "child")
            root.add_edge("child", END)
            graph = root.compile(
                checkpointer=FencedPostgresSaver(pool, serde=checkpoint_serializer())
            )
            config = {"configurable": {"thread_id": str(ctx.thread_id), "ignored_token": "x"}}
            with fencing_scope(ctx):
                paused = await graph.ainvoke({"value": "start"}, config, durability="sync")
                assert paused["__interrupt__"]
                result = await graph.ainvoke(Command(resume="approved"), config, durability="sync")
            assert result["value"] == "approved"
            async with pool.connection() as conn:
                for table in ("checkpoints", "checkpoint_writes"):
                    cur = await conn.execute(
                        sql.SQL("SELECT DISTINCT checkpoint_ns FROM {}").format(
                            sql.Identifier(table)
                        )
                    )
                    namespaces = {r["checkpoint_ns"] for r in await cur.fetchall()}
                    assert "" in namespaces and any(namespaces - {""})
                cur = await conn.execute("SELECT count(*) AS n FROM checkpoints")
                before = (await cur.fetchone())["n"]
            with pytest.raises(MissingFencingContextError):
                await graph.ainvoke({"value": "again"}, config, durability="sync")
            async with pool.connection() as conn:
                cur = await conn.execute("SELECT count(*) AS n FROM checkpoints")
                assert (await cur.fetchone())["n"] == before

    run_async(scenario())


def test_pg_mid_write_fault_rollback_and_connection_release():
    async def scenario():
        async with asyncio.timeout(30), disposable_fenced_db() as (admin_config, pool):
            ctx = await seed_thread(admin_config)
            saver = FencedPostgresSaver(pool)
            config = {"configurable": {"thread_id": str(ctx.thread_id), "checkpoint_ns": ""}}
            checkpoint = empty_checkpoint()
            checkpoint["channel_values"] = {"complex": ["value"]}
            checkpoint["channel_versions"] = {"complex": 1}
            async with await psycopg.AsyncConnection.connect(**admin_config, autocommit=True) as c:
                await c.execute(
                    "CREATE FUNCTION fail_checkpoint() RETURNS trigger LANGUAGE plpgsql "
                    "AS $$ BEGIN RAISE EXCEPTION 'injected failure'; END $$"
                )
                await c.execute(
                    "CREATE TRIGGER fail_cp BEFORE INSERT ON checkpoints "
                    "FOR EACH ROW EXECUTE FUNCTION fail_checkpoint()"
                )
                with fencing_scope(ctx), pytest.raises(psycopg.errors.RaiseException):
                    await saver.aput(config, checkpoint, {}, {"complex": 1})
                for table in ("checkpoints", "checkpoint_blobs"):
                    cur = await c.execute(
                        sql.SQL("SELECT count(*) FROM {}").format(sql.Identifier(table))
                    )
                    assert (await cur.fetchone())[0] == 0
                await c.execute("DROP TRIGGER fail_cp ON checkpoints")
                with fencing_scope(ctx):
                    saved = await saver.aput(config, checkpoint, {}, {"complex": 1})
                await c.execute(
                    "CREATE FUNCTION fail_write() RETURNS trigger LANGUAGE plpgsql "
                    "AS $$ BEGIN IF NEW.idx = 1 THEN RAISE EXCEPTION 'injected'; "
                    "END IF; RETURN NEW; END $$"
                )
                await c.execute(
                    "CREATE TRIGGER fail_write BEFORE INSERT ON checkpoint_writes "
                    "FOR EACH ROW EXECUTE FUNCTION fail_write()"
                )
                with fencing_scope(ctx), pytest.raises(psycopg.errors.RaiseException):
                    await saver.aput_writes(saved, [("c0", "v0"), ("c1", "v1")], "task")
                cur = await c.execute("SELECT count(*) FROM checkpoint_writes")
                assert (await cur.fetchone())[0] == 0
                cur = await c.execute(
                    "SELECT count(*) FROM pg_stat_activity WHERE datname=%s "
                    "AND state='idle in transaction'",
                    (admin_config["dbname"],),
                )
                assert (await cur.fetchone())[0] == 0
            assert await saver.aget(saved) is not None

    run_async(scenario())


def test_pg_parent_serialization_delta_snapshot_and_pending_writes_semantics():
    from langgraph.checkpoint.serde.types import _DeltaSnapshot

    from app.graph.contracts import ExecutionContext
    from app.infrastructure.checkpoint import checkpoint_serializer
    from app.runtime.models import RunUsage

    async def scenario():
        async with asyncio.timeout(30), disposable_fenced_db() as (admin_config, pool):
            ctx = await seed_thread(admin_config)
            saver = FencedPostgresSaver(pool, serde=checkpoint_serializer())
            config = {
                "configurable": {
                    "thread_id": str(ctx.thread_id),
                    "checkpoint_ns": "",
                    "extra": 1,
                    "fencing_token": "custom",
                }
            }
            checkpoint = empty_checkpoint()
            values = {
                "none": None,
                "text": "text",
                "int": 42,
                "float": 3.5,
                "bool": True,
                "app": ExecutionContext(
                    user_id="u", conversation_id="c", workflow_id="t", task_id="t", run_id="r"
                ),
                "usage": RunUsage(1, 20),
                "list": ["a", {"b": 1}],
                "delta": _DeltaSnapshot({"delta": [1, 2]}),
            }
            checkpoint["channel_values"] = values
            checkpoint["channel_versions"] = dict.fromkeys(values, 1)
            with fencing_scope(ctx):
                result = await saver.aput(config, checkpoint, {}, checkpoint["channel_versions"])
                for channel in ("__error__", "messages"):
                    await saver.aput_writes(result, [(channel, "first")], channel, "b")
                    await saver.aput_writes(result, [(channel, "second")], channel, "b")
                await saver.aput_writes(result, [("other", "early")], "early", "a")
            assert result == {
                "configurable": {
                    "thread_id": str(ctx.thread_id),
                    "checkpoint_ns": "",
                    "checkpoint_id": checkpoint["id"],
                }
            }
            async with pool.connection() as conn:
                cur = await conn.execute("SELECT checkpoint FROM checkpoints")
                inline = (await cur.fetchone())["checkpoint"]["channel_values"]
                for key in ("none", "text", "int", "float", "bool"):
                    assert inline[key] == values[key]
                assert inline["delta"] is True
                cur = await conn.execute("SELECT channel FROM checkpoint_blobs")
                assert {r["channel"] for r in await cur.fetchall()} == {
                    "app",
                    "usage",
                    "list",
                    "delta",
                }
            record = await saver.aget_tuple(result)
            assert record.checkpoint["channel_values"] == values
            assert record.pending_writes == [
                ("early", "other", "early"),
                ("__error__", "__error__", "second"),
                ("messages", "messages", "first"),
            ]

    run_async(scenario())


def test_pg_generation_rebuild_and_full_rejection_matrix():
    from app.context.v7_repository import GenerationMismatchError, V7ContextRepository
    from app.infrastructure.fenced_checkpoint import (
        FencingThreadMismatchError,
        MissingFencingContextError,
    )

    async def scenario():
        async with asyncio.timeout(30), disposable_fenced_db() as (admin_config, pool):
            ctx = await seed_thread(admin_config)
            repo, saver = V7ContextRepository(pool), FencedPostgresSaver(pool)
            config = {"configurable": {"thread_id": str(ctx.thread_id), "checkpoint_ns": ""}}
            with fencing_scope(ctx):
                saved = await saver.aput(config, empty_checkpoint(), {}, {})
            identity = {
                "user_id": ctx.user_id,
                "conversation_id": ctx.conversation_id,
                "thread_id": ctx.thread_id,
            }
            await repo.close_session_lifecycle(**identity, expected_generation=1)
            async with pool.connection() as conn:
                cur = await conn.execute(
                    "SELECT lifecycle_state FROM thread_lifecycle_generations WHERE thread_id=%s",
                    (ctx.thread_id,),
                )
                assert (await cur.fetchone())["lifecycle_state"] == "DELETED"
                cur = await conn.execute("SELECT count(*) AS n FROM checkpoints")
                assert (await cur.fetchone())["n"] == 0
            with fencing_scope(ctx), pytest.raises(GenerationMismatchError):
                await saver.aput(config, empty_checkpoint(), {}, {})
            triplet = await repo.rebuild_session_lifecycle(**identity, owner_instance_id="owner")
            assert (triplet.thread_generation, triplet.fencing_token) == (2, 1)
            with fencing_scope(ctx):
                with pytest.raises(GenerationMismatchError):
                    await saver.aput(config, empty_checkpoint(), {}, {})
                with pytest.raises(GenerationMismatchError):
                    await saver.aput_writes(saved, [("x", 1)], "task")
            new = FencingContext.from_triplet(
                triplet,
                owner_instance_id="owner",
                user_id=ctx.user_id,
                conversation_id=ctx.conversation_id,
            )
            with pytest.raises(MissingFencingContextError):
                await saver.aput(config, empty_checkpoint(), {}, {})
            for bad, error in [
                (FencingContext(ctx.thread_id, 2, 1, "wrong"), StaleFencingTokenError),
                (
                    FencingContext(ctx.thread_id, 2, 1, user_id="wrong", conversation_id="wrong"),
                    GenerationMismatchError,
                ),
            ]:
                with fencing_scope(bad), pytest.raises(error):
                    await saver.aput(config, empty_checkpoint(), {}, {})
            uppercase = {
                "configurable": {"thread_id": str(ctx.thread_id).upper(), "checkpoint_ns": ""}
            }
            with fencing_scope(new), pytest.raises(FencingThreadMismatchError):
                await saver.aput(uppercase, empty_checkpoint(), {}, {})
            with fencing_scope(new):
                await saver.aput(config, empty_checkpoint(), {}, {})
            await repo.release_lease(
                user_id=ctx.user_id,
                conversation_id=ctx.conversation_id,
                triplet=triplet,
                owner_instance_id="owner",
            )
            with fencing_scope(new), pytest.raises(StaleFencingTokenError):
                await saver.aput(config, empty_checkpoint(), {}, {})

    run_async(scenario())


async def wait_for_lock(admin_config):
    async with await psycopg.AsyncConnection.connect(**admin_config, autocommit=True) as conn:
        async with asyncio.timeout(5):
            while True:
                cur = await conn.execute(
                    "SELECT count(*) FROM pg_stat_activity WHERE datname=%s "
                    "AND wait_event_type='Lock'",
                    (admin_config["dbname"],),
                )
                if (await cur.fetchone())[0]:
                    return
                await asyncio.sleep(0.02)


def test_pg_dual_connection_lease_race_zombie_wakeup_and_tx_atomicity():
    from datetime import timedelta

    from app.context.v7_repository import V7ContextRepository

    async def scenario():
        async with asyncio.timeout(30), disposable_fenced_db() as (admin_config, pool):
            ctx = await seed_thread(admin_config)
            saver, repo = FencedPostgresSaver(pool), V7ContextRepository(pool)
            config = {"configurable": {"thread_id": str(ctx.thread_id), "checkpoint_ns": ""}}
            with fencing_scope(ctx):
                saved = await saver.aput(config, empty_checkpoint(), {}, {})
            async with await psycopg.AsyncConnection.connect(**admin_config, autocommit=True) as c:
                await c.execute(
                    "UPDATE session_leases SET lease_expires_at=clock_timestamp() "
                    "- interval '1 second' WHERE thread_id=%s",
                    (ctx.thread_id,),
                )
            triplet = await repo.acquire_or_takeover_lease(
                user_id=ctx.user_id,
                conversation_id=ctx.conversation_id,
                thread_id=ctx.thread_id,
                thread_generation=1,
                owner_instance_id="new",
                duration=timedelta(minutes=1),
            )
            assert triplet.fencing_token == 2
            with fencing_scope(ctx):
                with pytest.raises(StaleFencingTokenError):
                    await saver.aput(config, empty_checkpoint(), {}, {})
                with pytest.raises(StaleFencingTokenError):
                    await saver.aput_writes(saved, [("x", 1)], "task")
            current = FencingContext.from_triplet(triplet)
            async with pool.connection() as c, c.transaction():
                for table in ("thread_lifecycle_generations", "sessions", "session_leases"):
                    await c.execute(
                        sql.SQL("SELECT thread_id FROM {} WHERE thread_id=%s FOR UPDATE").format(
                            sql.Identifier(table)
                        ),
                        (ctx.thread_id,),
                    )

                async def writer():
                    with fencing_scope(current):
                        return await saver.aput(config, empty_checkpoint(), {}, {})

                task = asyncio.create_task(writer())
                await wait_for_lock(admin_config)
                await c.execute(
                    "UPDATE session_leases SET fencing_token=3 WHERE thread_id=%s", (ctx.thread_id,)
                )
            with pytest.raises(StaleFencingTokenError):
                await task
            assert await saver.aget(saved) is not None
            async with pool.connection() as c:
                cur = await c.execute("SELECT count(*) AS n FROM checkpoints")
                assert (await cur.fetchone())["n"] == 1
            async with await psycopg.AsyncConnection.connect(
                **admin_config, autocommit=True
            ) as admin:
                await admin.execute(
                    "CREATE TABLE saver_tx_audit (table_name text NOT NULL, pid integer NOT NULL, "
                    "xid text NOT NULL, lease_locked boolean NOT NULL, gen_locked boolean NOT NULL)"
                )
                await admin.execute(
                    sql.SQL("GRANT INSERT ON saver_tx_audit TO {}").format(
                        sql.Identifier(pool.kwargs["user"])
                    )
                )
                await admin.execute("""
                    CREATE FUNCTION audit_saver_tx() RETURNS trigger LANGUAGE plpgsql AS $$
                    BEGIN
                        INSERT INTO saver_tx_audit VALUES (
                            TG_TABLE_NAME, pg_backend_pid(), pg_current_xact_id()::text,
                            EXISTS (SELECT 1 FROM pg_locks l JOIN pg_class c ON c.oid=l.relation
                                    WHERE l.pid=pg_backend_pid() AND c.relname='session_leases'
                                    AND l.mode='RowShareLock' AND l.granted),
                            EXISTS (SELECT 1 FROM pg_locks l JOIN pg_class c ON c.oid=l.relation
                                    WHERE l.pid=pg_backend_pid()
                                    AND c.relname='thread_lifecycle_generations'
                                    AND l.mode='RowShareLock' AND l.granted));
                        RETURN NEW;
                    END $$
                """)
                for table in ("checkpoint_blobs", "checkpoints"):
                    await admin.execute(
                        sql.SQL(
                            "CREATE TRIGGER audit_saver BEFORE INSERT ON {} "
                            "FOR EACH ROW EXECUTE FUNCTION audit_saver_tx()"
                        ).format(sql.Identifier(table))
                    )
                checkpoint = empty_checkpoint()
                checkpoint["channel_values"] = {"blob": [1, 2]}
                checkpoint["channel_versions"] = {"blob": 1}
                with fencing_scope(FencingContext(ctx.thread_id, 1, 3)):
                    await saver.aput(config, checkpoint, {}, {"blob": 1})
                cur = await admin.execute(
                    "SELECT table_name,pid,xid,lease_locked,gen_locked FROM saver_tx_audit"
                )
                rows = await cur.fetchall()
                assert {row[0] for row in rows} == {"checkpoint_blobs", "checkpoints"}
                assert len(rows) == 2 and len({row[1] for row in rows}) == 1
                assert len({row[2] for row in rows}) == 1
                assert all(row[3] is True and row[4] is True for row in rows)

    run_async(scenario())


def test_pg_cancellation_concurrent_lock_order_and_deadlock_control():
    from datetime import timedelta

    from app.context.v7_repository import V7ContextRepository
    from app.infrastructure.fenced_checkpoint import get_fencing_context

    async def scenario():
        async with asyncio.timeout(30), disposable_fenced_db() as (admin_config, pool):
            ctx = await seed_thread(admin_config)
            saver, repo = FencedPostgresSaver(pool), V7ContextRepository(pool)
            config = {"configurable": {"thread_id": str(ctx.thread_id), "checkpoint_ns": ""}}

            async def write(checkpoint):
                with fencing_scope(ctx):
                    return await saver.aput(config, checkpoint, {}, {})

            async with pool.connection() as c, c.transaction():
                await c.execute(
                    "SELECT thread_id FROM thread_lifecycle_generations "
                    "WHERE thread_id=%s FOR UPDATE",
                    (ctx.thread_id,),
                )
                task = asyncio.create_task(write(empty_checkpoint()))
                await wait_for_lock(admin_config)
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            assert get_fencing_context() is None
            async with await psycopg.AsyncConnection.connect(
                **admin_config, autocommit=True
            ) as admin:
                cur = await admin.execute(
                    "SELECT count(*) FROM pg_stat_activity WHERE datname=%s "
                    "AND state='idle in transaction'",
                    (admin_config["dbname"],),
                )
                assert (await cur.fetchone())[0] == 0
            saved = await write(empty_checkpoint())

            async def write_pending():
                with fencing_scope(ctx):
                    await saver.aput_writes(saved, [("x", 1)], str(uuid4()))

            for iteration in range(3):
                operations = [
                    write(empty_checkpoint()),
                    write_pending(),
                    repo.renew_lease(
                        user_id=ctx.user_id,
                        conversation_id=ctx.conversation_id,
                        triplet=ctx.triplet,
                        owner_instance_id="owner",
                        duration=timedelta(minutes=1),
                    ),
                ]
                if iteration == 0:
                    operations.append(
                        repo.admit_run(
                            user_id=ctx.user_id,
                            conversation_id=ctx.conversation_id,
                            triplet=ctx.triplet,
                            owner_instance_id="owner",
                            run_id=str(uuid4()),
                            task_id=str(uuid4()),
                        )
                    )
                await asyncio.gather(*operations)
            # The initial checkpoint remains available after the concurrent operations.
            assert await saver.aget(saved) is not None
            checkpoint = empty_checkpoint()
            checkpoint["id"] = "cp-deadlock"
            await write(checkpoint)
            task = None
            try:
                async with pool.connection() as c, c.transaction():
                    await c.execute(
                        "SELECT checkpoint_id FROM checkpoints WHERE thread_id=%s "
                        "AND checkpoint_ns='' AND checkpoint_id='cp-deadlock' FOR UPDATE",
                        (str(ctx.thread_id),),
                    )
                    task = asyncio.create_task(write(checkpoint))
                    await wait_for_lock(admin_config)
                    await c.execute(
                        "SELECT current_generation FROM thread_lifecycle_generations "
                        "WHERE thread_id=%s FOR UPDATE",
                        (ctx.thread_id,),
                    )
            except psycopg.errors.DeadlockDetected:
                pass
            else:
                with pytest.raises(psycopg.errors.DeadlockDetected):
                    await task
                task = None
            if task is not None:
                await task

    run_async(scenario())
