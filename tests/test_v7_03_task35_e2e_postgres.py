"""V7 observability through a disposable PostgreSQL 17.12 application stack."""

import hashlib
import json
import os
from contextlib import asynccontextmanager
from dataclasses import fields
from pathlib import Path
from uuid import uuid4

import httpx
import psycopg
import pytest
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg.rows import dict_row, tuple_row
from psycopg_pool import AsyncConnectionPool
from pydantic import SecretStr
from runtime_support import route
from test_knowledge_graph import Retriever

from app.agents.types import AgentType, TaskType
from app.context.archive_store import ArchiveStore, canonical, digest
from app.context.frontier import compute_history_frontier, group_completed_interactions
from app.context.maintenance import interactions
from app.context.manager import ContextManager
from app.context.models import ContextRevision, SessionIdentity, Summary
from app.context.repository import ContextRepository
from app.context.v7_repository import V7ContextRepository, grant_runtime_least_privileges
from app.core.config import Settings
from app.domain.orders import MockOrderService, OrderRepository
from app.domain.refunds import MockRefundService
from app.graph.builder import build_supervisor_graph
from app.graph.contracts import NewSupervisorOutput
from app.graph.specialists.knowledge.builder import (
    AnswerDraft,
    EvidenceAssessment,
    build_knowledge_graph,
)
from app.graph.specialists.order.builder import build_order_graph
from app.graph.specialists.refund.builder import build_refund_graph
from app.infrastructure.checkpoint import checkpoint_serializer
from app.infrastructure.fenced_checkpoint import FencedPostgresSaver, open_fenced_checkpoint_pool
from app.infrastructure.postgres import (
    EXPECTED_SCHEMA_VERSION,
    DatabaseUnavailableError,
    check_schema_version,
)
from app.infrastructure.sessions import SessionRepository
from app.main import create_app
from app.runtime.agent_runtime import AgentRuntime, RunLimits
from app.runtime.model_gateway import ModelCallLimits, ModelGateway
from app.runtime.models import RunView
from app.services.agent_service import AgentService
from app.tools.executor import ToolExecutor
from app.tools.implementations.knowledge import knowledge_tools
from app.tools.implementations.orders import order_tools
from app.tools.implementations.refunds import refund_node_tools, refund_order_tool
from app.tools.policy import ToolPolicy
from app.tools.registry import ToolRegistry
from app.tools.selector import SelectorOutput, ToolSelector
from app.workflows.approvals import ApprovalService, LocalDemoApprovalActor
from scripts import run_async

EMPTY_FRONTIER = "b2f65600bfe8bc8ab151212cac1ecc60c3fe7f5473edbb8ee2b3ea3318db10db"
ORDER_ID = "ORD-T35-1"
USER = "dev-user"


@asynccontextmanager
async def disposable_database():
    """Use only an explicitly supplied administrative connection and a random database."""
    url = os.environ.get("AGENT_V703_DISPOSABLE_ADMIN_URL")
    if not url:
        pytest.skip("AGENT_V703_DISPOSABLE_ADMIN_URL is not configured")
    config = conninfo_to_dict(url)
    assert config.get("dbname") not in {"agent_demo", "agent_demo_test"}
    config.update(connect_timeout=5, options="-c lock_timeout=5000 -c statement_timeout=10000")
    name = "v703_t35_" + uuid4().hex
    async with await psycopg.AsyncConnection.connect(**config, autocommit=True) as admin:
        await admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        try:
            isolated = {**config, "dbname": name}
            async with await psycopg.AsyncConnection.connect(**isolated, autocommit=True) as conn:
                version = await (await conn.execute("SHOW server_version_num")).fetchone()
                assert int(version[0]) == 170012
                await conn.execute(
                    "CREATE TABLE schema_migrations (version integer PRIMARY KEY, "
                    "checksum text NOT NULL, applied_at timestamptz DEFAULT now())"
                )
                paths = sorted(
                    (Path(__file__).resolve().parents[1] / "migrations").glob("[0-9]*_*.sql")
                )
                assert [
                    int(p.name.split("_", 1)[0])
                    for p in paths
                    if int(p.name.split("_", 1)[0]) <= 12
                ] == list(range(1, 13))
                for path in paths:
                    number = int(path.name.split("_", 1)[0])
                    if number > 12:
                        continue
                    data = path.read_bytes()
                    async with conn.transaction():
                        await conn.execute(data.decode("utf-8"))
                        await conn.execute(
                            "INSERT INTO schema_migrations(version, checksum) VALUES (%s, %s)",
                            (number, hashlib.sha256(data).hexdigest()),
                        )
                await AsyncPostgresSaver(conn).setup()
                await grant_runtime_least_privileges(conn, runtime_role="v703_pg_runtime")
                await conn.execute(
                    "INSERT INTO demo_orders VALUES (%s,%s,42.50,'CNY','paid',false,now())",
                    (ORDER_ID, USER),
                )
            # SET ROLE lets a privileged test login exercise the actual runtime grants
            # without needing a separate role password in the environment.
            runtime = {**isolated, "options": isolated["options"] + " -c role=v703_pg_runtime"}
            yield isolated, runtime
        finally:
            await admin.execute(
                sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name))
            )


def test_pg_t35_schema12_deployment_gate(monkeypatch):
    from app.infrastructure import postgres

    async def scenario():
        async with disposable_database() as (admin, _):
            async with AsyncConnectionPool(open=False, kwargs=admin) as pool:
                assert EXPECTED_SCHEMA_VERSION == 12
                await check_schema_version(pool)
                monkeypatch.setattr(postgres, "EXPECTED_SCHEMA_VERSION", 11)
                with pytest.raises(DatabaseUnavailableError, match="schema version mismatch"):
                    await check_schema_version(pool)

    run_async(scenario())


def test_pg_t35_context_repository_generation_and_maintenance():
    """The same logical keys must be independent after the session is rebuilt."""
    from app.context.models import Archive
    from app.context.v7_repository import GenerationMismatchError
    from app.infrastructure.fenced_checkpoint import FencingContext, fencing_scope
    from app.runtime.model_gateway import UsageReport

    async def scenario():
        async with disposable_database() as (admin, role):
            conversation, thread = "generation-" + uuid4().hex, uuid4()
            identity = SessionIdentity(user_id=USER, conversation_id=conversation)
            async with await psycopg.AsyncConnection.connect(**admin, autocommit=True) as conn:
                await conn.execute(
                    "INSERT INTO sessions(user_id,conversation_id,thread_id) VALUES (%s,%s,%s)",
                    (USER, conversation, thread),
                )
                await conn.execute(
                    "INSERT INTO thread_lifecycle_generations(thread_id,current_generation,"
                    "lifecycle_state) VALUES (%s,1,'ACTIVE')",
                    (thread,),
                )
            async with AsyncConnectionPool(open=False, kwargs=role) as pool:
                repo = ContextRepository(pool)
                archive = Archive(
                    identity=identity,
                    segment_id="seg",
                    archive_ref=identity.archive_ref("seg"),
                    message_ids=("u", "a"),
                    content_hash="hash",
                    source_checkpoint_id="cp",
                    relative_path="test",
                    file_hash=None,
                    status="PREPARING",
                )

                async def publish(generation):
                    assert (await repo.prepare(archive, ("task",))).status == "PREPARING"
                    assert (await repo.ready(archive, "filehash")).status == "READY"
                    assert (await repo.get(identity, archive.archive_ref)).segment_id == "seg"
                    assert len(await repo.candidates(identity, limit=5)) == 1
                    assert await repo.neighbors(identity, archive.archive_ref, 5) == []
                    summary = Summary(
                        identity=identity,
                        summary_id="summary",
                        version=1,
                        text=f"gen-{generation}",
                        archive_refs=(archive.archive_ref,),
                        message_ids=archive.message_ids,
                        parent_summary_id=None,
                        input_hash="input",
                        status="READY",
                    )
                    await repo.save_summary(
                        summary,
                        source_checkpoint_id="cp",
                        policy_version="p",
                        model_version="m",
                        prompt_version="v",
                    )
                    assert (await repo.get_summary(identity, "summary")).text == f"gen-{generation}"
                    assert (
                        await repo.find_summary(
                            identity,
                            input_hash="input",
                            version=1,
                            source_checkpoint_id="cp",
                            policy_version="p",
                            model_version="m",
                            prompt_version="v",
                        )
                    ).text == f"gen-{generation}"
                    revision = ContextRevision(
                        identity=identity,
                        revision=1,
                        base_revision=None,
                        source_checkpoint_id="cp",
                        message_ids=archive.message_ids,
                        content_hash="content",
                        archive_refs=(archive.archive_ref,),
                        summary_id="summary",
                        policy_version="p",
                        model_version="m",
                        prompt_version="v",
                        status="PREPARING",
                    )
                    assert (
                        await repo.publish_revision(revision, archive_hashes=["hash"])
                    ).status == "PUBLISHED"
                    assert (await repo.get_revision(identity, 1)).summary_id == "summary"
                    assert (await repo.candidate_revision(identity, None)).revision == 1
                    assert await repo.validate_revision_base(identity, None, "summary") is None
                    work_id = f"work-{generation}"
                    await repo.register_maintenance(
                        identity,
                        maintenance_id=work_id,
                        source_task_id="task",
                        source_run_id="run",
                        source_checkpoint_id="cp",
                        message_ids=archive.message_ids,
                        content_hash="content",
                        policy_version="p",
                        budget_version="b",
                        max_input_tokens=128,
                        max_output_tokens=32,
                        archive_refs=summary.archive_refs,
                    )
                    claim = await repo.claim_maintenance(work_id)
                    attempt = await repo.reserve_attempt(work_id, claim)
                    await repo.record_attempt(
                        work_id, claim, attempt, UsageReport(3, 2, 5, "known")
                    )
                    assert (await repo.attempts(work_id))[0]["thread_generation"] == generation
                    assert (
                        await repo.finish_maintenance(work_id, claim, summary_id="summary")
                        == "SUCCEEDED"
                    )
                    await repo.mark_revision(identity, 1, "APPLIED", checkpoint_id="applied")
                    return work_id

                first_work = await publish(1)
                stale = FencingContext(thread, 1, 1, user_id=USER, conversation_id=conversation)

                async def assert_stale_operations():
                    operations = (
                        lambda: repo.get(identity, archive.archive_ref),
                        lambda: repo.get_summary(identity, "summary"),
                        lambda: repo.get_revision(identity, 1),
                        lambda: repo.maintenance(first_work),
                        lambda: repo.prepare(archive, ("task",)),
                        lambda: repo.register_maintenance(
                            identity,
                            maintenance_id="stale-work",
                            source_task_id="task",
                            source_run_id="run",
                            source_checkpoint_id="cp",
                            message_ids=archive.message_ids,
                            content_hash="content",
                            policy_version="p",
                            budget_version="b",
                            max_input_tokens=128,
                            max_output_tokens=32,
                            archive_refs=(archive.archive_ref,),
                        ),
                    )
                    with fencing_scope(stale):
                        for operation in operations:
                            with pytest.raises(GenerationMismatchError):
                                await operation()

                async with await psycopg.AsyncConnection.connect(**admin, autocommit=True) as conn:
                    await conn.execute(
                        "UPDATE thread_lifecycle_generations SET lifecycle_state='DELETED' "
                        "WHERE thread_id=%s",
                        (thread,),
                    )
                    await assert_stale_operations()
                    with fencing_scope(FencingContext(thread, 1, 1)):
                        with pytest.raises(GenerationMismatchError):
                            await repo.maintenance(first_work)
                    await conn.execute(
                        "UPDATE thread_lifecycle_generations SET lifecycle_state='ACTIVE',"
                        "current_generation=2 WHERE thread_id=%s",
                        (thread,),
                    )
                assert await repo.get(identity, archive.archive_ref) is None
                assert await repo.get_summary(identity, "summary") is None
                assert await repo.get_revision(identity, 1) is None
                assert await repo.maintenance(first_work) is None
                assert await repo.attempts(first_work) == []
                await assert_stale_operations()
                await publish(2)
                with pytest.raises(ValueError, match="Active session generation unavailable"):
                    await repo.claim_maintenance(first_work)

    run_async(scenario())


class ControlledChat:
    """Provider boundary only: all graph, tool, persistence and HTTP behavior is real."""

    def __init__(self):
        self.calls = []
        self.fail_order = False

    def bind(self, **kwargs):
        return self

    def bind_tools(self, tools):
        return _BoundChat(self, tools=tools)

    def with_structured_output(self, schema, **kwargs):
        return _BoundChat(self, schema=schema)

    async def ainvoke(self, messages):
        self.calls.append((None, tuple(messages)))
        return AIMessage(content="Earlier order queries were completed.")


class _BoundChat:
    def __init__(self, parent, *, schema=None, tools=()):
        self.parent, self.schema, self.tools = parent, schema, tools

    def bind(self, **kwargs):
        return self

    async def ainvoke(self, messages):
        self.parent.calls.append((self.schema, tuple(messages)))
        if self.schema is NewSupervisorOutput:
            text = str(messages[-1].content).lower()
            if "refund" in text:
                task = TaskType.REFUND_APPLY
                entities = {"order_id": ORDER_ID}
            elif "knowledge" in text:
                task = TaskType.KNOWLEDGE_QA
                entities = {}
            else:
                task = TaskType.ORDER_QUERY
                entities = {"query_kind": "get", "order_id": ORDER_ID}
            parsed = NewSupervisorOutput.model_validate(route(task, entities=entities).model_dump())
        elif self.schema in (EvidenceAssessment, AnswerDraft):
            payload = json.loads(messages[-1].content)
            ids = [item["evidence_id"] for item in payload["evidence"]]
            parsed = (
                EvidenceAssessment(status="sufficient", selected_ids=ids, reason="supported")
                if self.schema is EvidenceAssessment
                else AnswerDraft(answer="Approval requires a separate decision.", citations=ids)
            )
        elif self.schema is SelectorOutput:
            candidates = json.loads(messages[-1].content)["candidates"]
            parsed = SelectorOutput(action="use_tools", tool_names=[candidates[0]["name"]])
        else:
            names = [item["function"]["name"] for item in self.tools]
            if "search_knowledge" in names:
                payload = json.loads(messages[-1].content)
                name, args = (
                    "search_knowledge",
                    {"query": payload["question"], "domain": None, "top_k": 3},
                )
            elif any(isinstance(message, ToolMessage) for message in messages):
                return AIMessage(content="Operation completed.")
            elif "get_order" in names:
                if self.parent.fail_order:
                    raise TimeoutError("injected downstream order failure")
                name, args = "get_order", {"order_id": ORDER_ID}
            else:
                assert "refund_order" in names
                name, args = "refund_order", {"order_id": ORDER_ID}
            return AIMessage(
                content="", tool_calls=[{"id": str(uuid4()), "name": name, "args": args}]
            )
        return {"raw": AIMessage(content="structured"), "parsed": parsed, "parsing_error": None}


class ObservedGateway(ModelGateway):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.observations = []

    async def _build_input(self, messages, *, context, **kwargs):
        assembled, view = await super()._build_input(messages, context=context, **kwargs)
        if not context.prevalidated_summary:
            self.observations.append(
                (context.run_id, context.agent_type, dict(view), tuple(assembled))
            )
        return assembled, view


@asynccontextmanager
async def application_stack(admin_config, runtime_config, archive_path, *, owner, window=8192):
    """Wire the production graphs to a least-privilege disposable database."""
    dsn = make_conninfo(**runtime_config)
    settings = Settings(
        _env_file=None,
        app_env="test",
        model_name="controlled",
        database_url=SecretStr(dsn),
        context_model_window_tokens=window,
        context_model_output_tokens=128,
        context_summary_output_tokens=32,
        context_archive_read_tokens=window - 128,
        context_archive_retain_interactions=0,
    )
    saver_pool = await open_fenced_checkpoint_pool(settings, max_size=8)
    tuple_config = {**runtime_config, "row_factory": tuple_row, "prepare_threshold": 0}
    dict_config = {**runtime_config, "row_factory": dict_row, "prepare_threshold": 0}
    async with (
        AsyncConnectionPool(open=False, max_size=8, kwargs=tuple_config) as business_pool,
        AsyncConnectionPool(open=False, max_size=8, kwargs=dict_config) as v7_pool,
    ):
        model = ControlledChat()
        gateway = ObservedGateway(
            model, ModelCallLimits(12, 3, 0), context_window=window, output_reserve=128
        )
        orders = MockOrderService(OrderRepository(business_pool))
        refunds, approvals = MockRefundService(v7_pool), ApprovalService(v7_pool)
        retriever = Retriever()
        registry = ToolRegistry()
        for definition in (
            *order_tools(orders, timeout_seconds=1, max_retries=0),
            *refund_node_tools(refunds, approvals, timeout_seconds=1),
            refund_order_tool(refunds, timeout_seconds=1),
            *knowledge_tools(retriever),
        ):
            registry.register(definition)
        registry.freeze()
        executor = ToolExecutor(registry, ToolPolicy(), approval_service=approvals)
        selector = ToolSelector(registry, gateway)
        graph = build_supervisor_graph(
            gateway=gateway,
            checkpointer=FencedPostgresSaver(saver_pool, serde=checkpoint_serializer()),
            specialists={
                AgentType.ORDER: build_order_graph(
                    gateway=gateway, registry=registry, executor=executor, selector=selector
                ),
                AgentType.KNOWLEDGE: build_knowledge_graph(
                    gateway=gateway,
                    registry=registry,
                    executor=executor,
                    selector=selector,
                    profile=retriever.profile,
                ),
                AgentType.REFUND: build_refund_graph(
                    gateway=gateway,
                    registry=registry,
                    executor=executor,
                    selector=selector,
                    approval_service=approvals,
                    refund_service=refunds,
                ),
            },
        )
        manager = ContextManager(ContextRepository(business_pool), ArchiveStore(archive_path))
        runtime = AgentRuntime(
            graph,
            run_limits=RunLimits(60, 12),
            v7_repository=V7ContextRepository(v7_pool),
            owner_instance_id=owner,
            approval_service=approvals,
            refund_service=refunds,
            scope_resolver=lambda _: frozenset(
                {"orders:read", "refunds:request", "knowledge:read"}
            ),
            context_manager=manager,
            context_settings=settings,
            context_gateway=gateway,
        )
        # Prevent unrelated task-after summarization; online compaction remains enabled.
        runtime._maintenance.schedule = lambda *args: None
        app = create_app(settings)
        app.state.settings = settings
        app.state.agent_runtime = runtime
        app.state.agent_service = AgentService(runtime, SessionRepository(business_pool))
        app.state.approval_service = approvals
        app.state.approval_actor_provider = LocalDemoApprovalActor()
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 1234))
        try:
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                yield runtime, gateway, model, manager, v7_pool, client
        finally:
            await runtime.shutdown()
            await saver_pool.close()


async def chat(client, runtime, conversation, text, *, new_task=False):
    response = await client.post(
        "/agent/chat",
        json={
            "user_id": USER,
            "conversation_id": conversation,
            "message": text,
            "input_mode": "new_task" if new_task else "auto",
        },
    )
    assert response.status_code == 200, response.text
    record = next(reversed(runtime._records.values()))
    await record.task
    status = await client.post(
        f"/agent/runs/{record.context.run_id}/status",
        json={"user_id": USER, "conversation_id": conversation},
    )
    assert status.status_code == 200, status.text
    assert len(fields(RunView)) == 13 and len(status.json()) == 13
    return record, status.json(), response.text


def observation(gateway, run_id, *, node=None, agent=None):
    matches = [
        entry
        for entry in gateway.observations
        if entry[0] == run_id
        and (node is None or entry[2].get("node_id") == node)
        and (agent is None or entry[1] == agent)
    ]
    assert matches, (run_id, node, agent)
    return matches[0][2], matches[0][3]


async def publish_revision(runtime, manager, conversation, thread):
    """Archive the actual completed public interactions and publish revision 1."""
    snapshot = await runtime._graph.aget_state({"configurable": {"thread_id": thread}})
    source = snapshot.config["configurable"]["checkpoint_id"]
    parts = interactions(snapshot.values)
    assert parts and all(part.task_status == "COMPLETED" for part in parts)
    identity = SessionIdentity(user_id=USER, conversation_id=conversation)
    archive = await manager.publish(
        identity, source, parts, retain_recent=0, max_messages=24, session_status="COMPLETED"
    )
    messages = tuple(message for part in parts for message in part.messages)
    summary = Summary(
        identity=identity,
        summary_id="t35-summary-1",
        version=1,
        text="Earlier order and knowledge tasks completed.",
        archive_refs=(archive.archive_ref,),
        message_ids=tuple(message.message_id for message in messages),
        parent_summary_id=None,
        input_hash="t35-input",
        status="READY",
    )
    await manager.repository.save_summary(
        summary,
        source_checkpoint_id=source,
        policy_version="p",
        model_version="m",
        prompt_version="v",
    )
    revision = ContextRevision(
        identity=identity,
        revision=1,
        base_revision=None,
        source_checkpoint_id=source,
        message_ids=summary.message_ids,
        content_hash=digest(canonical([m.model_dump() for m in messages])),
        archive_refs=summary.archive_refs,
        summary_id=summary.summary_id,
        policy_version="p",
        model_version="m",
        prompt_version="v",
        status="PREPARING",
    )
    assert (await manager.publish_revision(revision, max_bytes=1048576)).status == "PUBLISHED"
    return summary


async def db_row(pool, query, params=()):
    async with pool.connection() as conn:
        return await (await conn.execute(query, params)).fetchone()


def assert_fingerprints(view):
    for key in ("static_prefix_hash", "static_binding_hash", "user_context_hash", "input_hash"):
        assert isinstance(view[key], str) and len(view[key]) == 64


def assert_summary_message(messages, summary_id):
    match = [m for m in messages if m.id == "summary:" + summary_id]
    assert len(match) == 1 and type(match[0]) is HumanMessage
    value = json.loads(match[0].content)
    assert value["type"] == "untrusted_epoch_summary" and value["epoch_id"] == 1
    assert value["summary_id"] == summary_id
    assert not any(isinstance(m, SystemMessage) and m.id == match[0].id for m in messages)


def test_pg_t35_schema12_deployment_gate_and_full_3_specialists_e2e(tmp_path):
    async def scenario():
        async with disposable_database() as (admin, role):
            async with application_stack(admin, role, tmp_path, owner="t35-all") as stack:
                runtime, gateway, _, manager, pool, client = stack
                async with AsyncConnectionPool(open=False, kwargs=admin) as schema_pool:
                    assert EXPECTED_SCHEMA_VERSION == 12
                    await check_schema_version(schema_pool)
                conversation = "t35-full-" + uuid4().hex
                first, result1, _ = await chat(client, runtime, conversation, "order one")
                assert result1["run_status"] == "completed" and ORDER_ID in result1["final_answer"]
                v1, _ = observation(gateway, first.context.run_id, node="supervisor.route")
                assert (
                    v1["context_epoch"],
                    v1["adoption_status"],
                    v1["history_frontier_hash"],
                ) == (0, "none", EMPTY_FRONTIER)
                assert not v1["has_epoch_summary"] and v1["history_interaction_count"] == 0
                assert_fingerprints(v1)

                second, result2, public2 = await chat(
                    client, runtime, conversation, "knowledge approval policy"
                )
                assert result2["run_status"] == "completed" and result2["sources"]
                v2, _ = observation(gateway, second.context.run_id, node="supervisor.route")
                assert v1["static_prefix_hash"] == v2["static_prefix_hash"]
                assert v1["static_binding_hash"] == v2["static_binding_hash"]
                assert v1["history_frontier_hash"] != v2["history_frontier_hash"]
                assert v1["input_hash"] != v2["input_hash"] and v2["history_interaction_count"] == 1
                select, _ = observation(
                    gateway, second.context.run_id, node="knowledge.select_tool"
                )
                assess, assess_messages = observation(
                    gateway, second.context.run_id, node="knowledge.assess_evidence"
                )
                draft, _ = observation(
                    gateway, second.context.run_id, node="knowledge.draft_answer"
                )
                assert select["history_scope"] == "none" and select["history_frontier_hash"] is None
                assert (
                    len(
                        {
                            v2["static_prefix_hash"],
                            assess["static_prefix_hash"],
                            draft["static_prefix_hash"],
                        }
                    )
                    == 3
                )
                for view in (assess, draft):
                    assert view["history_frontier_hash"] == v2["history_frontier_hash"]
                    assert_fingerprints(view)
                evidence = json.loads(assess_messages[-1].content)["evidence"][0]["content"]
                all_views = [
                    entry[2] for entry in gateway.observations if entry[0] == second.context.run_id
                ]
                assert evidence not in public2 and evidence not in json.dumps(all_views)

                thread = first.context.thread_id
                summary = await publish_revision(runtime, manager, conversation, thread)
                third, result3, _ = await chat(client, runtime, conversation, "order followup")
                assert result3["run_status"] == "completed"
                planned, rendered = observation(
                    gateway, third.context.run_id, node="supervisor.route"
                )
                adopted, _ = observation(gateway, third.context.run_id, agent=AgentType.ORDER)
                assert (
                    planned["adoption_status"],
                    planned["context_epoch"],
                    planned["context_ref"],
                ) == ("planned", 1, {"revision": 1, "summary_id": summary.summary_id})
                assert planned["has_epoch_summary"] and planned["history_interaction_count"] == 0
                assert planned["history_frontier_hash"] != v2["history_frontier_hash"]
                assert (adopted["adoption_status"], adopted["context_epoch"]) == ("adopted", 1)
                assert_summary_message(rendered, summary.summary_id)
                intent = await db_row(
                    pool,
                    "SELECT status FROM context_commit_intent WHERE run_id=%s "
                    "AND commit_kind='EPOCH_ADOPTION'",
                    (third.context.run_id,),
                )
                assert intent["status"] == "FINALIZED"

                fourth, paused, _ = await chat(
                    client, runtime, conversation, f"refund order {ORDER_ID}"
                )
                assert paused["run_status"] == "waiting_approval"
                approval = await db_row(
                    pool,
                    "SELECT a.approval_id,a.subject_digest FROM approvals a JOIN refund_requests r "
                    "ON a.application_id=r.application_id WHERE r.thread_id=%s",
                    (thread,),
                )
                path = f"/admin/approvals/{approval['approval_id']}"
                decision = await client.post(
                    path + "/decision",
                    json={"decision": "APPROVED", "subject_digest": approval["subject_digest"]},
                )
                assert decision.status_code == 200, decision.text
                resumed = await client.post(path + "/resume", json={})
                assert resumed.status_code == 202, resumed.text
                run_id = resumed.json()["run_id"]
                await runtime._records[run_id].task
                final = await client.post(
                    f"/agent/runs/{run_id}/status",
                    json={"user_id": USER, "conversation_id": conversation},
                )
                assert final.status_code == 200 and final.json()["run_status"] == "completed"
                row = await db_row(
                    pool,
                    "SELECT count(*) AS n FROM refund_requests "
                    "WHERE order_id=%s AND status='SUCCEEDED'",
                    (ORDER_ID,),
                )
                assert row["n"] == 1 and fourth.context.thread_id == thread

    run_async(scenario())


async def checkpoint_frontier(runtime, thread, *, summary=None):
    snapshot = await runtime._graph.aget_state({"configurable": {"thread_id": thread}})
    values = snapshot.values
    groups = group_completed_interactions(values["messages"], values["public_message_metadata"])
    return compute_history_frontier(
        groups,
        epoch_id=1 if summary else 0,
        summary_id=summary.summary_id if summary else None,
        summary_text=summary.text if summary else None,
    ).frontier_hash


def test_pg_t35_multi_turn_append_only_and_cross_task_epoch_inheritance(tmp_path):
    async def scenario():
        async with disposable_database() as (admin, role):
            async with (
                application_stack(admin, role, tmp_path, owner="t35-a") as a,
                application_stack(admin, role, tmp_path, owner="t35-b") as b,
            ):
                runtime_a, gateway_a, _, manager, _, client_a = a
                runtime_b, gateway_b, _, _, _, client_b = b
                conversation = "t35-epochs-" + uuid4().hex
                views = []
                expected = EMPTY_FRONTIER
                for index in range(3):
                    record, result, _ = await chat(
                        client_a, runtime_a, conversation, f"order turn {index}"
                    )
                    assert result["run_status"] == "completed"
                    view, _ = observation(gateway_a, record.context.run_id, node="supervisor.route")
                    assert view["history_frontier_hash"] == expected
                    assert view["history_interaction_count"] == index
                    views.append(view)
                    expected = await checkpoint_frontier(runtime_a, record.context.thread_id)
                assert len({v["history_frontier_hash"] for v in views}) == 3
                assert len({v["static_prefix_hash"] for v in views}) == 1
                assert len({v["static_binding_hash"] for v in views}) == 1
                thread = record.context.thread_id
                summary = await publish_revision(runtime_a, manager, conversation, thread)
                expected = compute_history_frontier(
                    [], epoch_id=1, summary_id=summary.summary_id, summary_text=summary.text
                ).frontier_hash
                for index, (runtime, gateway, client) in enumerate(
                    (
                        (runtime_a, gateway_a, client_a),
                        (runtime_b, gateway_b, client_b),
                        (runtime_b, gateway_b, client_b),
                    )
                ):
                    record, result, _ = await chat(
                        client, runtime, conversation, f"order epoch one {index}"
                    )
                    assert result["run_status"] == "completed"
                    view, messages = observation(
                        gateway, record.context.run_id, node="supervisor.route"
                    )
                    assert view["context_epoch"] == 1
                    assert view["context_ref"] == {"revision": 1, "summary_id": summary.summary_id}
                    assert view["adoption_status"] == ("planned" if index == 0 else "adopted")
                    assert view["has_epoch_summary"] and view["history_interaction_count"] == index
                    assert view["context_boundary"]["history_interaction_count"] == index
                    assert view["history_frontier_hash"] == expected
                    assert_summary_message(messages, summary.summary_id)
                    for private in (summary.text, f"order epoch one {index}"):
                        assert private not in json.dumps(view)
                    expected = await checkpoint_frontier(runtime, thread, summary=summary)

    run_async(scenario())


def test_pg_t35_override_compaction_observability_and_isolation(tmp_path):
    from langchain_core.messages.utils import count_tokens_approximately

    from app.context.builder import ContextBuilder
    from app.context.profiles import TrustedContext

    async def scenario():
        async with disposable_database() as (admin, role):
            async with application_stack(admin, role, tmp_path, owner="t35-override") as stack:
                runtime, gateway, model, _, pool, client = stack
                conversation = "t35-override-" + uuid4().hex
                for index in range(2):
                    record, result, _ = await chat(
                        client, runtime, conversation, f"order prior {index} " + "x" * 800
                    )
                    assert result["run_status"] == "completed"
                thread = record.context.thread_id
                canonical_before = await checkpoint_frontier(runtime, thread)
                profile = gateway.resolve_prompt_profile("supervisor.route")
                mandatory = [
                    SystemMessage(content=profile.system_prompt),
                    HumanMessage(content="order fail"),
                ]
                base = ContextBuilder(
                    token_counter=count_tokens_approximately, count_method="estimate"
                ).build(
                    mandatory=mandatory,
                    history=(),
                    schema=NewSupervisorOutput,
                    window_tokens=8192,
                    output_tokens=128,
                    trusted_context=TrustedContext(user_id=USER),
                )
                gateway._context_window = base.input_tokens + 128 + 100
                model.fail_order = True
                failed, failed_view, _ = await chat(client, runtime, conversation, "order fail")
                assert failed_view["run_status"] == "failed"
                override_view, rendered = observation(
                    gateway, failed.context.run_id, node="supervisor.route"
                )
                assert override_view["adoption_status"] == "override_active"
                assert override_view["active_override_id"] and override_view["has_epoch_summary"]
                assert_summary_message(rendered, override_view["epoch_summary_id"])
                row = await db_row(
                    pool,
                    "SELECT status FROM context_run_override WHERE override_id=%s",
                    (override_view["active_override_id"],),
                )
                assert row["status"] == "DISCARDED"

                gateway._context_window = 8192
                model.fail_order = False
                after, status, _ = await chat(
                    client, runtime, conversation, "order after failure", new_task=True
                )
                assert status["run_status"] == "completed"
                view, _ = observation(gateway, after.context.run_id, node="supervisor.route")
                assert (
                    view["context_epoch"],
                    view["adoption_status"],
                    view["active_override_id"],
                ) == (0, "none", None)
                assert (
                    not view["has_epoch_summary"]
                    and view["history_frontier_hash"] == canonical_before
                )

    run_async(scenario())
