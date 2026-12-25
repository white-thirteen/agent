"""Disposable PostgreSQL checks for V7 migration 012.

The historical-data, concurrency and privilege scenarios remain to be added.
"""

import asyncio
import hashlib
import os
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict
from psycopg_pool import AsyncConnectionPool

from app.context.v7_repository import (
    ApprovalConflictBlockedError,
    CasConflictError,
    CommitIntentConflictError,
    GenerationMismatchError,
    LeaseConflictError,
    ReconcileBindingConflictError,
    StaleFencingTokenError,
    V7ContextRepository,
    compute_reconcile_binding_digest,
    grant_runtime_least_privileges,
)
from scripts import run_async

ROOT = Path(__file__).resolve().parents[1]
FORBIDDEN = {"agent_demo", "agent_demo_test"}
OPTIONS = "-c lock_timeout=5000 -c statement_timeout=10000"


def connection_config(url):
    config = conninfo_to_dict(url)
    assert config.get("dbname") not in FORBIDDEN
    config.update(connect_timeout=5, options=OPTIONS)
    return config


@asynccontextmanager
async def disposable_db():
    admin_url = os.environ.get("AGENT_DISPOSABLE_PG_ADMIN_URL")
    runtime_url = os.environ.get("AGENT_DISPOSABLE_PG_RUNTIME_URL")
    if not admin_url or not runtime_url:
        pytest.skip("Disposable PostgreSQL connection settings are absent")
    admin_config = connection_config(admin_url)
    runtime_config = connection_config(runtime_url)
    name = "v703_t32_" + uuid4().hex[:12]
    created = False
    async with await psycopg.AsyncConnection.connect(**admin_config, autocommit=True) as admin:
        try:
            await admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
            created = True
            admin_config["dbname"] = name
            runtime_config["dbname"] = name
            yield admin_config, runtime_config
        finally:
            if created:
                await admin.execute(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                    "WHERE datname=%s AND pid <> pg_backend_pid()",
                    (name,),
                )
                await admin.execute(
                    sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(name))
                )


async def apply_all(conn, target=12):
    await conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations "
        "(version integer PRIMARY KEY, checksum text NOT NULL, "
        "applied_at timestamptz DEFAULT now())"
    )
    for path in sorted((ROOT / "migrations").glob("[0-9]*_*.sql")):
        version = int(path.name.split("_", 1)[0])
        if version > target:
            continue
        data = path.read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        async with conn.transaction():
            cur = await conn.execute(
                "SELECT checksum FROM schema_migrations WHERE version=%s", (version,)
            )
            row = await cur.fetchone()
            if row:
                assert row[0] == digest
                continue
            await conn.execute(data.decode("utf-8"))
            await conn.execute(
                "INSERT INTO schema_migrations(version,checksum) VALUES (%s,%s)",
                (version, digest),
            )


def test_empty_migration_checksum_and_repeat():
    async def scenario():
        async with asyncio.timeout(20), disposable_db() as (admin_config, _):
            async with await psycopg.AsyncConnection.connect(
                **admin_config, autocommit=True
            ) as conn:
                await apply_all(conn)
                await apply_all(conn)
                cur = await conn.execute("SELECT version FROM schema_migrations ORDER BY version")
                assert [row[0] for row in await cur.fetchall()] == list(range(1, 13))

    run_async(scenario())


async def assert_rolled_back_to_11(conn):
    cur = await conn.execute("SELECT to_regclass('public.thread_lifecycle_generations')")
    assert (await cur.fetchone())[0] is None
    cur = await conn.execute(
        "SELECT count(*) FROM information_schema.columns WHERE table_schema='public' "
        "AND table_name='context_archive' AND column_name='thread_generation'"
    )
    assert (await cur.fetchone())[0] == 0
    cur = await conn.execute("SELECT version FROM schema_migrations ORDER BY version")
    assert [row[0] for row in await cur.fetchall()] == list(range(1, 12))


async def insert_summary(conn, *, refs):
    await conn.execute(
        "INSERT INTO context_summary "
        "(user_id,conversation_id,summary_id,version,text,archive_refs,message_ids,input_hash,"
        "source_checkpoint_id,policy_version,model_version,prompt_version) "
        "VALUES ('u','c','s',1,'text',%s,ARRAY['m'],'h','cp','p','m','v')",
        (refs,),
    )


async def insert_legacy_history(conn, thread_id, *, refund_thread_id=None):
    application_id, operation_id, approval_id = uuid4(), uuid4(), uuid4()
    await conn.execute(
        "INSERT INTO sessions(user_id,conversation_id,thread_id) VALUES ('u','c',%s)", (thread_id,)
    )
    await conn.execute(
        "INSERT INTO demo_orders "
        "(order_id,owner_id,amount,currency,payment_status,is_refunded,created_at) "
        "VALUES ('order','u',10,'USD','paid',true,now())"
    )
    await conn.execute(
        "INSERT INTO refund_requests(application_id,operation_id,user_id,conversation_id,thread_id,"
        "task_id,workflow_id,order_id,call_id,tool_name,tool_version,raw_args,canonical_args,"
        "args_digest,amount,currency,status,execution_result,executed_at) "
        "VALUES (%s,%s,'u','c',%s,'t','t','order','call','refund','1','{}','{}','d',10,"
        "'USD','SUCCEEDED','{}',now())",
        (application_id, operation_id, refund_thread_id or thread_id),
    )
    await conn.execute(
        "INSERT INTO approvals(approval_id,application_id,subject_snapshot,subject_digest,"
        "decision,approver_id,decided_at) "
        "VALUES (%s,%s,'{\"task_id\":\"t\",\"workflow_id\":\"t\"}','d','APPROVED','actor',now())",
        (approval_id, application_id),
    )
    await conn.execute(
        "INSERT INTO context_archive(user_id,conversation_id,segment_id,archive_ref,message_ids,"
        "task_ids,content_hash,source_checkpoint_id,relative_path,status) "
        "VALUES ('u','c','segment','ref',ARRAY['m'],ARRAY['t'],'hash','cp','path','PREPARING')"
    )
    await insert_summary(conn, refs=["ref"])
    await conn.execute(
        "INSERT INTO context_summary(user_id,conversation_id,summary_id,version,text,archive_refs,"
        "message_ids,parent_summary_id,input_hash,source_checkpoint_id,policy_version,model_version,"
        "prompt_version) VALUES "
        "('u','c','child',1,'child',ARRAY['ref'],ARRAY['m'],'s','h2','cp','p','m','v')"
    )
    for revision, parent, summary in ((1, None, "s"), (2, 1, "child")):
        await conn.execute(
            "INSERT INTO context_revision(user_id,conversation_id,revision,base_revision,"
            "source_checkpoint_id,message_ids,content_hash,archive_refs,summary_id,policy_version,"
            "model_version,prompt_version,status) "
            "VALUES ('u','c',%s,%s,'cp',ARRAY['m'],'hash',ARRAY['ref'],%s,'p','m','v','PUBLISHED')",
            (revision, parent, summary),
        )
    await conn.execute(
        "INSERT INTO context_maintenance(maintenance_id,user_id,conversation_id,source_task_id,"
        "source_run_id,source_checkpoint_id,message_ids,content_hash,policy_version,budget_version,"
        "max_input_tokens,max_output_tokens,archive_refs,deadline_at,summary_id) "
        "VALUES ('maint','u','c','t','r','cp',ARRAY['m'],'h','p','b',10,10,ARRAY['ref'],now(),'s')"
    )
    await conn.execute(
        "INSERT INTO context_maintenance_attempt(attempt_id,maintenance_id,claim_id,status) "
        "VALUES ('attempt','maint','claim','RESERVED')"
    )
    await conn.execute(
        "INSERT INTO preference_command_receipt(user_id,operation_id,command_id,command_digest,"
        "command,expected_revision,status) VALUES "
        "('u','op','command','digest','{}',0,'APPLIED')"
    )
    return application_id, operation_id, approval_id


def test_legacy_upgrade_preserves_history():
    async def scenario():
        async with asyncio.timeout(20), disposable_db() as (config, _):
            async with await psycopg.AsyncConnection.connect(**config, autocommit=True) as conn:
                await apply_all(conn, 11)
                thread_id = uuid4()
                app_id, _, _ = await insert_legacy_history(conn, thread_id)
                await apply_all(conn)
                for table in (
                    "context_archive",
                    "context_summary",
                    "context_revision",
                    "context_maintenance",
                    "context_maintenance_attempt",
                    "refund_requests",
                    "approvals",
                ):
                    cur = await conn.execute(
                        sql.SQL("SELECT count(*),bool_and(thread_generation=1) FROM {}").format(
                            sql.Identifier(table)
                        )
                    )
                    count, valid = await cur.fetchone()
                    assert count > 0 and valid
                cur = await conn.execute(
                    "SELECT user_id,conversation_id,thread_id,thread_generation FROM approvals "
                    "WHERE application_id=%s",
                    (app_id,),
                )
                assert await cur.fetchone() == ("u", "c", thread_id, 1)
                cur = await conn.execute(
                    "SELECT user_id,conversation_id,thread_generation "
                    "FROM context_maintenance_attempt"
                )
                assert await cur.fetchone() == ("u", "c", 1)
                cur = await conn.execute(
                    "SELECT current_generation,lifecycle_state FROM thread_lifecycle_generations "
                    "WHERE thread_id=%s",
                    (thread_id,),
                )
                assert await cur.fetchone() == (1, "ACTIVE")
                cur = await conn.execute(
                    "SELECT indexdef FROM pg_indexes "
                    "WHERE indexname='context_archive_session_order'"
                )
                assert "thread_generation" in (await cur.fetchone())[0]
                cur = await conn.execute(
                    "SELECT indisunique AND indisvalid FROM pg_index "
                    "WHERE indexrelid='refund_requests_order_succeeded'::regclass"
                )
                assert (await cur.fetchone())[0]
                cur = await conn.execute(
                    "SELECT user_id,operation_id,status FROM preference_command_receipt"
                )
                assert await cur.fetchone() == ("u", "op", "APPLIED")

    run_async(scenario())


def test_mismatched_refund_thread_rolls_back():
    async def scenario():
        async with asyncio.timeout(20), disposable_db() as (config, _):
            async with await psycopg.AsyncConnection.connect(**config, autocommit=True) as conn:
                await apply_all(conn, 11)
                await insert_legacy_history(conn, uuid4(), refund_thread_id=uuid4())
                with pytest.raises(psycopg.errors.RaiseException, match="legacy context identity"):
                    await apply_all(conn)
                await assert_rolled_back_to_11(conn)

    run_async(scenario())


def test_history_refund_retains_session_across_rebuild():
    async def scenario():
        async with asyncio.timeout(20), disposable_db() as (config, _):
            async with await psycopg.AsyncConnection.connect(**config, autocommit=True) as conn:
                await apply_all(conn, 11)
                thread_id = uuid4()
                await insert_legacy_history(conn, thread_id)
                await apply_all(conn)
                repo = V7ContextRepository(None)
                async with conn.transaction():
                    assert not await repo.close_session_lifecycle(
                        user_id="u",
                        conversation_id="c",
                        thread_id=thread_id,
                        expected_generation=1,
                        conn=conn,
                    )
                cur = await conn.execute("SELECT thread_id FROM sessions WHERE user_id=%s", ("u",))
                assert (await cur.fetchone())[0] == thread_id
                async with conn.transaction():
                    lease = await repo.rebuild_session_lifecycle(
                        user_id="u",
                        conversation_id="c",
                        thread_id=thread_id,
                        owner_instance_id="test",
                        conn=conn,
                    )
                assert lease.thread_generation == 2
                cur = await conn.execute("SELECT thread_generation FROM refund_requests")
                assert (await cur.fetchone())[0] == 1

    run_async(scenario())


def test_generation_immutability():
    async def scenario():
        async with asyncio.timeout(20), disposable_db() as (config, _):
            async with await psycopg.AsyncConnection.connect(**config, autocommit=True) as conn:
                await apply_all(conn)
                thread_id = uuid4()
                await conn.execute(
                    "INSERT INTO thread_lifecycle_generations VALUES (%s,2,'ACTIVE',now())",
                    (thread_id,),
                )
                for statement, params in (
                    ("DELETE FROM thread_lifecycle_generations WHERE thread_id=%s", (thread_id,)),
                    (
                        "UPDATE thread_lifecycle_generations SET thread_id=%s WHERE thread_id=%s",
                        (uuid4(), thread_id),
                    ),
                    (
                        "UPDATE thread_lifecycle_generations SET current_generation=1 "
                        "WHERE thread_id=%s",
                        (thread_id,),
                    ),
                ):
                    with pytest.raises(psycopg.errors.RaiseException):
                        await conn.execute(statement, params)
                cur = await conn.execute(
                    "SELECT current_generation FROM thread_lifecycle_generations "
                    "WHERE thread_id=%s",
                    (thread_id,),
                )
                assert (await cur.fetchone())[0] == 2

    run_async(scenario())


def test_archive_reference_guards():
    async def scenario():
        async with asyncio.timeout(20), disposable_db() as (config, _):
            async with await psycopg.AsyncConnection.connect(**config, autocommit=True) as conn:
                await apply_all(conn, 11)
                await insert_legacy_history(conn, uuid4())
                await apply_all(conn)
                for statement, params in (
                    (
                        "UPDATE context_summary SET archive_refs=ARRAY['missing'] "
                        "WHERE summary_id=%s",
                        ("s",),
                    ),
                    ("DELETE FROM context_archive WHERE archive_ref=%s", ("ref",)),
                    (
                        "UPDATE context_archive SET archive_ref=%s WHERE archive_ref=%s",
                        ("new", "ref"),
                    ),
                ):
                    with pytest.raises(psycopg.errors.ForeignKeyViolation) as exc:
                        await conn.execute(statement, params)
                    assert exc.value.sqlstate == "23503"
                cur = await conn.execute("SELECT archive_ref FROM context_archive")
                assert (await cur.fetchone())[0] == "ref"

    run_async(scenario())


@pytest.mark.parametrize("invalid", ["orphan_summary", "missing_archive"])
def test_invalid_legacy_data_rolls_back(invalid):
    async def scenario():
        async with asyncio.timeout(20), disposable_db() as (config, _):
            async with await psycopg.AsyncConnection.connect(**config, autocommit=True) as conn:
                await apply_all(conn, 11)
                if invalid == "missing_archive":
                    await conn.execute(
                        "INSERT INTO sessions(user_id,conversation_id,thread_id) "
                        "VALUES ('u','c',%s)",
                        (uuid4(),),
                    )
                await insert_summary(conn, refs=["missing"] if invalid == "missing_archive" else [])
                with pytest.raises(psycopg.errors.RaiseException, match="legacy context identity"):
                    await apply_all(conn)
                await assert_rolled_back_to_11(conn)

    run_async(scenario())


def test_injected_migration_error_rolls_back():
    async def scenario():
        async with asyncio.timeout(20), disposable_db() as (config, _):
            async with await psycopg.AsyncConnection.connect(**config, autocommit=True) as conn:
                await apply_all(conn, 11)
                migration = (ROOT / "migrations/012_history_frontier_and_fencing.sql").read_text(
                    encoding="utf-8"
                )
                with pytest.raises(psycopg.errors.DivisionByZero):
                    async with conn.transaction():
                        await conn.execute(migration + "\nSELECT 1 / 0;")
                await assert_rolled_back_to_11(conn)

    run_async(scenario())


def test_reconcile_binding_digest_vector_and_nfc():
    values = dict(
        reconcile_run_id="r2",
        source_run_id="r1",
        user_id="u",
        conversation_id="c",
        thread_id="00000000-0000-0000-0000-000000000001",
        task_id="t",
        operation_id="00000000-0000-0000-0000-000000000002",
        source_approval_id="00000000-0000-0000-0000-000000000003",
        source_call_id="call",
        expected_call_digest="abc",
        checkpoint_ns="child",
        checkpoint_id="cp",
    )
    assert compute_reconcile_binding_digest(**values) == (
        "290bd220bd20d01798ba1b3a271c76c564cba2ed2980506b0e7dcbd8a2ffeca0"
    )
    assert compute_reconcile_binding_digest(**(values | {"user_id": "é"})) == (
        compute_reconcile_binding_digest(**(values | {"user_id": "e\u0301"}))
    )


def test_session_without_refund_closes_and_rebuilds():
    async def scenario():
        async with asyncio.timeout(20), disposable_db() as (config, _):
            async with await psycopg.AsyncConnection.connect(**config, autocommit=True) as conn:
                await apply_all(conn)
                repo = V7ContextRepository(None)
                thread_id = uuid4()
                async with conn.transaction():
                    assert (
                        await repo.ensure_session_and_generation("u", "c", thread_id, conn=conn)
                        == 1
                    )
                async with conn.transaction():
                    assert (
                        await repo.close_session_lifecycle(
                            user_id="u",
                            conversation_id="c",
                            thread_id=thread_id,
                            expected_generation=1,
                            conn=conn,
                        )
                        is True
                    )
                cur = await conn.execute(
                    "SELECT count(*) FROM sessions WHERE thread_id=%s", (thread_id,)
                )
                assert (await cur.fetchone())[0] == 0
                async with conn.transaction():
                    triplet = await repo.rebuild_session_lifecycle(
                        user_id="u",
                        conversation_id="c",
                        thread_id=thread_id,
                        owner_instance_id="test",
                        conn=conn,
                    )
                assert triplet.thread_generation == 2
                cur = await conn.execute(
                    "SELECT current_generation,lifecycle_state FROM thread_lifecycle_generations "
                    "WHERE thread_id=%s",
                    (thread_id,),
                )
                assert await cur.fetchone() == (2, "ACTIVE")

    run_async(scenario())


def test_cross_generation_uniqueness_fk_and_global_order_refund():
    async def scenario():
        async with asyncio.timeout(20), disposable_db() as (config, _):
            async with await psycopg.AsyncConnection.connect(**config, autocommit=True) as conn:
                await apply_all(conn, 11)
                thread_id = uuid4()
                await insert_legacy_history(conn, thread_id)
                await apply_all(conn)
                repo = V7ContextRepository(None)
                async with conn.transaction():
                    assert not await repo.close_session_lifecycle(
                        user_id="u",
                        conversation_id="c",
                        thread_id=thread_id,
                        expected_generation=1,
                        conn=conn,
                    )
                async with conn.transaction():
                    await repo.rebuild_session_lifecycle(
                        user_id="u",
                        conversation_id="c",
                        thread_id=thread_id,
                        owner_instance_id="test",
                        conn=conn,
                    )
                await conn.execute(
                    "INSERT INTO context_archive(user_id,conversation_id,thread_generation,"
                    "segment_id,archive_ref,message_ids,task_ids,content_hash,source_checkpoint_id,"
                    "relative_path,status) SELECT user_id,conversation_id,2,segment_id,archive_ref,"
                    "message_ids,task_ids,content_hash,source_checkpoint_id,relative_path,status "
                    "FROM context_archive WHERE thread_generation=1"
                )
                await conn.execute(
                    "INSERT INTO context_summary(user_id,conversation_id,thread_generation,"
                    "summary_id,"
                    "version,text,archive_refs,message_ids,parent_summary_id,input_hash,"
                    "source_checkpoint_id,policy_version,model_version,prompt_version) "
                    "SELECT user_id,conversation_id,2,summary_id,version,text,archive_refs,"
                    "message_ids,NULL,input_hash,source_checkpoint_id,policy_version,model_version,"
                    "prompt_version FROM context_summary WHERE thread_generation=1 "
                    "AND summary_id='s'"
                )
                await conn.execute(
                    "INSERT INTO context_revision(user_id,conversation_id,thread_generation,"
                    "revision,"
                    "base_revision,source_checkpoint_id,message_ids,content_hash,archive_refs,summary_id,"
                    "policy_version,model_version,prompt_version,status) "
                    "SELECT user_id,conversation_id,2,revision,NULL,source_checkpoint_id,"
                    "message_ids,"
                    "content_hash,archive_refs,summary_id,policy_version,model_version,prompt_version,"
                    "status FROM context_revision WHERE thread_generation=1 AND revision=1"
                )
                for table in ("context_archive", "context_summary", "context_revision"):
                    cur = await conn.execute(
                        sql.SQL("SELECT count(DISTINCT thread_generation) FROM {}").format(
                            sql.Identifier(table)
                        )
                    )
                    assert (await cur.fetchone())[0] == 2
                with pytest.raises(psycopg.errors.ForeignKeyViolation):
                    await conn.execute(
                        "INSERT INTO context_revision(user_id,conversation_id,thread_generation,"
                        "revision,source_checkpoint_id,message_ids,content_hash,archive_refs,summary_id,"
                        "policy_version,model_version,prompt_version,status) "
                        "VALUES ('u','c',2,3,'cp',ARRAY['m'],'h',ARRAY['ref'],'child',"
                        "'p','m','v','PUBLISHED')"
                    )
                await conn.execute(
                    "INSERT INTO refund_requests(application_id,operation_id,user_id,"
                    "conversation_id,"
                    "thread_id,thread_generation,task_id,workflow_id,order_id,call_id,tool_name,"
                    "tool_version,raw_args,canonical_args,args_digest,amount,currency,status) "
                    "VALUES (%s,%s,'u','c',%s,2,'t','t','order','call','refund','1','{}','{}',"
                    "'d',10,'USD','PENDING')",
                    (uuid4(), uuid4(), thread_id),
                )
                with pytest.raises(psycopg.errors.UniqueViolation):
                    await conn.execute(
                        "UPDATE refund_requests SET status='SUCCEEDED',execution_result='{}', "
                        "executed_at=now() WHERE thread_generation=2"
                    )

    run_async(scenario())


def test_outcome_and_reconcile_binding_immutability_and_deferred_triggers():
    async def scenario():
        async with asyncio.timeout(20), disposable_db() as (config, _):
            async with await psycopg.AsyncConnection.connect(**config, autocommit=True) as conn:
                await apply_all(conn, 11)
                thread_id = uuid4()
                app_id, operation_id, approval_id = await insert_legacy_history(conn, thread_id)
                await apply_all(conn)
                insert = (
                    "INSERT INTO agent_run_outcomes(run_id,user_id,conversation_id,thread_id,"
                    "thread_generation,task_id,execution_mode,task_run_seq,workflow_id,fencing_token,"
                    "execution_status,task_status,context_commit_status) "
                    "VALUES (%s,'u','c',%s,1,'t',%s,%s,'t',1,'FAILED','failed','NONE')"
                )
                await conn.execute(insert, ("source", thread_id, "NORMAL", 1))
                with pytest.raises(psycopg.errors.CheckViolation):
                    async with conn.transaction():
                        await conn.execute(insert, ("unbound", thread_id, "RECONCILE", 2))
                with pytest.raises(psycopg.errors.CheckViolation):
                    async with conn.transaction():
                        await conn.execute(insert, ("normal", thread_id, "NORMAL", 2))
                        await conn.execute(
                            "INSERT INTO reconcile_run_bindings(reconcile_run_id,source_run_id,"
                            "user_id,"
                            "conversation_id,thread_id,thread_generation,task_id,operation_id,"
                            "source_approval_id,source_application_id,source_call_id,expected_call_digest,"
                            "binding_digest,checkpoint_ns,checkpoint_id) "
                            "VALUES ('normal','source','u','c',%s,1,'t',%s,%s,%s,"
                            "'call','d','d','n','cp')",
                            (thread_id, operation_id, approval_id, app_id),
                        )
                repo = V7ContextRepository(None)
                async with conn.transaction():
                    lease = await repo.acquire_or_takeover_lease(
                        user_id="u",
                        conversation_id="c",
                        thread_id=thread_id,
                        thread_generation=1,
                        owner_instance_id="test",
                        duration=timedelta(seconds=30),
                        conn=conn,
                    )
                async with conn.transaction():
                    await repo.create_reconcile_run_and_binding(
                        user_id="u",
                        conversation_id="c",
                        triplet=lease,
                        reconcile_run_id="reconcile",
                        source_run_id="source",
                        task_id="t",
                        operation_id=operation_id,
                        source_approval_id=approval_id,
                        source_application_id=app_id,
                        source_call_id="call",
                        expected_call_digest="d",
                        checkpoint_ns="n",
                        checkpoint_id="cp",
                        owner_instance_id="test",
                        conn=conn,
                    )
                for statement in (
                    "UPDATE reconcile_run_bindings SET checkpoint_id='other'",
                    "DELETE FROM reconcile_run_bindings",
                    "UPDATE agent_run_outcomes SET execution_mode='NORMAL' "
                    "WHERE run_id='reconcile'",
                    "UPDATE agent_run_outcomes SET task_run_seq=100 WHERE run_id='reconcile'",
                ):
                    with pytest.raises(psycopg.errors.RaiseException):
                        await conn.execute(statement)
                cur = await conn.execute("SELECT count(*) FROM reconcile_run_bindings")
                assert (await cur.fetchone())[0] == 1
                cur = await conn.execute("SELECT * FROM reconcile_run_bindings")
                original = await cur.fetchone()
                with pytest.raises(ReconcileBindingConflictError):
                    async with conn.transaction():
                        await repo.create_reconcile_run_and_binding(
                            user_id="u",
                            conversation_id="c",
                            triplet=lease,
                            reconcile_run_id="another",
                            source_run_id="source",
                            task_id="t",
                            operation_id=operation_id,
                            source_approval_id=approval_id,
                            source_application_id=app_id,
                            source_call_id="call",
                            expected_call_digest="d",
                            checkpoint_ns="n",
                            checkpoint_id="cp",
                            conn=conn,
                        )
                cur = await conn.execute("SELECT * FROM reconcile_run_bindings")
                assert await cur.fetchone() == original

    run_async(scenario())


def test_runtime_role_least_privileges_and_ddl_denial():
    async def scenario():
        async with asyncio.timeout(20), disposable_db() as (admin_config, runtime_config):
            thread_id = uuid4()
            repo = V7ContextRepository(None)
            async with await psycopg.AsyncConnection.connect(
                **admin_config, autocommit=True
            ) as admin:
                await apply_all(admin)
                await grant_runtime_least_privileges(admin, runtime_role="v703_pg_runtime")
                async with admin.transaction():
                    await repo.ensure_session_and_generation("u", "c", thread_id, conn=admin)
            async with await psycopg.AsyncConnection.connect(
                **runtime_config, autocommit=True
            ) as runtime:
                cur = await runtime.execute("SELECT current_user")
                assert (await cur.fetchone())[0] == "v703_pg_runtime"
                for statement in (
                    "CREATE TABLE forbidden_test(id integer)",
                    "DROP TABLE context_archive",
                    "ALTER TABLE context_archive ADD COLUMN forbidden_test integer",
                    "DELETE FROM thread_lifecycle_generations",
                    "DELETE FROM reconcile_run_bindings",
                    "DELETE FROM context_archive",
                ):
                    with pytest.raises(psycopg.errors.InsufficientPrivilege):
                        await runtime.execute(statement)
                async with runtime.transaction():
                    lease = await repo.acquire_or_takeover_lease(
                        user_id="u",
                        conversation_id="c",
                        thread_id=thread_id,
                        thread_generation=1,
                        owner_instance_id="runtime",
                        duration=timedelta(seconds=30),
                        conn=runtime,
                    )
                async with runtime.transaction():
                    await repo.admit_run(
                        user_id="u",
                        conversation_id="c",
                        triplet=lease,
                        run_id="r",
                        task_id="t",
                        owner_instance_id="runtime",
                        conn=runtime,
                    )
                async with runtime.transaction():
                    await repo.execute_tx1_prepare_intent(
                        user_id="u",
                        conversation_id="c",
                        triplet=lease,
                        commit_id="adoption",
                        task_id="t",
                        run_id="r",
                        commit_kind="EPOCH_ADOPTION",
                        source_node="supervisor",
                        base_checkpoint_id=None,
                        base_anchor_revision=None,
                        target_anchor_revision=1,
                        base_epoch_id=0,
                        target_epoch_id=0,
                        base_frontier_hash=None,
                        target_frontier_hash="frontier",
                        expected_output_channels=["channel"],
                        expected_output_digest="digest",
                        target_hot_message_ids=["m"],
                        owner_instance_id="runtime",
                        conn=runtime,
                    )
                async with runtime.transaction():
                    await repo.execute_tx2_finalize_commit(
                        user_id="u",
                        conversation_id="c",
                        triplet=lease,
                        commit_id="adoption",
                        bound_checkpoint_id="cp",
                        recomputed_frontier_hash="frontier",
                        owner_instance_id="runtime",
                        conn=runtime,
                    )
                cur = await runtime.execute(
                    "SELECT adoption_commit_id,adoption_anchor_revision FROM agent_run_outcomes "
                    "WHERE run_id='r'"
                )
                assert await cur.fetchone() == ("adoption", 1)

    run_async(scenario())


def test_lease_multiconnection_concurrency():
    async def scenario():
        async with asyncio.timeout(20), disposable_db() as (config, _):
            async with await psycopg.AsyncConnection.connect(**config, autocommit=True) as setup:
                await apply_all(setup)
                thread_id = uuid4()
                repo = V7ContextRepository(None)
                async with setup.transaction():
                    await repo.ensure_session_and_generation("u", "c", thread_id, conn=setup)

                async def compete(owner):
                    async with await psycopg.AsyncConnection.connect(
                        **config, autocommit=True
                    ) as connection:
                        async with connection.transaction():
                            return await repo.acquire_or_takeover_lease(
                                user_id="u",
                                conversation_id="c",
                                thread_id=thread_id,
                                thread_generation=1,
                                owner_instance_id=owner,
                                duration=timedelta(seconds=30),
                                conn=connection,
                            )

                for expected in (1, 2):
                    results = await asyncio.gather(
                        compete("a"), compete("b"), return_exceptions=True
                    )
                    winners = [v for v in results if not isinstance(v, BaseException)]
                    failures = [v for v in results if isinstance(v, BaseException)]
                    assert len(winners) == 1 and winners[0].fencing_token == expected
                    assert len(failures) == 1 and isinstance(failures[0], LeaseConflictError)
                    cur = await setup.execute(
                        "SELECT count(*),max(fencing_token) FROM session_leases "
                        "WHERE thread_id=%s AND status='ACTIVE'",
                        (thread_id,),
                    )
                    assert await cur.fetchone() == (1, expected)
                    if expected == 1:
                        await setup.execute(
                            "UPDATE session_leases SET lease_expires_at=clock_timestamp() "
                            "- interval '1 second' "
                            "WHERE thread_id=%s",
                            (thread_id,),
                        )

    run_async(scenario())


def test_stale_generation_and_fencing_token_rejected():
    async def scenario():
        async with asyncio.timeout(20), disposable_db() as (config, _):
            async with await psycopg.AsyncConnection.connect(**config, autocommit=True) as conn:
                await apply_all(conn)
                repo, thread_id = V7ContextRepository(None), uuid4()
                async with conn.transaction():
                    await repo.ensure_session_and_generation("u", "c", thread_id, conn=conn)

                async def acquire(owner):
                    async with conn.transaction():
                        return await repo.acquire_or_takeover_lease(
                            user_id="u",
                            conversation_id="c",
                            thread_id=thread_id,
                            thread_generation=1,
                            owner_instance_id=owner,
                            duration=timedelta(seconds=30),
                            conn=conn,
                        )

                old = await acquire("a")
                await conn.execute(
                    "UPDATE session_leases SET lease_expires_at=clock_timestamp() "
                    "- interval '1 second' "
                    "WHERE thread_id=%s",
                    (thread_id,),
                )
                newer = await acquire("b")
                assert (old.fencing_token, newer.fencing_token) == (1, 2)

                async def assert_stale(lease, error_type):
                    writes = (
                        lambda: repo.admit_run(
                            user_id="u",
                            conversation_id="c",
                            triplet=lease,
                            run_id="r",
                            task_id="t",
                            conn=conn,
                        ),
                        lambda: repo.execute_tx1_prepare_intent(
                            user_id="u",
                            conversation_id="c",
                            triplet=lease,
                            commit_id="cid",
                            task_id="t",
                            run_id="r",
                            commit_kind="EPOCH_ADOPTION",
                            source_node="supervisor",
                            base_checkpoint_id=None,
                            base_anchor_revision=None,
                            target_anchor_revision=1,
                            base_epoch_id=0,
                            target_epoch_id=0,
                            base_frontier_hash=None,
                            target_frontier_hash="h",
                            expected_output_channels=[],
                            expected_output_digest="d",
                            target_hot_message_ids=[],
                            conn=conn,
                        ),
                        lambda: repo.execute_tx2_finalize_commit(
                            user_id="u",
                            conversation_id="c",
                            triplet=lease,
                            commit_id="cid",
                            bound_checkpoint_id="cp",
                            recomputed_frontier_hash="h",
                            conn=conn,
                        ),
                        lambda: repo.create_approval_conflict_block(
                            user_id="u",
                            conversation_id="c",
                            triplet=lease,
                            block_id=uuid4(),
                            task_id="t",
                            old_run_id="r",
                            conflict_type="test",
                            evidence_summary={},
                            conn=conn,
                        ),
                    )
                    for write in writes:
                        with pytest.raises(error_type):
                            async with conn.transaction():
                                await write()

                await assert_stale(old, StaleFencingTokenError)
                async with conn.transaction():
                    await repo.close_session_lifecycle(
                        user_id="u",
                        conversation_id="c",
                        thread_id=thread_id,
                        expected_generation=1,
                        conn=conn,
                    )
                async with conn.transaction():
                    current = await repo.rebuild_session_lifecycle(
                        user_id="u",
                        conversation_id="c",
                        thread_id=thread_id,
                        owner_instance_id="c",
                        conn=conn,
                    )
                await assert_stale(old, GenerationMismatchError)
                await assert_stale(newer, GenerationMismatchError)
                async with conn.transaction():
                    await repo.admit_run(
                        user_id="u",
                        conversation_id="c",
                        triplet=current,
                        run_id="r",
                        task_id="t",
                        owner_instance_id="c",
                        conn=conn,
                    )
                cur = await conn.execute(
                    "SELECT thread_generation,count(*) FROM agent_run_outcomes "
                    "GROUP BY thread_generation"
                )
                assert await cur.fetchall() == [(2, 1)]
                cur = await conn.execute("SELECT count(*) FROM context_commit_intent")
                assert (await cur.fetchone())[0] == 0

    run_async(scenario())


def test_tx1_tx2_completion_rollback_immutability_and_legacy_bootstrap():
    async def scenario():
        async with asyncio.timeout(20), disposable_db() as (config, _):
            async with await psycopg.AsyncConnection.connect(**config, autocommit=True) as conn:
                await apply_all(conn)
                repo, thread_id = V7ContextRepository(None), uuid4()
                async with conn.transaction():
                    await repo.ensure_session_and_generation("u", "c", thread_id, conn=conn)
                async with conn.transaction():
                    lease = await repo.acquire_or_takeover_lease(
                        user_id="u",
                        conversation_id="c",
                        thread_id=thread_id,
                        thread_generation=1,
                        owner_instance_id="owner",
                        duration=timedelta(seconds=30),
                        conn=conn,
                    )
                async with conn.transaction():
                    await repo.admit_run(
                        user_id="u",
                        conversation_id="c",
                        triplet=lease,
                        run_id="r",
                        task_id="t",
                        conn=conn,
                    )

                async def fail(_):
                    raise RuntimeError("injected")

                async def prepare(commit, *, completion=False, hook=None):
                    async with conn.transaction():
                        await repo.execute_tx1_prepare_intent(
                            user_id="u",
                            conversation_id="c",
                            triplet=lease,
                            commit_id=commit,
                            task_id="t",
                            run_id="r",
                            commit_kind="TASK_COMPLETION" if completion else "EPOCH_ADOPTION",
                            source_node="run_finish" if completion else "supervisor",
                            base_checkpoint_id="cp1" if completion else None,
                            base_anchor_revision=1 if completion else None,
                            target_anchor_revision=2 if completion else 1,
                            base_epoch_id=0,
                            target_epoch_id=0,
                            base_frontier_hash="h1" if completion else None,
                            target_frontier_hash="h2" if completion else "h1",
                            expected_output_channels=[],
                            expected_output_digest="d",
                            target_hot_message_ids=[],
                            on_before_commit=hook,
                            conn=conn,
                        )

                async def finalize(commit, *, completion=False, hook=None):
                    async with conn.transaction():
                        await repo.execute_tx2_finalize_commit(
                            user_id="u",
                            conversation_id="c",
                            triplet=lease,
                            commit_id=commit,
                            bound_checkpoint_id="cp2" if completion else "cp1",
                            recomputed_frontier_hash="h2" if completion else "h1",
                            terminal_execution_status="COMPLETED" if completion else None,
                            terminal_task_status="completed" if completion else None,
                            on_before_commit=hook,
                            conn=conn,
                        )

                with pytest.raises(RuntimeError, match="injected"):
                    await prepare("a", hook=fail)
                cur = await conn.execute("SELECT count(*) FROM context_commit_intent")
                assert (await cur.fetchone())[0] == 0
                await prepare("a")
                with pytest.raises(RuntimeError, match="injected"):
                    await finalize("a", hook=fail)
                cur = await conn.execute("SELECT count(*) FROM context_history_anchor")
                assert (await cur.fetchone())[0] == 0
                await finalize("a")
                await prepare("b", completion=True)
                await finalize("b", completion=True)
                cur = await conn.execute(
                    "SELECT adoption_commit_id,adoption_anchor_revision,completion_commit_id,"
                    "completion_anchor_revision,active_commit_id FROM agent_run_outcomes"
                )
                assert await cur.fetchone() == ("a", 1, "b", 2, None)
                with pytest.raises(psycopg.errors.RaiseException):
                    await conn.execute(
                        "UPDATE agent_run_outcomes SET adoption_commit_id=NULL,"
                        "adoption_anchor_revision=NULL WHERE run_id='r'"
                    )

    run_async(scenario())


def test_global_lock_ordering_concurrency_and_deadlock_detection():
    async def scenario():
        async with asyncio.timeout(20), disposable_db() as (config, _):
            async with await psycopg.AsyncConnection.connect(**config, autocommit=True) as setup:
                await apply_all(setup)
                thread_id = uuid4()
                repo = V7ContextRepository(None)
                async with setup.transaction():
                    await repo.ensure_session_and_generation("u", "c", thread_id, conn=setup)
                async with setup.transaction():
                    await repo.acquire_or_takeover_lease(
                        user_id="u",
                        conversation_id="c",
                        thread_id=thread_id,
                        thread_generation=1,
                        owner_instance_id="holder",
                        duration=timedelta(seconds=30),
                        conn=setup,
                    )
                a_locked, b_locked = asyncio.Event(), asyncio.Event()

                async def lock_in_order(reverse):
                    async with await psycopg.AsyncConnection.connect(
                        **config, autocommit=True
                    ) as conn:
                        first, second = (
                            ("session_leases", "thread_lifecycle_generations")
                            if reverse
                            else ("thread_lifecycle_generations", "session_leases")
                        )
                        async with conn.transaction():
                            await conn.execute(
                                sql.SQL(
                                    "SELECT thread_id FROM {} WHERE thread_id=%s FOR UPDATE"
                                ).format(sql.Identifier(first)),
                                (thread_id,),
                            )
                            (a_locked if reverse else b_locked).set()
                            await (b_locked if reverse else a_locked).wait()
                            await conn.execute(
                                sql.SQL(
                                    "SELECT thread_id FROM {} WHERE thread_id=%s FOR UPDATE"
                                ).format(sql.Identifier(second)),
                                (thread_id,),
                            )

                results = await asyncio.gather(
                    lock_in_order(True),
                    lock_in_order(False),
                    return_exceptions=True,
                )
                assert sum(isinstance(v, psycopg.errors.DeadlockDetected) for v in results) == 1
                assert sum(v is None for v in results) == 1
                async with setup.transaction():
                    await setup.execute(
                        "SELECT thread_id FROM thread_lifecycle_generations "
                        "WHERE thread_id=%s FOR UPDATE",
                        (thread_id,),
                    )
                    await setup.execute(
                        "SELECT thread_id FROM session_leases WHERE thread_id=%s FOR UPDATE",
                        (thread_id,),
                    )

    run_async(scenario())


def test_idempotent_tx2_abort_sse_and_reconcile_conflict():
    async def scenario():
        async with asyncio.timeout(20), disposable_db() as (config, _):
            async with await psycopg.AsyncConnection.connect(**config, autocommit=True) as conn:
                await apply_all(conn)
                repo, thread_id = V7ContextRepository(None), uuid4()
                async with conn.transaction():
                    await repo.ensure_session_and_generation("u", "c", thread_id, conn=conn)
                async with conn.transaction():
                    lease = await repo.acquire_or_takeover_lease(
                        user_id="u",
                        conversation_id="c",
                        thread_id=thread_id,
                        thread_generation=1,
                        owner_instance_id="owner",
                        duration=timedelta(seconds=30),
                        conn=conn,
                    )
                async with conn.transaction():
                    await repo.admit_run(
                        user_id="u",
                        conversation_id="c",
                        triplet=lease,
                        run_id="r",
                        task_id="t",
                        conn=conn,
                    )

                async def prepare(commit):
                    async with conn.transaction():
                        await repo.execute_tx1_prepare_intent(
                            user_id="u",
                            conversation_id="c",
                            triplet=lease,
                            commit_id=commit,
                            task_id="t",
                            run_id="r",
                            commit_kind="EPOCH_ADOPTION",
                            source_node="supervisor",
                            base_checkpoint_id=None,
                            base_anchor_revision=None,
                            target_anchor_revision=1,
                            base_epoch_id=0,
                            target_epoch_id=0,
                            base_frontier_hash=None,
                            target_frontier_hash="h",
                            expected_output_channels=[],
                            expected_output_digest="d",
                            target_hot_message_ids=[],
                            conn=conn,
                        )

                await prepare("abort")
                for expected in (False, True):
                    async with conn.transaction():
                        result = await repo.abort_commit_intent(
                            user_id="u",
                            conversation_id="c",
                            triplet=lease,
                            commit_id="abort",
                            conn=conn,
                        )
                    assert result["idempotent"] is expected
                for target in ("UNKNOWN", "ENQUEUED"):
                    async with conn.transaction():
                        await repo.update_sse_publish_status(
                            user_id="u",
                            conversation_id="c",
                            triplet=lease,
                            run_id="r",
                            target_status=target,
                            conn=conn,
                        )
                for target in ("UNKNOWN", "NOT_ATTEMPTED", "INCOMPLETE"):
                    with pytest.raises(CasConflictError):
                        async with conn.transaction():
                            await repo.update_sse_publish_status(
                                user_id="u",
                                conversation_id="c",
                                triplet=lease,
                                run_id="r",
                                target_status=target,
                                conn=conn,
                            )
                cur = await conn.execute("SELECT sse_publish_status FROM agent_run_outcomes")
                assert (await cur.fetchone())[0] == "ENQUEUED"

    run_async(scenario())


def test_intent_anchor_outcome_cas_conflict_blocks_and_freeze():
    async def scenario():
        async with asyncio.timeout(20), disposable_db() as (config, _):
            async with await psycopg.AsyncConnection.connect(**config, autocommit=True) as setup:
                await apply_all(setup)
                repo, thread_id = V7ContextRepository(None), uuid4()
                async with setup.transaction():
                    await repo.ensure_session_and_generation("u", "c", thread_id, conn=setup)
                async with setup.transaction():
                    lease = await repo.acquire_or_takeover_lease(
                        user_id="u",
                        conversation_id="c",
                        thread_id=thread_id,
                        thread_generation=1,
                        owner_instance_id="owner",
                        duration=timedelta(seconds=30),
                        conn=setup,
                    )
                async with setup.transaction():
                    await repo.admit_run(
                        user_id="u",
                        conversation_id="c",
                        triplet=lease,
                        run_id="r",
                        task_id="t",
                        conn=setup,
                    )

                async def prepare(commit):
                    async with await psycopg.AsyncConnection.connect(
                        **config, autocommit=True
                    ) as conn:
                        async with conn.transaction():
                            return await repo.execute_tx1_prepare_intent(
                                user_id="u",
                                conversation_id="c",
                                triplet=lease,
                                commit_id=commit,
                                task_id="t",
                                run_id="r",
                                commit_kind="EPOCH_ADOPTION",
                                source_node="supervisor",
                                base_checkpoint_id=None,
                                base_anchor_revision=None,
                                target_anchor_revision=1,
                                base_epoch_id=0,
                                target_epoch_id=0,
                                base_frontier_hash=None,
                                target_frontier_hash="h",
                                expected_output_channels=[],
                                expected_output_digest="d",
                                target_hot_message_ids=[],
                                conn=conn,
                            )

                results = await asyncio.gather(prepare("a"), prepare("b"), return_exceptions=True)
                assert sum(result is False for result in results) == 1
                assert sum(isinstance(result, CommitIntentConflictError) for result in results) == 1
                cur = await setup.execute(
                    "SELECT commit_id FROM context_commit_intent WHERE status='PREPARED'"
                )
                rows = await cur.fetchall()
                assert len(rows) == 1
                commit = rows[0][0]
                async with setup.transaction():
                    await repo.freeze_commit_intent(
                        user_id="u",
                        conversation_id="c",
                        triplet=lease,
                        commit_id=commit,
                        conn=setup,
                    )
                with pytest.raises(CommitIntentConflictError):
                    async with setup.transaction():
                        await repo.abort_commit_intent(
                            user_id="u",
                            conversation_id="c",
                            triplet=lease,
                            commit_id=commit,
                            conn=setup,
                        )
                async with setup.transaction():
                    await repo.unfreeze_commit_intent(
                        user_id="u",
                        conversation_id="c",
                        triplet=lease,
                        commit_id=commit,
                        conn=setup,
                    )

                async def finalize():
                    async with await psycopg.AsyncConnection.connect(
                        **config, autocommit=True
                    ) as conn:
                        async with conn.transaction():
                            return await repo.execute_tx2_finalize_commit(
                                user_id="u",
                                conversation_id="c",
                                triplet=lease,
                                commit_id=commit,
                                bound_checkpoint_id="cp",
                                recomputed_frontier_hash="h",
                                conn=conn,
                            )

                results = await asyncio.gather(finalize(), finalize())
                assert sorted(result["idempotent"] for result in results) == [False, True]
                with pytest.raises(CasConflictError):
                    async with setup.transaction():
                        await repo.execute_tx2_finalize_commit(
                            user_id="u",
                            conversation_id="c",
                            triplet=lease,
                            commit_id=commit,
                            bound_checkpoint_id="cp",
                            recomputed_frontier_hash="wrong",
                            conn=setup,
                        )
                cur = await setup.execute("SELECT count(*) FROM context_history_anchor")
                assert (await cur.fetchone())[0] == 1

    run_async(scenario())


def test_legacy_bootstrap_priority_one_atomicity():
    async def scenario():
        async with asyncio.timeout(20), disposable_db() as (config, _):
            async with await psycopg.AsyncConnection.connect(**config, autocommit=True) as conn:
                await apply_all(conn, 11)
                thread_id = uuid4()
                await insert_legacy_history(conn, thread_id)
                await apply_all(conn)
                repo = V7ContextRepository(None)
                async with conn.transaction():
                    lease = await repo.acquire_or_takeover_lease(
                        user_id="u",
                        conversation_id="c",
                        thread_id=thread_id,
                        thread_generation=1,
                        owner_instance_id="owner",
                        duration=timedelta(seconds=30),
                        conn=conn,
                    )
                override = {
                    "override_id": "override",
                    "task_id": "t",
                    "created_by_run_id": "r",
                    "last_used_run_id": "r",
                    "base_epoch_id": 0,
                    "base_frontier_hash": "base",
                    "base_checkpoint_id": "cp",
                    "summary_id": "s",
                    "summary_content_hash": "hash",
                    "covered_message_ids": ["m"],
                    "remainder_message_ids": [],
                    "override_frontier_hash": "frontier",
                    "bound_checkpoint_id": "cp",
                }

                async def fail(_):
                    raise RuntimeError("injected")

                async def bootstrap(hook=None):
                    async with conn.transaction():
                        await repo.bootstrap_legacy_anchor(
                            user_id="u",
                            conversation_id="c",
                            triplet=lease,
                            checkpoint_id="cp",
                            epoch_id=1,
                            frontier_hash="frontier",
                            hot_message_ids=[],
                            summary_id="s",
                            summary_content_hash="hash",
                            legacy_override=override,
                            on_before_commit=hook,
                            conn=conn,
                        )

                with pytest.raises(RuntimeError, match="injected"):
                    await bootstrap(fail)
                for table in ("context_history_anchor", "context_run_override"):
                    cur = await conn.execute(
                        sql.SQL("SELECT count(*) FROM {}").format(sql.Identifier(table))
                    )
                    assert (await cur.fetchone())[0] == 0
                await bootstrap()
                cur = await conn.execute(
                    "SELECT anchor_revision,status FROM context_history_anchor"
                )
                assert await cur.fetchone() == (1, "COMMITTED")
                cur = await conn.execute(
                    "SELECT generation,status,legacy_migrated FROM context_run_override"
                )
                assert await cur.fetchone() == (1, "CHECKPOINT_BOUND", True)

    run_async(scenario())


def test_approval_block_version_cas_and_terminated_tombstone():
    async def scenario():
        async with asyncio.timeout(20), disposable_db() as (config, _):
            async with await psycopg.AsyncConnection.connect(**config, autocommit=True) as conn:
                await apply_all(conn)
                repo, thread_id, block_id = V7ContextRepository(None), uuid4(), uuid4()
                async with conn.transaction():
                    await repo.ensure_session_and_generation("u", "c", thread_id, conn=conn)
                async with conn.transaction():
                    lease = await repo.acquire_or_takeover_lease(
                        user_id="u",
                        conversation_id="c",
                        thread_id=thread_id,
                        thread_generation=1,
                        owner_instance_id="owner",
                        duration=timedelta(seconds=30),
                        conn=conn,
                    )
                async with conn.transaction():
                    await repo.admit_run(
                        user_id="u",
                        conversation_id="c",
                        triplet=lease,
                        run_id="old",
                        task_id="t",
                        conn=conn,
                    )
                async with conn.transaction():
                    await repo.create_approval_conflict_block(
                        user_id="u",
                        conversation_id="c",
                        triplet=lease,
                        block_id=block_id,
                        task_id="t",
                        old_run_id="old",
                        conflict_type="test",
                        evidence_summary={},
                        conn=conn,
                    )
                cur = await conn.execute("SELECT execution_status FROM agent_run_outcomes")
                assert (await cur.fetchone())[0] == "FAILED"

                async def assert_blocked():
                    with pytest.raises(ApprovalConflictBlockedError):
                        async with conn.transaction():
                            await repo.admit_run(
                                user_id="u",
                                conversation_id="c",
                                triplet=lease,
                                run_id="new",
                                task_id="t",
                                conn=conn,
                            )

                await assert_blocked()
                async with conn.transaction():
                    await repo.transition_approval_conflict_block(
                        user_id="u",
                        conversation_id="c",
                        triplet=lease,
                        block_id=block_id,
                        expected_version=1,
                        target_status="RECONCILING",
                        conn=conn,
                    )
                with pytest.raises(CasConflictError):
                    async with conn.transaction():
                        await repo.transition_approval_conflict_block(
                            user_id="u",
                            conversation_id="c",
                            triplet=lease,
                            block_id=block_id,
                            expected_version=1,
                            target_status="TERMINATED",
                            conn=conn,
                        )
                async with conn.transaction():
                    await repo.transition_approval_conflict_block(
                        user_id="u",
                        conversation_id="c",
                        triplet=lease,
                        block_id=block_id,
                        expected_version=2,
                        target_status="TERMINATED",
                        conn=conn,
                    )
                await assert_blocked()
                cur = await conn.execute("SELECT status,version FROM approval_conflict_blocks")
                assert await cur.fetchone() == ("TERMINATED", 3)

    run_async(scenario())


def test_generation_transition_guards_regression():
    async def scenario():
        async with asyncio.timeout(20), disposable_db() as (config, _):
            async with await psycopg.AsyncConnection.connect(**config, autocommit=True) as conn:
                await apply_all(conn)
                thread_id = uuid4()
                await conn.execute(
                    "INSERT INTO thread_lifecycle_generations VALUES (%s,1,'ACTIVE',now())",
                    (thread_id,),
                )
                for statement in (
                    "UPDATE thread_lifecycle_generations SET current_generation=2 "
                    "WHERE thread_id=%s",
                    "UPDATE thread_lifecycle_generations SET current_generation=2, "
                    "lifecycle_state='DELETED' WHERE thread_id=%s",
                ):
                    with pytest.raises(psycopg.errors.CheckViolation):
                        await conn.execute(statement, (thread_id,))
                await conn.execute(
                    "UPDATE thread_lifecycle_generations SET lifecycle_state='DELETED' "
                    "WHERE thread_id=%s",
                    (thread_id,),
                )
                for statement in (
                    "UPDATE thread_lifecycle_generations SET lifecycle_state='ACTIVE' "
                    "WHERE thread_id=%s",
                    "UPDATE thread_lifecycle_generations SET current_generation=2 "
                    "WHERE thread_id=%s",
                ):
                    with pytest.raises(psycopg.errors.CheckViolation):
                        await conn.execute(statement, (thread_id,))
                await conn.execute(
                    "UPDATE thread_lifecycle_generations SET lifecycle_state='ACTIVE', "
                    "current_generation=2 WHERE thread_id=%s",
                    (thread_id,),
                )
                cur = await conn.execute(
                    "SELECT current_generation,lifecycle_state FROM thread_lifecycle_generations "
                    "WHERE thread_id=%s",
                    (thread_id,),
                )
                assert await cur.fetchone() == (2, "ACTIVE")

    run_async(scenario())


def test_history_truncate_triggers_regression():
    async def scenario():
        async with asyncio.timeout(20), disposable_db() as (config, _):
            async with await psycopg.AsyncConnection.connect(**config, autocommit=True) as conn:
                await apply_all(conn)
                for table in (
                    "thread_lifecycle_generations",
                    "agent_run_outcomes",
                    "reconcile_run_bindings",
                    "context_archive",
                    "context_commit_intent",
                    "context_history_anchor",
                    "approval_conflict_blocks",
                ):
                    with pytest.raises(psycopg.errors.CheckViolation) as exc:
                        await conn.execute(
                            sql.SQL("TRUNCATE TABLE {} CASCADE").format(
                                sql.Identifier("public", table)
                            )
                        )
                    assert exc.value.sqlstate == "23514"

    run_async(scenario())


def test_external_transaction_savepoint_and_pending_state_regression():
    async def scenario():
        async with asyncio.timeout(20), disposable_db() as (config, _):
            async with await psycopg.AsyncConnection.connect(**config, autocommit=True) as conn:
                await apply_all(conn)
                repo, thread_id = V7ContextRepository(None), uuid4()
                async with conn.transaction():
                    await repo.ensure_session_and_generation("u", "c", thread_id, conn=conn)
                async with conn.transaction():
                    lease = await repo.acquire_or_takeover_lease(
                        user_id="u",
                        conversation_id="c",
                        thread_id=thread_id,
                        thread_generation=1,
                        owner_instance_id="owner",
                        duration=timedelta(seconds=30),
                        conn=conn,
                    )
                async with conn.transaction():
                    await repo.admit_run(
                        user_id="u",
                        conversation_id="c",
                        triplet=lease,
                        run_id="r",
                        task_id="t",
                        conn=conn,
                    )
                async with conn.transaction():
                    await repo.execute_tx1_prepare_intent(
                        user_id="u",
                        conversation_id="c",
                        triplet=lease,
                        commit_id="cid",
                        task_id="t",
                        run_id="r",
                        commit_kind="EPOCH_ADOPTION",
                        source_node="supervisor",
                        base_checkpoint_id=None,
                        base_anchor_revision=None,
                        target_anchor_revision=1,
                        base_epoch_id=0,
                        target_epoch_id=0,
                        base_frontier_hash=None,
                        target_frontier_hash="h",
                        expected_output_channels=[],
                        expected_output_digest="d",
                        target_hot_message_ids=[],
                        conn=conn,
                    )
                async with conn.transaction():
                    await conn.execute(
                        "UPDATE agent_run_outcomes SET context_commit_status='NONE' "
                        "WHERE run_id='r'"
                    )
                    with pytest.raises(CasConflictError):
                        await repo.execute_tx2_finalize_commit(
                            user_id="u",
                            conversation_id="c",
                            triplet=lease,
                            commit_id="cid",
                            bound_checkpoint_id="cp",
                            recomputed_frontier_hash="h",
                            conn=conn,
                        )
                async with await psycopg.AsyncConnection.connect(
                    **config, autocommit=True
                ) as verify:
                    cur = await verify.execute("SELECT count(*) FROM context_history_anchor")
                    assert (await cur.fetchone())[0] == 0
                    cur = await verify.execute("SELECT status FROM context_commit_intent")
                    assert (await cur.fetchone())[0] == "PREPARED"
                    cur = await verify.execute(
                        "SELECT execution_status,context_commit_status,active_commit_id "
                        "FROM agent_run_outcomes"
                    )
                    assert await cur.fetchone() == ("RUNNING", "NONE", "cid")

    run_async(scenario())


def test_archive_reference_concurrent_delete_waits_and_rejects():
    async def scenario():
        async with asyncio.timeout(20), disposable_db() as (config, _):
            async with await psycopg.AsyncConnection.connect(**config, autocommit=True) as setup:
                await apply_all(setup)
                await setup.execute(
                    "INSERT INTO context_archive(user_id,conversation_id,thread_generation,"
                    "segment_id,"
                    "archive_ref,message_ids,task_ids,content_hash,source_checkpoint_id,relative_path,"
                    "status) VALUES ('u','c',1,'seg','ref',ARRAY['m'],ARRAY['t'],"
                    "'hash','cp','path','PREPARING')"
                )
                async with (
                    await psycopg.AsyncConnection.connect(**config, autocommit=True) as writer,
                    await psycopg.AsyncConnection.connect(**config, autocommit=True) as deleter,
                ):
                    pid = deleter.info.backend_pid
                    started = asyncio.Event()

                    async def delete():
                        async with deleter.transaction():
                            started.set()
                            await deleter.execute(
                                "DELETE FROM context_archive WHERE archive_ref='ref'"
                            )

                    async with writer.transaction():
                        await writer.execute(
                            "INSERT INTO context_summary(user_id,conversation_id,thread_generation,"
                            "summary_id,version,text,archive_refs,message_ids,input_hash,"
                            "source_checkpoint_id,policy_version,model_version,prompt_version) "
                            "VALUES ('u','c',1,'s',1,'text',ARRAY['ref'],ARRAY['m'],"
                            "'h','cp','p','m','v')"
                        )
                        task = asyncio.create_task(delete())
                        await started.wait()
                        while True:
                            cur = await setup.execute(
                                "SELECT wait_event_type FROM pg_stat_activity WHERE pid=%s", (pid,)
                            )
                            row = await cur.fetchone()
                            if row and row[0] == "Lock":
                                break
                            if task.done():
                                await task
                                pytest.fail("Archive delete did not wait for the reference")
                    with pytest.raises(psycopg.errors.ForeignKeyViolation) as exc:
                        await task
                    assert exc.value.sqlstate == "23503"
                cur = await setup.execute("SELECT count(*) FROM context_archive")
                assert (await cur.fetchone())[0] == 1
                cur = await setup.execute(
                    "SELECT archive_refs FROM context_summary WHERE summary_id='s'"
                )
                assert (await cur.fetchone())[0] == ["ref"]

    run_async(scenario())


def test_reconcile_rejects_mismatched_refund_digest():
    async def scenario():
        async with asyncio.timeout(20), disposable_db() as (config, _):
            async with await psycopg.AsyncConnection.connect(**config, autocommit=True) as conn:
                await apply_all(conn, 11)
                thread_id = uuid4()
                app_id, operation_id, approval_id = await insert_legacy_history(conn, thread_id)
                await apply_all(conn)
                await conn.execute(
                    "INSERT INTO agent_run_outcomes(run_id,user_id,conversation_id,thread_id,"
                    "thread_generation,task_id,execution_mode,task_run_seq,workflow_id,fencing_token,"
                    "execution_status,task_status,context_commit_status) "
                    "VALUES ('source','u','c',%s,1,'t','NORMAL',1,'t',1,'FAILED','failed','NONE')",
                    (thread_id,),
                )
                repo = V7ContextRepository(None)
                async with conn.transaction():
                    lease = await repo.acquire_or_takeover_lease(
                        user_id="u",
                        conversation_id="c",
                        thread_id=thread_id,
                        thread_generation=1,
                        owner_instance_id="owner",
                        duration=timedelta(seconds=30),
                        conn=conn,
                    )
                with pytest.raises(CasConflictError):
                    async with conn.transaction():
                        await repo.create_reconcile_run_and_binding(
                            user_id="u",
                            conversation_id="c",
                            triplet=lease,
                            reconcile_run_id="new",
                            source_run_id="source",
                            task_id="t",
                            operation_id=operation_id,
                            source_approval_id=approval_id,
                            source_application_id=app_id,
                            source_call_id="call",
                            expected_call_digest="incorrect",
                            checkpoint_ns="n",
                            checkpoint_id="cp",
                            conn=conn,
                        )
                cur = await conn.execute("SELECT count(*) FROM agent_run_outcomes")
                assert (await cur.fetchone())[0] == 1
                cur = await conn.execute("SELECT count(*) FROM reconcile_run_bindings")
                assert (await cur.fetchone())[0] == 0

    run_async(scenario())


def test_abort_rejects_when_base_anchor_changed():
    async def scenario():
        async with asyncio.timeout(20), disposable_db() as (config, _):
            async with await psycopg.AsyncConnection.connect(**config, autocommit=True) as conn:
                await apply_all(conn)
                repo, thread_id = V7ContextRepository(None), uuid4()
                async with conn.transaction():
                    await repo.ensure_session_and_generation("u", "c", thread_id, conn=conn)
                async with conn.transaction():
                    lease = await repo.acquire_or_takeover_lease(
                        user_id="u",
                        conversation_id="c",
                        thread_id=thread_id,
                        thread_generation=1,
                        owner_instance_id="owner",
                        duration=timedelta(seconds=30),
                        conn=conn,
                    )
                async with conn.transaction():
                    await repo.bootstrap_legacy_anchor(
                        user_id="u",
                        conversation_id="c",
                        triplet=lease,
                        checkpoint_id="cp",
                        epoch_id=0,
                        frontier_hash="base",
                        hot_message_ids=[],
                        conn=conn,
                    )
                async with conn.transaction():
                    await repo.admit_run(
                        user_id="u",
                        conversation_id="c",
                        triplet=lease,
                        run_id="r",
                        task_id="t",
                        conn=conn,
                    )
                async with conn.transaction():
                    await repo.execute_tx1_prepare_intent(
                        user_id="u",
                        conversation_id="c",
                        triplet=lease,
                        commit_id="cid",
                        task_id="t",
                        run_id="r",
                        commit_kind="EPOCH_ADOPTION",
                        source_node="supervisor",
                        base_checkpoint_id="cp",
                        base_anchor_revision=1,
                        target_anchor_revision=2,
                        base_epoch_id=0,
                        target_epoch_id=0,
                        base_frontier_hash="base",
                        target_frontier_hash="target",
                        expected_output_channels=[],
                        expected_output_digest="d",
                        target_hot_message_ids=[],
                        conn=conn,
                    )
                await conn.execute("UPDATE context_history_anchor SET frontier_hash='changed'")
                with pytest.raises(CasConflictError):
                    async with conn.transaction():
                        await repo.abort_commit_intent(
                            user_id="u",
                            conversation_id="c",
                            triplet=lease,
                            commit_id="cid",
                            conn=conn,
                        )
                cur = await conn.execute(
                    "SELECT status,recovery_blocked FROM context_commit_intent"
                )
                assert await cur.fetchone() == ("PREPARED", False)
                cur = await conn.execute(
                    "SELECT execution_status,context_commit_status,active_commit_id "
                    "FROM agent_run_outcomes"
                )
                assert await cur.fetchone() == ("RUNNING", "PENDING", "cid")

    run_async(scenario())


def test_runtime_role_cannot_delete_retained_history_tables():
    async def scenario():
        async with asyncio.timeout(20), disposable_db() as (admin_config, runtime_config):
            async with await psycopg.AsyncConnection.connect(
                **admin_config, autocommit=True
            ) as admin:
                await apply_all(admin, 11)
                thread_id = uuid4()
                app_id, operation_id, approval_id = await insert_legacy_history(admin, thread_id)
                await apply_all(admin)
                await admin.execute(
                    "INSERT INTO agent_run_outcomes(run_id,user_id,conversation_id,thread_id,"
                    "thread_generation,task_id,execution_mode,task_run_seq,workflow_id,fencing_token,"
                    "execution_status,task_status,context_commit_status) "
                    "VALUES ('source','u','c',%s,1,'t','NORMAL',1,'t',1,'FAILED','failed','NONE')",
                    (thread_id,),
                )
                repo = V7ContextRepository(None)
                async with admin.transaction():
                    lease = await repo.acquire_or_takeover_lease(
                        user_id="u",
                        conversation_id="c",
                        thread_id=thread_id,
                        thread_generation=1,
                        owner_instance_id="seed",
                        duration=timedelta(seconds=30),
                        conn=admin,
                    )
                async with admin.transaction():
                    await repo.create_reconcile_run_and_binding(
                        user_id="u",
                        conversation_id="c",
                        triplet=lease,
                        reconcile_run_id="rec",
                        source_run_id="source",
                        task_id="t",
                        operation_id=operation_id,
                        source_approval_id=approval_id,
                        source_application_id=app_id,
                        source_call_id="call",
                        expected_call_digest="d",
                        checkpoint_ns="n",
                        checkpoint_id="cp",
                        conn=admin,
                    )
                await admin.execute(
                    "INSERT INTO context_commit_intent(commit_id,user_id,conversation_id,thread_id,"
                    "thread_generation,task_id,run_id,commit_kind,source_node,fencing_token,"
                    "target_anchor_revision,base_epoch_id,target_epoch_id,target_frontier_hash,"
                    "expected_output_channels,expected_output_digest,"
                    "target_hot_message_ids,status) "
                    "VALUES ('ci','u','c',%s,1,'t','source','EPOCH_ADOPTION','supervisor',1,1,0,0,"
                    "'h',ARRAY[]::text[],'d',ARRAY[]::text[],'FINALIZED')",
                    (thread_id,),
                )
                await admin.execute(
                    "INSERT INTO context_history_anchor(user_id,conversation_id,thread_id,"
                    "thread_generation,anchor_revision,checkpoint_id,fencing_token,epoch_id,"
                    "hot_message_ids,frontier_hash,status) "
                    "VALUES ('u','c',%s,1,1,'cp',1,0,ARRAY[]::text[],'h','COMMITTED')",
                    (thread_id,),
                )
                await admin.execute(
                    "INSERT INTO approval_conflict_blocks(block_id,user_id,conversation_id,"
                    "thread_id,thread_generation,task_id,old_run_id,conflict_type,"
                    "evidence_summary,status,closed_at) "
                    "VALUES (%s,'u','c',%s,1,'t','source','test','{}','TERMINATED',now())",
                    (uuid4(), thread_id),
                )
                await admin.execute(
                    "INSERT INTO context_run_override(override_id,user_id,conversation_id,"
                    "thread_id,"
                    "thread_generation,task_id,generation,created_by_run_id,last_used_run_id,fencing_token,"
                    "base_epoch_id,base_frontier_hash,base_checkpoint_id,summary_id,summary_content_hash,"
                    "covered_message_ids,remainder_message_ids,override_frontier_hash,status) "
                    "VALUES ('ov','u','c',%s,1,'t',1,'source','source',1,0,'h','cp','s','hash',"
                    "ARRAY[]::text[],ARRAY[]::text[],'h','CHECKPOINT_BOUND')",
                    (thread_id,),
                )
                for table in ("checkpoints", "checkpoint_blobs", "checkpoint_writes"):
                    await admin.execute(
                        sql.SQL("CREATE TABLE {} (thread_id text)").format(sql.Identifier(table))
                    )
                    await admin.execute(
                        sql.SQL("INSERT INTO {} VALUES (%s)").format(sql.Identifier(table)),
                        ("temporary",),
                    )
                spare_thread = uuid4()
                await admin.execute(
                    "INSERT INTO sessions(user_id,conversation_id,thread_id) "
                    "VALUES ('spare','c',%s)",
                    (spare_thread,),
                )
                await grant_runtime_least_privileges(admin, runtime_role="v703_pg_runtime")
                pool = AsyncConnectionPool(
                    kwargs=runtime_config, min_size=1, max_size=2, open=False
                )
                async with pool:
                    async with pool.connection() as conn:
                        for table in (
                            "thread_lifecycle_generations",
                            "agent_run_outcomes",
                            "reconcile_run_bindings",
                            "context_archive",
                            "context_commit_intent",
                            "context_history_anchor",
                            "approval_conflict_blocks",
                            "refund_requests",
                            "approvals",
                            "context_summary",
                            "context_revision",
                            "context_maintenance",
                            "context_maintenance_attempt",
                            "context_run_override",
                            "demo_orders",
                            "preference_command_receipt",
                        ):
                            query = sql.SQL("SELECT count(*) FROM {}").format(sql.Identifier(table))
                            before = (await (await admin.execute(query)).fetchone())[0]
                            assert before >= 1, table
                            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                                async with conn.transaction():
                                    await conn.execute(
                                        sql.SQL("DELETE FROM {}").format(sql.Identifier(table))
                                    )
                            after = (await (await admin.execute(query)).fetchone())[0]
                            assert after == before
                        for table in ("checkpoints", "checkpoint_blobs", "checkpoint_writes"):
                            async with conn.transaction():
                                cur = await conn.execute(
                                    sql.SQL("DELETE FROM {} WHERE thread_id=%s").format(
                                        sql.Identifier(table)
                                    ),
                                    ("temporary",),
                                )
                                assert cur.rowcount == 1
                        for table, value in (
                            ("session_leases", thread_id),
                            ("sessions", spare_thread),
                        ):
                            async with conn.transaction():
                                cur = await conn.execute(
                                    sql.SQL("DELETE FROM {} WHERE thread_id=%s").format(
                                        sql.Identifier(table)
                                    ),
                                    (value,),
                                )
                                assert cur.rowcount == 1

    run_async(scenario())


def test_concurrent_tx2_finalize_and_abort_single_winner_no_deadlock():
    async def scenario():
        async with asyncio.timeout(20), disposable_db() as (admin_config, runtime_config):
            async with await psycopg.AsyncConnection.connect(
                **admin_config, autocommit=True
            ) as admin:
                await apply_all(admin)
                await grant_runtime_least_privileges(admin, runtime_role="v703_pg_runtime")
                pool = AsyncConnectionPool(
                    kwargs=runtime_config, min_size=2, max_size=2, open=False
                )
                async with pool:
                    repo = V7ContextRepository(pool)
                    for i in range(3):
                        user, thread_id = f"u{i}", uuid4()
                        await repo.ensure_session_and_generation(user, "c", thread_id)
                        lease = await repo.acquire_or_takeover_lease(
                            user_id=user,
                            conversation_id="c",
                            thread_id=thread_id,
                            thread_generation=1,
                            owner_instance_id="owner",
                            duration=timedelta(seconds=30),
                        )
                        await repo.admit_run(
                            user_id=user,
                            conversation_id="c",
                            triplet=lease,
                            run_id=f"r{i}",
                            task_id="t",
                        )
                        await repo.execute_tx1_prepare_intent(
                            user_id=user,
                            conversation_id="c",
                            triplet=lease,
                            commit_id=f"cid{i}",
                            task_id="t",
                            run_id=f"r{i}",
                            commit_kind="EPOCH_ADOPTION",
                            source_node="supervisor",
                            base_checkpoint_id=None,
                            base_anchor_revision=None,
                            target_anchor_revision=1,
                            base_epoch_id=0,
                            target_epoch_id=0,
                            base_frontier_hash=None,
                            target_frontier_hash="h",
                            expected_output_channels=[],
                            expected_output_digest="d",
                            target_hot_message_ids=[],
                        )
                        ready = [asyncio.Event(), asyncio.Event()]
                        pids = [None, None]

                        async def attempt(
                            index,
                            pids=pids,
                            ready=ready,
                            user=user,
                            lease=lease,
                            i=i,
                        ):
                            async with pool.connection() as conn:
                                async with conn.transaction():
                                    pids[index] = conn.info.backend_pid
                                    ready[index].set()
                                    if index == 0:
                                        return await repo.execute_tx2_finalize_commit(
                                            user_id=user,
                                            conversation_id="c",
                                            triplet=lease,
                                            commit_id=f"cid{i}",
                                            bound_checkpoint_id="cp",
                                            recomputed_frontier_hash="h",
                                            conn=conn,
                                        )
                                    return await repo.abort_commit_intent(
                                        user_id=user,
                                        conversation_id="c",
                                        triplet=lease,
                                        commit_id=f"cid{i}",
                                        conn=conn,
                                    )

                        async with admin.transaction():
                            await admin.execute(
                                "SELECT thread_id FROM thread_lifecycle_generations "
                                "WHERE thread_id=%s FOR UPDATE",
                                (thread_id,),
                            )
                            tasks = [asyncio.create_task(attempt(j)) for j in range(2)]
                            await asyncio.gather(*(event.wait() for event in ready))
                            while True:
                                await admin.execute("SELECT pg_stat_clear_snapshot()")
                                cur = await admin.execute(
                                    "SELECT count(*) FROM pg_stat_activity WHERE pid=ANY(%s) "
                                    "AND wait_event_type='Lock'",
                                    (pids,),
                                )
                                if (await cur.fetchone())[0] == 2:
                                    break
                                if any(task.done() for task in tasks):
                                    pytest.fail(
                                        "Repository tasks did not wait on the lifecycle lock"
                                    )
                        results = await asyncio.gather(*tasks, return_exceptions=True)
                        assert sum(isinstance(r, Exception) for r in results) == 1
                        failure = next(r for r in results if isinstance(r, Exception))
                        assert isinstance(failure, (CasConflictError, CommitIntentConflictError))
                        cur = await admin.execute(
                            "SELECT i.status,o.context_commit_status,o.active_commit_id,"
                            "(SELECT count(*) FROM context_history_anchor a "
                            "WHERE a.user_id=i.user_id) FROM context_commit_intent i "
                            "JOIN agent_run_outcomes o ON o.run_id=i.run_id "
                            "WHERE i.commit_id=%s",
                            (f"cid{i}",),
                        )
                        state = await cur.fetchone()
                        assert state in (
                            ("FINALIZED", "COMMITTED", None, 1),
                            ("ABORTED", "FAILED", None, 0),
                        )

    run_async(scenario())


async def race_under_lifecycle_lock(admin, pool, thread_id, operations):
    """Start both runtime transactions and release them only after both wait on the row lock."""
    ready = [asyncio.Event(), asyncio.Event()]
    pids = [None, None]

    async def worker(index):
        async with pool.connection() as conn:
            async with conn.transaction():
                pids[index] = conn.info.backend_pid
                ready[index].set()
                return await operations[index](conn)

    async with admin.transaction():
        await admin.execute(
            "SELECT thread_id FROM thread_lifecycle_generations WHERE thread_id=%s FOR UPDATE",
            (thread_id,),
        )
        tasks = [asyncio.create_task(worker(i)) for i in range(2)]
        await asyncio.gather(*(event.wait() for event in ready))
        while True:
            await admin.execute("SELECT pg_stat_clear_snapshot()")
            cur = await admin.execute(
                "SELECT count(*) FROM pg_stat_activity WHERE pid=ANY(%s) "
                "AND wait_event_type='Lock'",
                (pids,),
            )
            if (await cur.fetchone())[0] == 2:
                break
            if any(task.done() for task in tasks):
                pytest.fail("Both repository operations must wait for the lifecycle lock")
    return await asyncio.gather(*tasks, return_exceptions=True)


def test_concurrent_admit_run_and_approval_conflict_block_no_deadlock():
    async def scenario():
        async with asyncio.timeout(20), disposable_db() as (admin_config, runtime_config):
            async with await psycopg.AsyncConnection.connect(
                **admin_config, autocommit=True
            ) as admin:
                await apply_all(admin)
                await grant_runtime_least_privileges(admin, runtime_role="v703_pg_runtime")
                async with AsyncConnectionPool(
                    kwargs=runtime_config, min_size=2, max_size=2, open=False
                ) as pool:
                    repo = V7ContextRepository(pool)
                    for index in range(5):
                        user, thread_id = f"user{index}", uuid4()
                        await repo.ensure_session_and_generation(user, "c", thread_id)
                        lease = await repo.acquire_or_takeover_lease(
                            user_id=user,
                            conversation_id="c",
                            thread_id=thread_id,
                            thread_generation=1,
                            owner_instance_id="owner",
                            duration=timedelta(seconds=30),
                        )
                        await repo.admit_run(
                            user_id=user,
                            conversation_id="c",
                            triplet=lease,
                            run_id=f"old{index}",
                            task_id="t",
                        )

                        async def admit(conn, user=user, lease=lease, index=index):
                            return await repo.admit_run(
                                user_id=user,
                                conversation_id="c",
                                triplet=lease,
                                run_id=f"new{index}",
                                task_id="t",
                                conn=conn,
                            )

                        async def block(conn, user=user, lease=lease, index=index):
                            return await repo.create_approval_conflict_block(
                                user_id=user,
                                conversation_id="c",
                                triplet=lease,
                                block_id=uuid4(),
                                task_id="t",
                                old_run_id=f"old{index}",
                                conflict_type="test",
                                evidence_summary={},
                                conn=conn,
                            )

                        admitted, blocked = await race_under_lifecycle_lock(
                            admin, pool, thread_id, (admit, block)
                        )
                        assert blocked is None
                        assert isinstance(
                            admitted, (ApprovalConflictBlockedError, CasConflictError)
                        )
                        cur = await admin.execute(
                            "SELECT execution_status,context_commit_status FROM agent_run_outcomes "
                            "WHERE run_id=%s",
                            (f"old{index}",),
                        )
                        assert await cur.fetchone() == ("FAILED", "NONE")
                        cur = await admin.execute(
                            "SELECT status FROM approval_conflict_blocks WHERE thread_id=%s",
                            (thread_id,),
                        )
                        assert await cur.fetchone() == ("ACTIVE",)

    run_async(scenario())


def test_concurrent_reconcile_binding_single_winner_no_deadlock():
    async def scenario():
        async with asyncio.timeout(20), disposable_db() as (admin_config, runtime_config):
            async with await psycopg.AsyncConnection.connect(
                **admin_config, autocommit=True
            ) as admin:
                await apply_all(admin, 11)
                thread_id = uuid4()
                app_id, operation_id, approval_id = await insert_legacy_history(admin, thread_id)
                await apply_all(admin)
                await grant_runtime_least_privileges(admin, runtime_role="v703_pg_runtime")
                await admin.execute(
                    "INSERT INTO agent_run_outcomes(run_id,user_id,conversation_id,thread_id,"
                    "thread_generation,task_id,execution_mode,task_run_seq,workflow_id,fencing_token,"
                    "execution_status,task_status,context_commit_status) "
                    "VALUES ('source','u','c',%s,1,'t','NORMAL',1,'t',1,'FAILED','failed','NONE')",
                    (thread_id,),
                )
                async with AsyncConnectionPool(
                    kwargs=runtime_config, min_size=2, max_size=2, open=False
                ) as pool:
                    repo = V7ContextRepository(pool)
                    lease = await repo.acquire_or_takeover_lease(
                        user_id="u",
                        conversation_id="c",
                        thread_id=thread_id,
                        thread_generation=1,
                        owner_instance_id="owner",
                        duration=timedelta(seconds=30),
                    )

                    async def create(conn, run_id):
                        return await repo.create_reconcile_run_and_binding(
                            user_id="u",
                            conversation_id="c",
                            triplet=lease,
                            reconcile_run_id=run_id,
                            source_run_id="source",
                            task_id="t",
                            operation_id=operation_id,
                            source_approval_id=approval_id,
                            source_application_id=app_id,
                            source_call_id="call",
                            expected_call_digest="d",
                            checkpoint_ns="n",
                            checkpoint_id="cp",
                            conn=conn,
                        )

                    async def first(conn):
                        return await create(conn, "new1")

                    async def second(conn):
                        return await create(conn, "new2")

                    results = await race_under_lifecycle_lock(
                        admin, pool, thread_id, (first, second)
                    )
                    assert sum(isinstance(r, str) for r in results) == 1
                    assert sum(isinstance(r, ReconcileBindingConflictError) for r in results) == 1
                    cur = await admin.execute(
                        "SELECT count(*) FROM agent_run_outcomes WHERE execution_mode='RECONCILE'"
                    )
                    assert (await cur.fetchone())[0] == 1
                    cur = await admin.execute("SELECT count(*) FROM reconcile_run_bindings")
                    assert (await cur.fetchone())[0] == 1

    run_async(scenario())


def test_get_run_outcome_hides_previous_generation():
    async def scenario():
        async with asyncio.timeout(20), disposable_db() as (config, _):
            async with await psycopg.AsyncConnection.connect(**config, autocommit=True) as conn:
                await apply_all(conn)
                repo, thread_id = V7ContextRepository(None), uuid4()
                async with conn.transaction():
                    await repo.ensure_session_and_generation("u", "c", thread_id, conn=conn)
                await conn.execute(
                    "INSERT INTO agent_run_outcomes(run_id,user_id,conversation_id,thread_id,"
                    "thread_generation,task_id,execution_mode,task_run_seq,workflow_id,fencing_token,"
                    "execution_status,task_status,context_commit_status) "
                    "VALUES ('old','u','c',%s,1,'t','NORMAL',1,'t',1,'FAILED','failed','NONE')",
                    (thread_id,),
                )
                async with conn.transaction():
                    await repo.close_session_lifecycle(
                        user_id="u",
                        conversation_id="c",
                        thread_id=thread_id,
                        expected_generation=1,
                        conn=conn,
                    )
                async with conn.transaction():
                    await repo.rebuild_session_lifecycle(
                        user_id="u",
                        conversation_id="c",
                        thread_id=thread_id,
                        owner_instance_id="owner",
                        conn=conn,
                    )
                async with conn.transaction():
                    assert await repo.get_run_outcome("u", "c", "old", conn=conn) is None
                    assert (
                        await repo.get_run_outcome("u", "c", "old", thread_generation=1, conn=conn)
                        is None
                    )
                cur = await conn.execute(
                    "SELECT thread_generation FROM agent_run_outcomes WHERE run_id='old'"
                )
                assert await cur.fetchone() == (1,)

    run_async(scenario())


@pytest.mark.parametrize("status", ["PAUSED", "WAITING_INPUT", "WAITING_APPROVAL"])
def test_reconcile_admission_rejects_non_terminal_source(status):
    async def scenario():
        async with asyncio.timeout(20), disposable_db() as (config, _):
            async with await psycopg.AsyncConnection.connect(**config, autocommit=True) as conn:
                await apply_all(conn, 11)
                thread_id = uuid4()
                app_id, operation_id, approval_id = await insert_legacy_history(conn, thread_id)
                await apply_all(conn)
                task_status = {
                    "PAUSED": "paused",
                    "WAITING_INPUT": "needs_input",
                    "WAITING_APPROVAL": "waiting_approval",
                }[status]
                await conn.execute(
                    "INSERT INTO agent_run_outcomes(run_id,user_id,conversation_id,thread_id,"
                    "thread_generation,task_id,execution_mode,task_run_seq,workflow_id,fencing_token,"
                    "execution_status,task_status,context_commit_status) "
                    "VALUES ('source','u','c',%s,1,'t','NORMAL',1,'t',1,%s,%s,'NONE')",
                    (thread_id, status, task_status),
                )
                repo = V7ContextRepository(None)
                async with conn.transaction():
                    lease = await repo.acquire_or_takeover_lease(
                        user_id="u",
                        conversation_id="c",
                        thread_id=thread_id,
                        thread_generation=1,
                        owner_instance_id="owner",
                        duration=timedelta(seconds=30),
                        conn=conn,
                    )
                with pytest.raises(CasConflictError):
                    async with conn.transaction():
                        await repo.create_reconcile_run_and_binding(
                            user_id="u",
                            conversation_id="c",
                            triplet=lease,
                            reconcile_run_id="new",
                            source_run_id="source",
                            task_id="t",
                            operation_id=operation_id,
                            source_approval_id=approval_id,
                            source_application_id=app_id,
                            source_call_id="call",
                            expected_call_digest="d",
                            checkpoint_ns="n",
                            checkpoint_id="cp",
                            conn=conn,
                        )
                cur = await conn.execute("SELECT count(*) FROM reconcile_run_bindings")
                assert (await cur.fetchone())[0] == 0

    run_async(scenario())


def test_reconcile_rejects_other_task_active_and_serializes_concurrent_admit():
    async def scenario():
        async with asyncio.timeout(20), disposable_db() as (admin_config, runtime_config):
            async with await psycopg.AsyncConnection.connect(
                **admin_config, autocommit=True
            ) as admin:
                await apply_all(admin, 11)
                thread_id = uuid4()
                app_id, operation_id, approval_id = await insert_legacy_history(admin, thread_id)
                await apply_all(admin)
                await grant_runtime_least_privileges(admin, runtime_role="v703_pg_runtime")
                await admin.execute(
                    "INSERT INTO agent_run_outcomes(run_id,user_id,conversation_id,thread_id,"
                    "thread_generation,task_id,execution_mode,task_run_seq,workflow_id,fencing_token,"
                    "execution_status,task_status,context_commit_status) "
                    "VALUES ('source','u','c',%s,1,'t','NORMAL',1,'t',1,'FAILED','failed','NONE')",
                    (thread_id,),
                )
                async with AsyncConnectionPool(
                    kwargs=runtime_config, min_size=2, max_size=2, open=False
                ) as pool:
                    repo = V7ContextRepository(pool)
                    lease = await repo.acquire_or_takeover_lease(
                        user_id="u",
                        conversation_id="c",
                        thread_id=thread_id,
                        thread_generation=1,
                        owner_instance_id="owner",
                        duration=timedelta(seconds=30),
                    )

                    async def reconcile(conn):
                        return await repo.create_reconcile_run_and_binding(
                            user_id="u",
                            conversation_id="c",
                            triplet=lease,
                            reconcile_run_id="rec1",
                            source_run_id="source",
                            task_id="t",
                            operation_id=operation_id,
                            source_approval_id=approval_id,
                            source_application_id=app_id,
                            source_call_id="call",
                            expected_call_digest="d",
                            checkpoint_ns="n",
                            checkpoint_id="cp",
                            conn=conn,
                        )

                    for status in ("RUNNING", "COMMIT_PENDING"):
                        await admin.execute(
                            "INSERT INTO agent_run_outcomes(run_id,user_id,conversation_id,"
                            "thread_id,"
                            "thread_generation,task_id,execution_mode,task_run_seq,workflow_id,fencing_token,"
                            "execution_status,task_status,context_commit_status) "
                            "VALUES ('other','u','c',%s,1,'other_task','NORMAL',1,"
                            "'other_task',1,%s,"
                            "'running','NONE')",
                            (thread_id, status),
                        )
                        with pytest.raises(CasConflictError):
                            async with pool.connection() as conn, conn.transaction():
                                await reconcile(conn)
                        # Outcomes cannot be deleted, so use a terminal state between cases.
                        await admin.execute(
                            "UPDATE agent_run_outcomes SET execution_status='FAILED', "
                            "task_status='failed' WHERE run_id='other'"
                        )
                        if status == "RUNNING":
                            await admin.execute(
                                "UPDATE agent_run_outcomes SET execution_status='COMMIT_PENDING', "
                                "task_status='running' WHERE run_id='other'"
                            )
                            break
                    with pytest.raises(CasConflictError):
                        async with pool.connection() as conn, conn.transaction():
                            await reconcile(conn)
                    await admin.execute(
                        "UPDATE agent_run_outcomes SET execution_status='FAILED', "
                        "task_status='failed' WHERE run_id='other'"
                    )

                    async def admit(conn):
                        return await repo.admit_run(
                            user_id="u",
                            conversation_id="c",
                            triplet=lease,
                            run_id="other_run",
                            task_id="other_task",
                            conn=conn,
                        )

                    results = await race_under_lifecycle_lock(
                        admin, pool, thread_id, (admit, reconcile)
                    )
                    assert sum(isinstance(value, CasConflictError) for value in results) == 1
                    assert sum(not isinstance(value, BaseException) for value in results) == 1
                    cur = await admin.execute(
                        "SELECT count(*) FROM agent_run_outcomes WHERE execution_status='RUNNING'"
                    )
                    assert (await cur.fetchone())[0] == 1

    run_async(scenario())


def test_tx2_completion_rejects_non_pending_context_commit_status():
    async def scenario():
        async with asyncio.timeout(20), disposable_db() as (config, _):
            async with await psycopg.AsyncConnection.connect(**config, autocommit=True) as conn:
                await apply_all(conn)
                repo, thread_id = V7ContextRepository(None), uuid4()
                async with conn.transaction():
                    await repo.ensure_session_and_generation("u", "c", thread_id, conn=conn)
                async with conn.transaction():
                    lease = await repo.acquire_or_takeover_lease(
                        user_id="u",
                        conversation_id="c",
                        thread_id=thread_id,
                        thread_generation=1,
                        owner_instance_id="owner",
                        duration=timedelta(seconds=30),
                        conn=conn,
                    )
                async with conn.transaction():
                    await repo.admit_run(
                        user_id="u",
                        conversation_id="c",
                        triplet=lease,
                        run_id="r",
                        task_id="t",
                        conn=conn,
                    )
                async with conn.transaction():
                    await repo.execute_tx1_prepare_intent(
                        user_id="u",
                        conversation_id="c",
                        triplet=lease,
                        commit_id="completion",
                        task_id="t",
                        run_id="r",
                        commit_kind="TASK_COMPLETION",
                        source_node="run_finish",
                        base_checkpoint_id=None,
                        base_anchor_revision=None,
                        target_anchor_revision=1,
                        base_epoch_id=0,
                        target_epoch_id=0,
                        base_frontier_hash=None,
                        target_frontier_hash="h",
                        expected_output_channels=[],
                        expected_output_digest="d",
                        target_hot_message_ids=[],
                        conn=conn,
                    )
                await conn.execute("UPDATE agent_run_outcomes SET context_commit_status='NONE'")
                with pytest.raises(CasConflictError):
                    async with conn.transaction():
                        await repo.execute_tx2_finalize_commit(
                            user_id="u",
                            conversation_id="c",
                            triplet=lease,
                            commit_id="completion",
                            bound_checkpoint_id="cp",
                            recomputed_frontier_hash="h",
                            terminal_execution_status="COMPLETED",
                            terminal_task_status="completed",
                            conn=conn,
                        )
                cur = await conn.execute("SELECT status FROM context_commit_intent")
                assert await cur.fetchone() == ("PREPARED",)
                cur = await conn.execute("SELECT count(*) FROM context_history_anchor")
                assert (await cur.fetchone())[0] == 0

    run_async(scenario())


@pytest.mark.parametrize("delete_first", [False, True])
def test_archive_concurrent_key_update_and_delete_first_reject(delete_first):
    async def scenario():
        async with asyncio.timeout(20), disposable_db() as (config, _):
            async with await psycopg.AsyncConnection.connect(**config, autocommit=True) as setup:
                await apply_all(setup)
                await setup.execute(
                    "INSERT INTO context_archive(user_id,conversation_id,thread_generation,"
                    "segment_id,archive_ref,message_ids,task_ids,content_hash,source_checkpoint_id,"
                    "relative_path,status) "
                    "VALUES ('u','c',1,'seg','ref',ARRAY['m'],ARRAY['t'],'h','cp','p','PREPARING')"
                )
                async with (
                    await psycopg.AsyncConnection.connect(**config, autocommit=True) as first,
                    await psycopg.AsyncConnection.connect(**config, autocommit=True) as second,
                ):
                    started = asyncio.Event()

                    async def wait_on_archive():
                        async with second.transaction():
                            started.set()
                            if delete_first:
                                await second.execute(
                                    "INSERT INTO context_summary(user_id,conversation_id,"
                                    "thread_generation,"
                                    "summary_id,version,text,archive_refs,message_ids,input_hash,"
                                    "source_checkpoint_id,policy_version,model_version,"
                                    "prompt_version) "
                                    "VALUES ('u','c',1,'s',1,'text',ARRAY['ref'],ARRAY['m'],"
                                    "'h','cp','p','m','v')"
                                )
                            else:
                                await second.execute(
                                    "UPDATE context_archive SET archive_ref='renamed' "
                                    "WHERE archive_ref='ref'"
                                )

                    async with first.transaction():
                        if delete_first:
                            await first.execute(
                                "DELETE FROM context_archive WHERE archive_ref='ref'"
                            )
                        else:
                            await first.execute(
                                "INSERT INTO context_maintenance(maintenance_id,user_id,"
                                "conversation_id,"
                                "thread_generation,source_task_id,source_run_id,source_checkpoint_id,"
                                "message_ids,content_hash,policy_version,budget_version,max_input_tokens,"
                                "max_output_tokens,archive_refs,deadline_at) "
                                "VALUES ('m','u','c',1,'t','r','cp',ARRAY['m'],'h','p','b',10,10,"
                                "ARRAY['ref'],now())"
                            )
                        task = asyncio.create_task(wait_on_archive())
                        await started.wait()
                        while True:
                            cur = await setup.execute(
                                "SELECT wait_event_type FROM pg_stat_activity WHERE pid=%s",
                                (second.info.backend_pid,),
                            )
                            row = await cur.fetchone()
                            if row and row[0] == "Lock":
                                break
                            if task.done():
                                await task
                                pytest.fail("Concurrent operation did not wait")
                    with pytest.raises(psycopg.errors.ForeignKeyViolation) as exc:
                        await task
                    assert exc.value.sqlstate == "23503"
                cur = await setup.execute("SELECT archive_ref FROM context_archive")
                assert await cur.fetchall() == ([] if delete_first else [("ref",)])
                cur = await setup.execute("SELECT count(*) FROM context_summary")
                assert (await cur.fetchone())[0] == 0

    run_async(scenario())


@pytest.mark.parametrize("case", ["valid", "missing_adoption", "mismatched_adoption"])
def test_reconcile_preserves_verified_adoption_and_rejects_mismatch(case):
    async def scenario():
        async with asyncio.timeout(20), disposable_db() as (config, _):
            async with await psycopg.AsyncConnection.connect(**config, autocommit=True) as conn:
                await apply_all(conn, 11)
                thread_id = uuid4()
                app_id, operation_id, approval_id = await insert_legacy_history(conn, thread_id)
                await apply_all(conn)
                repo = V7ContextRepository(None)
                async with conn.transaction():
                    lease = await repo.acquire_or_takeover_lease(
                        user_id="u",
                        conversation_id="c",
                        thread_id=thread_id,
                        thread_generation=1,
                        owner_instance_id="owner",
                        duration=timedelta(seconds=30),
                        conn=conn,
                    )
                if case == "valid":
                    async with conn.transaction():
                        await repo.admit_run(
                            user_id="u",
                            conversation_id="c",
                            triplet=lease,
                            run_id="source",
                            task_id="t",
                            conn=conn,
                        )
                    async with conn.transaction():
                        await repo.execute_tx1_prepare_intent(
                            user_id="u",
                            conversation_id="c",
                            triplet=lease,
                            commit_id="adoption",
                            task_id="t",
                            run_id="source",
                            commit_kind="EPOCH_ADOPTION",
                            source_node="supervisor",
                            base_checkpoint_id=None,
                            base_anchor_revision=None,
                            target_anchor_revision=1,
                            base_epoch_id=0,
                            target_epoch_id=0,
                            base_frontier_hash=None,
                            target_frontier_hash="h1",
                            expected_output_channels=[],
                            expected_output_digest="digest",
                            target_hot_message_ids=[],
                            conn=conn,
                        )
                    async with conn.transaction():
                        await repo.execute_tx2_finalize_commit(
                            user_id="u",
                            conversation_id="c",
                            triplet=lease,
                            commit_id="adoption",
                            bound_checkpoint_id="cp1",
                            recomputed_frontier_hash="h1",
                            conn=conn,
                        )
                    await conn.execute(
                        "UPDATE agent_run_outcomes SET execution_status='FAILED', "
                        "task_status='failed', "
                        "ended_at=now() WHERE run_id='source'"
                    )
                else:
                    if case == "mismatched_adoption":
                        await conn.execute(
                            "INSERT INTO context_commit_intent(commit_id,user_id,conversation_id,"
                            "thread_id,"
                            "thread_generation,task_id,run_id,commit_kind,source_node,fencing_token,"
                            "target_anchor_revision,base_epoch_id,target_epoch_id,target_frontier_hash,"
                            "expected_output_channels,expected_output_digest,target_hot_message_ids,"
                            "status) VALUES ('adoption','u','c',%s,1,'t','source','EPOCH_ADOPTION',"
                            "'supervisor',"
                            "1,1,0,0,'h',ARRAY[]::text[],'d',ARRAY[]::text[],'ABORTED')",
                            (thread_id,),
                        )
                    await conn.execute(
                        "INSERT INTO agent_run_outcomes(run_id,user_id,conversation_id,thread_id,"
                        "thread_generation,task_id,execution_mode,task_run_seq,workflow_id,fencing_token,"
                        "execution_status,task_status,context_commit_status,adoption_commit_id,"
                        "adoption_anchor_revision) "
                        "VALUES ('source','u','c',%s,1,'t','NORMAL',1,'t',1,'FAILED','failed',"
                        "'COMMITTED',%s,%s)",
                        (
                            thread_id,
                            "adoption" if case == "mismatched_adoption" else None,
                            1 if case == "mismatched_adoption" else None,
                        ),
                    )

                async def reconcile():
                    async with conn.transaction():
                        return await repo.create_reconcile_run_and_binding(
                            user_id="u",
                            conversation_id="c",
                            triplet=lease,
                            reconcile_run_id="rec",
                            source_run_id="source",
                            task_id="t",
                            operation_id=operation_id,
                            source_approval_id=approval_id,
                            source_application_id=app_id,
                            source_call_id="call",
                            expected_call_digest="d",
                            checkpoint_ns="n",
                            checkpoint_id="cp",
                            conn=conn,
                        )

                if case != "valid":
                    with pytest.raises(CasConflictError):
                        await reconcile()
                    cur = await conn.execute("SELECT count(*) FROM reconcile_run_bindings")
                    assert (await cur.fetchone())[0] == 0
                    cur = await conn.execute(
                        "SELECT count(*) FROM agent_run_outcomes WHERE run_id='rec'"
                    )
                    assert (await cur.fetchone())[0] == 0
                    return
                await reconcile()
                cur = await conn.execute(
                    "SELECT execution_status,context_commit_status,adoption_commit_id,"
                    "adoption_anchor_revision,active_commit_id FROM agent_run_outcomes "
                    "WHERE run_id='rec'"
                )
                assert await cur.fetchone() == ("RUNNING", "COMMITTED", "adoption", 1, None)
                async with conn.transaction():
                    await repo.execute_tx1_prepare_intent(
                        user_id="u",
                        conversation_id="c",
                        triplet=lease,
                        commit_id="completion",
                        task_id="t",
                        run_id="rec",
                        commit_kind="TASK_COMPLETION",
                        source_node="run_finish",
                        base_checkpoint_id="cp1",
                        base_anchor_revision=1,
                        target_anchor_revision=2,
                        base_epoch_id=0,
                        target_epoch_id=0,
                        base_frontier_hash="h1",
                        target_frontier_hash="h2",
                        expected_output_channels=[],
                        expected_output_digest="d",
                        target_hot_message_ids=[],
                        conn=conn,
                    )
                async with conn.transaction():
                    await repo.execute_tx2_finalize_commit(
                        user_id="u",
                        conversation_id="c",
                        triplet=lease,
                        commit_id="completion",
                        bound_checkpoint_id="cp2",
                        recomputed_frontier_hash="h2",
                        terminal_execution_status="COMPLETED",
                        terminal_task_status="completed",
                        conn=conn,
                    )
                cur = await conn.execute(
                    "SELECT execution_status,context_commit_status,adoption_commit_id,"
                    "adoption_anchor_revision,completion_commit_id,completion_anchor_revision "
                    "FROM agent_run_outcomes WHERE run_id='rec'"
                )
                assert await cur.fetchone() == (
                    "COMPLETED",
                    "COMMITTED",
                    "adoption",
                    1,
                    "completion",
                    2,
                )

    run_async(scenario())
