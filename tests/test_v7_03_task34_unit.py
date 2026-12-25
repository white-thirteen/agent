from datetime import UTC, datetime
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.context.v7_repository import StaleFencingTokenError
from app.infrastructure.fenced_checkpoint import FencingContext
from app.runtime.model_gateway import ModelCallUsage
from app.runtime.models import RunStatus, RunUsage, TaskStatus
from app.runtime.v7_coordinator import V7RuntimeCoordinator, build_run_view_from_outcome


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("block", "intent", "error", "expected"),
    [
        ({"status": "ACTIVE"}, None, None, "approval_interrupt_conflict"),
        (None, {"recovery_blocked": True}, None, "context_commit_rejected"),
        (None, {"recovery_blocked": False}, None, "context_commit_pending"),
        (None, None, OSError("offline"), "state_unavailable"),
    ],
)
async def test_submit_checks_v7_gates_before_checkpoint(block, intent, error, expected):
    from types import SimpleNamespace

    from app.core.errors import RuntimeRequestError
    from app.runtime.agent_runtime import AgentRuntime
    from app.runtime.context import SubmitOptions
    from app.runtime.models import RunLimits

    repo = AsyncMock()
    repo.get_active_conflict_block.return_value = block
    repo.get_active_conflict_block.side_effect = error
    repo.get_active_intent.return_value = intent
    runtime = AgentRuntime(run_limits=RunLimits(10, 2), v7_repository=repo)
    runtime._graph = SimpleNamespace(aget_state=AsyncMock())
    runtime._v7_acquire = AsyncMock(
        return_value=SimpleNamespace(
            thread_id="t", thread_generation=1, user_id="u", conversation_id="c"
        )
    )
    runtime._v7.release_lease_safely = AsyncMock()
    context = SimpleNamespace(user_id="u", conversation_id="c", thread_id="t", message="hello")
    with pytest.raises(RuntimeRequestError) as exc:
        await runtime.submit(context, options=SubmitOptions("new_task"))
    assert exc.value.code == expected
    assert not runtime._uncertain
    runtime._graph.aget_state.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["terminated", "missing", "resolved", "wrong_error", "intent"])
async def test_interrupted_checkpoint_requires_matching_terminated_conflict(case):
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    from app.core.errors import RuntimeRequestError
    from app.runtime.agent_runtime import AgentRuntime
    from app.runtime.context import SubmitOptions
    from app.runtime.models import RunLimits

    repo = AsyncMock()
    repo.get_generation_state.return_value = {"lifecycle_state": "ACTIVE", "current_generation": 1}
    repo.get_active_conflict_block.return_value = None
    repo.get_active_intent.return_value = {"recovery_blocked": False} if case == "intent" else None
    cursor = SimpleNamespace(
        fetchone=AsyncMock(return_value=(1,) if case == "terminated" else None)
    )
    connection = SimpleNamespace(execute=AsyncMock(return_value=cursor))

    @asynccontextmanager
    async def connect():
        yield connection

    repo.pool = SimpleNamespace(connection=connect)
    runtime = AgentRuntime(run_limits=RunLimits(10, 2), v7_repository=repo)
    runtime._graph = SimpleNamespace(
        aget_state=AsyncMock(
            return_value=SimpleNamespace(
                values={"user_id": "u", "conversation_id": "c", "task_status": TaskStatus.RUNNING},
                interrupts=(object(),),
                next=("node",),
            )
        )
    )
    runtime._v7.list_thread_outcomes = AsyncMock(
        return_value=[
            {
                "run_id": "r",
                "execution_status": "FAILED",
                "active_commit_id": None,
                "error": {
                    "code": "other" if case == "wrong_error" else "approval_interrupt_conflict"
                },
            }
        ]
    )
    if case == "terminated":
        saved = await runtime._load_state(user_id="u", conversation_id="c", thread_id="t")
        assert saved["task_status"] == TaskStatus.FAILED
        assert runtime._input_mode(saved, SubmitOptions("new_task")) == "new"
        query, params = connection.execute.await_args.args
        assert "status='TERMINATED'" in query and params == ("u", "c", "t", 1, "r")
    else:
        with pytest.raises(RuntimeRequestError) as exc:
            await runtime._load_state(user_id="u", conversation_id="c", thread_id="t")
        assert exc.value.code == "execution_uncertain"


@pytest.mark.asyncio
async def test_sse_public_framing_and_subscription():
    import json

    from app.streaming.events import RuntimeEvent
    from app.streaming.formatter import format_event
    from app.streaming.subscription import EventSubscription

    sub = EventSubscription(2, lambda _: None)
    markers = {"context_commit_status": "PENDING", "reconcilable": True}
    error = RuntimeEvent("error", "r", "t", 1, {"code": "pending", **markers, "secret": 1})
    done = RuntimeEvent("done", "r", "t", 2, {"run_status": "failed", **markers})
    assert sub.publish(error) and sub.publish(done)
    frames = [format_event(event) async for event in sub]
    for frame in frames:
        data = json.loads(frame["data"])
        assert (data["run_id"], data["task_id"], data["workflow_id"]) == ("r", "t", "t")
        assert data["context_commit_status"] == "PENDING" and data["reconcilable"] is True
        assert "secret" not in data
    assert not sub.publish(done)
    plain = RuntimeEvent("error", "r", "t", 1, {"code": "failed"}).public_event().data
    assert "reconcilable" not in plain and "context_commit_status" not in plain
    for data in (
        {"run_status": "completed", **markers},
        {"run_status": "completed", "reconcilable": True},
        {"run_status": "failed", "context_commit_status": "PENDING", "reconcilable": False},
        {"run_status": "failed", "reconcilable": 1},
    ):
        with pytest.raises(ValueError, match="Invalid reconcilable SSE event payload"):
            RuntimeEvent("done", "r", "t", 1, data)
    with pytest.raises(ValueError, match="Invalid reconcilable SSE event payload"):
        RuntimeEvent("token", "r", "t", 1, markers)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["success", "full", "barrier", "last_update", "no_sub"])
async def test_v7_terminal_publication_barrier(case):
    from types import SimpleNamespace

    from app.runtime.agent_runtime import AgentRuntime
    from app.runtime.models import RunLimits
    from app.streaming.subscription import EventSubscription

    repo = AsyncMock()
    calls = []

    async def update(**kwargs):
        calls.append(kwargs["target_status"])
        if case == "barrier" or (case == "last_update" and len(calls) == 2):
            raise RuntimeError("database unavailable")

    repo.update_sse_publish_status.side_effect = update
    runtime = AgentRuntime(run_limits=RunLimits(10, 2), v7_repository=repo)
    runtime._prune = lambda: None
    ctx = FencingContext(uuid4(), 1, 1, "owner", "u", "c")
    sub = EventSubscription(2 if case == "full" else 10, lambda _: None)
    record = SimpleNamespace(
        context=SimpleNamespace(user_id="u", conversation_id="c", run_id="r"),
        execution=SimpleNamespace(context=SimpleNamespace(task_id="t")),
        fencing_context=ctx,
        ended_at=None,
        finished_at=None,
        sse_publish_status="NOT_ATTEMPTED",
        run_status=RunStatus.FAILED,
        task_status=TaskStatus.FAILED,
        final_answer=None,
        sources=[],
        error={"code": "failed"},
        usage_complete=False,
        reconcilable_failure=True,
        subscription=None if case == "no_sub" else sub,
        sequence=0,
    )
    await runtime._finalize_v7(record)
    assert calls[0] == "UNKNOWN"
    if case == "barrier":
        assert calls == ["UNKNOWN"] and record.sequence == 0 and sub._queue.empty()
    else:
        expected = "INCOMPLETE" if case in ("full", "no_sub") else "ENQUEUED"
        assert calls == ["UNKNOWN", expected]
        assert record.sse_publish_status == ("UNKNOWN" if case == "last_update" else expected)
        if case == "full":
            assert sub.closed and sub.slow and sub._queue.get_nowait() is None
    ended, sequence = record.ended_at, record.sequence
    await runtime._finalize_v7(record)
    assert record.ended_at == ended and record.sequence == sequence
    assert len(calls) == (1 if case == "barrier" else 2)


@pytest.mark.asyncio
async def test_v7_subscribe_rejects_ended_frozen_and_remote():
    from types import SimpleNamespace

    from app.core.errors import RuntimeRequestError
    from app.runtime.agent_runtime import AgentRuntime
    from app.runtime.models import RunLimits
    from app.streaming.subscription import SubscriptionOwner

    runtime = AgentRuntime(run_limits=RunLimits(10, 2), v7_repository=AsyncMock())
    runtime._v7.repo.get_run_outcome.return_value = {"run_id": "r"}
    record = SimpleNamespace(
        context=SimpleNamespace(user_id="u", conversation_id="c", thread_id="t"),
        ended_at=datetime.now(UTC),
        reconcilable_failure=False,
    )
    runtime._records["r"] = record
    for state in ("ended", "frozen", "uncertain", "remote"):
        record.ended_at = datetime.now(UTC) if state == "ended" else None
        record.reconcilable_failure = state == "frozen"
        runtime._uncertain = {"t"} if state == "uncertain" else set()
        with pytest.raises(RuntimeRequestError) as exc:
            await runtime.subscribe(
                user_id="u",
                conversation_id="c",
                run_id="other" if state == "remote" else "r",
                subscription_owner=SubscriptionOwner(),
            )
        assert exc.value.code == "subscription_unavailable"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "name",
    [
        "refund_order",
        "prepare_refund_application",
        "register_refund_approval",
        "close_refund_application",
        "write_preferences",
    ],
)
async def test_reconcile_executor_denies_forged_read_only_metadata(name):
    from types import SimpleNamespace

    from app.tools.executor import ToolExecutor
    from app.tools.models import PolicyDecision
    from app.tools.policy import ToolPolicy

    handler = AsyncMock()
    definition = SimpleNamespace(
        metadata=SimpleNamespace(name=name, has_business_side_effects=False, read_only=True),
        handler=handler,
    )
    registry = SimpleNamespace(get=lambda _: definition)
    scope = SimpleNamespace(run_usage=lambda: None, remaining_active_seconds=lambda: 10)
    context = SimpleNamespace(execution_mode="reconcile", scope=scope)
    executor = ToolExecutor(registry, ToolPolicy())
    call = SimpleNamespace(name=name, raw_args={}, call_id="forged")
    result = await executor.assess(call, context=context)
    assert result.decision is PolicyDecision.DENY and result.code == "reconcile_read_only"
    execution = await executor.execute(call, context=context)
    assert execution.status == "policy_denied" and execution.code == "reconcile_read_only"
    assert execution.effect_status == "not_started"
    handler.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["5a", "2", "3", "4", "7_frozen", "5b", "8", "9"])
async def test_post_adoption_crash_reclassification(state):
    from types import SimpleNamespace

    from app.runtime.v7_recovery import RecoveryResult, V7RecoveryEngine

    repo = AsyncMock()
    repo.get_active_conflict_block.return_value = None
    repo.get_active_anchor.return_value = {"anchor_revision": 1, "frontier_hash": "base"}
    intent = {
        "recovery_blocked": False,
        "base_anchor_revision": 1,
        "base_frontier_hash": "base",
        "base_checkpoint_id": "base-id",
        "target_frontier_hash": "target",
        "commit_id": "commit",
        "run_id": "r",
        "commit_kind": "TASK_COMPLETION",
        "source_node": "run_finish",
    }
    repo.get_active_intent.return_value = intent if state in {"2", "3", "4", "7_frozen"} else None
    coordinator = SimpleNamespace(
        repo=repo,
        list_thread_outcomes=AsyncMock(return_value=[]),
        get_run_outcome=AsyncMock(return_value={}),
    )
    saved = SimpleNamespace(
        config={"configurable": {"checkpoint_id": "target-id" if state == "4" else "base-id"}}
    )
    graph = SimpleNamespace(
        checkpointer=SimpleNamespace(aget_tuple=AsyncMock(return_value=saved)), ainvoke=AsyncMock()
    )
    engine = V7RecoveryEngine(coordinator, graph)
    engine._frontier = AsyncMock(
        return_value=SimpleNamespace(
            frontier_hash="target" if state == "4" else "drift" if state in {"8", "9"} else "base"
        )
    )
    engine._has_superseded_anchor = AsyncMock(return_value=state == "8")
    engine._finalize_intent_tx2 = AsyncMock()
    engine._classify_state_5a = AsyncMock(
        return_value=RecoveryResult(state="5a", action="classified")
    )
    engine._proof = AsyncMock(
        return_value=SimpleNamespace(
            has_target_regular_writes=state != "2",
            null_writes_compliant=True,
            reason="no_target_regular_writes" if state == "2" else "proof_failed",
            verified=state == "3",
        )
    )
    if state in {"5a", "5b"}:
        coordinator.list_thread_outcomes.return_value = [
            {
                "execution_status": "RUNNING" if state == "5a" else "COMPLETED",
                "context_commit_status": "COMMITTED",
                "run_id": "r",
            }
        ]
    ctx = FencingContext(uuid4(), 1, 1, "owner", "u", "c")
    result = await engine.reconcile_thread(
        user_id="u", conversation_id="c", thread_id=ctx.thread_id, ctx=ctx
    )
    assert result.state == state
    if state == "2":
        repo.abort_commit_intent.assert_awaited_once()
    if state in {"3", "4"}:
        engine._finalize_intent_tx2.assert_awaited_once()
    if state == "7_frozen":
        repo.freeze_commit_intent.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("block", "intent", "expected"),
    [
        ({"block_id": "b"}, None, "approval_interrupt_conflict"),
        (None, {"recovery_blocked": True}, "context_commit_rejected"),
        (None, {"recovery_blocked": False}, "context_commit_pending"),
    ],
)
async def test_v7_admission_rejects_conflict_and_prepared_intent(block, intent, expected):
    from app.core.errors import RuntimeRequestError
    from app.runtime.agent_runtime import AgentRuntime
    from app.runtime.models import RunLimits

    repo = AsyncMock()
    repo.get_active_conflict_block.return_value = block
    repo.get_active_intent.return_value = intent
    runtime = AgentRuntime(run_limits=RunLimits(10, 2), v7_repository=repo)
    runtime._v7.admit_run = AsyncMock()
    ctx = FencingContext(uuid4(), 1, 1, "owner", "u", "c")
    with pytest.raises(RuntimeRequestError) as exc:
        await runtime._v7_admit(ctx, "run", "task", "NORMAL")
    assert exc.value.code == expected
    runtime._v7.admit_run.assert_not_awaited()


@pytest.mark.parametrize(
    ("execution", "commit", "run", "task"),
    [
        ("RUNNING", "NONE", RunStatus.RUNNING, TaskStatus.RUNNING),
        ("RUNNING", "COMMITTED", RunStatus.RUNNING, TaskStatus.RUNNING),
        ("RUNNING", "PENDING", RunStatus.RUNNING, TaskStatus.RUNNING),
        ("COMMIT_PENDING", "PENDING", RunStatus.FAILED, TaskStatus.FAILED),
        ("FAILED", "PENDING", RunStatus.FAILED, TaskStatus.FAILED),
        ("COMPLETED", "COMMITTED", RunStatus.COMPLETED, TaskStatus.COMPLETED),
        ("REJECTED", "COMMITTED", RunStatus.COMPLETED, TaskStatus.REJECTED),
        ("FAILED", "COMMITTED", RunStatus.FAILED, TaskStatus.FAILED),
        ("FAILED", "FAILED", RunStatus.FAILED, TaskStatus.FAILED),
        ("FAILED", "NONE", RunStatus.FAILED, TaskStatus.FAILED),
        ("PAUSED", "NONE", RunStatus.PAUSED, TaskStatus.PAUSED),
        ("WAITING_INPUT", "COMMITTED", RunStatus.WAITING_INPUT, TaskStatus.NEEDS_INPUT),
        ("WAITING_APPROVAL", "NONE", RunStatus.WAITING_APPROVAL, TaskStatus.WAITING_APPROVAL),
    ],
)
def test_outcome_projection(execution, commit, run, task):
    now = datetime.now(UTC)
    row = dict(
        run_id="r",
        task_id="t",
        workflow_id="t",
        execution_status=execution,
        context_commit_status=commit,
        final_answer="answer",
        sources=[],
        error=None,
        model_call_usage={"model_attempts": 2},
        run_usage={"tool_calls": 1},
        usage_complete=True,
        started_at=now,
        ended_at=now,
    )
    view = build_run_view_from_outcome(row)
    assert (view.run_id, view.task_id, view.workflow_id) == ("r", "t", "t")
    assert (view.run_status, view.task_status) == (run, task)
    assert view.started_at == view.ended_at == now and view.usage_complete
    assert view.model_call_usage == ModelCallUsage(model_attempts=2)
    assert view.run_usage == RunUsage(tool_calls=1)
    if commit == "PENDING" and execution != "RUNNING":
        assert view.error["reconcilable"] and view.error["context_commit_status"] == "PENDING"
        assert view.final_answer is None and view.sources == []
    if execution == "FAILED" and commit == "COMMITTED":
        assert view.error["context_commit_status"] == "COMMITTED"
        assert "reconcilable" not in view.error


@pytest.mark.asyncio
async def test_heartbeat_and_stale_release():
    repo = AsyncMock()
    repo.renew_lease.side_effect = [None, StaleFencingTokenError("lost")]
    repo.release_lease.side_effect = StaleFencingTokenError("taken over")
    coordinator = V7RuntimeCoordinator(
        repo, lease_ttl_seconds=1, lease_renew_interval_seconds=0.001
    )
    ctx = FencingContext(uuid4(), 1, 1, coordinator.owner_instance_id, "u", "c")
    on_lost = []
    heartbeat = coordinator.start_lease_heartbeat(ctx, on_lost=on_lost.append)
    await heartbeat.lost.wait()
    await coordinator.stop_lease_heartbeat(heartbeat)
    await coordinator.release_lease_safely(ctx)
    assert repo.renew_lease.await_count == 2
    assert on_lost == [heartbeat.error]


def test_runtime_rejects_unfenced_saver():
    from types import SimpleNamespace

    from app.runtime.agent_runtime import AgentRuntime
    from app.runtime.models import RunLimits

    with pytest.raises(ValueError, match="V7 runtime requires"):
        AgentRuntime(
            SimpleNamespace(checkpointer=object()),
            run_limits=RunLimits(10, 2),
            v7_repository=object(),
        )


@pytest.mark.asyncio
async def test_get_run_cache_only_for_active_records():
    from types import SimpleNamespace

    from app.runtime.agent_runtime import AgentRuntime
    from app.runtime.models import RunLimits

    runtime = AgentRuntime(run_limits=RunLimits(10, 2), v7_repository=object())
    runtime._v7.query_run_view = AsyncMock(return_value="database")
    task = SimpleNamespace(done=lambda: False)
    record = SimpleNamespace(
        context=SimpleNamespace(user_id="u", conversation_id="c", thread_id="t"),
        task=task,
        ended_at=None,
        bypass_memory_cache=False,
    )
    runtime._records["r"] = record
    runtime._view = lambda item: "memory"

    async def get(run_id="r"):
        return await runtime.get_run(user_id="u", conversation_id="c", run_id=run_id)

    assert await get() == "memory"
    record.bypass_memory_cache = True
    assert await get() == "database"
    record.bypass_memory_cache = False
    runtime._uncertain.add("t")
    assert await get() == "database"
    runtime._uncertain.clear()
    record.ended_at = datetime.now(UTC)
    assert await get() == "database"
    assert await get("other") == "database"
    assert runtime._v7.query_run_view.await_count == 4


def test_pending_output_canonicalization():
    from app.runtime.pending_writes import CanonicalEncodingError, pending_output_digest_v1

    assert pending_output_digest_v1([("a", "café")]) == pending_output_digest_v1(
        [("a", "cafe\u0301")]
    )
    assert pending_output_digest_v1([("a", TaskStatus.COMPLETED)]) != pending_output_digest_v1(
        [("a", "completed")]
    )
    with pytest.raises(CanonicalEncodingError):
        pending_output_digest_v1([("x", {"café": 1, "cafe\u0301": 2})])
    with pytest.raises(CanonicalEncodingError):
        pending_output_digest_v1([("x", datetime.now())])


@pytest.mark.asyncio
async def test_cancelled_before_start_releases_lease():
    import asyncio
    from types import SimpleNamespace

    from app.runtime.agent_runtime import AgentRuntime
    from app.runtime.models import RunLimits

    runtime = AgentRuntime(run_limits=RunLimits(10, 2), v7_repository=object())
    runtime._v7.release_lease_safely = AsyncMock()
    runtime._v7.stop_lease_heartbeat = AsyncMock()
    token = object()
    runtime._claims["t"] = token
    record = SimpleNamespace(
        context=SimpleNamespace(thread_id="t"),
        fencing_context=object(),
        lease_released=False,
        lease_heartbeat=None,
        ended_at=object(),
    )

    async def never_started():
        pass

    task = asyncio.create_task(never_started())
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    runtime._task_done(record, token, task)
    await asyncio.sleep(0)
    assert record.lease_released
    runtime._v7.release_lease_safely.assert_awaited_once()
    assert "t" not in runtime._claims


@pytest.mark.asyncio
async def test_confirm_adoption_barrier():
    from types import SimpleNamespace

    from app.graph.nodes.confirm_adoption import confirm_adoption_node

    runtime = SimpleNamespace(context=SimpleNamespace(v7_commit_hook=None, context_adoption=None))
    assert await confirm_adoption_node({}, runtime) == {}
    hook = SimpleNamespace(confirm_adoption=AsyncMock(side_effect=RuntimeError("tx2 failed")))
    runtime.context.v7_commit_hook = hook
    runtime.context.context_adoption = {"revision": 1}
    with pytest.raises(RuntimeError, match="tx2 failed"):
        await confirm_adoption_node({}, runtime)


@pytest.mark.parametrize(
    ("root", "child", "status", "legacy", "action"),
    [
        ("o", "o", "PREPARED", False, "bind"),
        (None, "o", "CHECKPOINT_BOUND", False, "bind_child"),
        ("o", None, "CHECKPOINT_BOUND", False, "use"),
        (None, None, "PREPARED", False, "reuse_prepared"),
        (None, None, "CHECKPOINT_BOUND", True, "use_legacy"),
    ],
)
def test_override_recovery_actions(root, child, status, legacy, action):
    from app.runtime.v7_coordinator import resolve_override_state

    row = dict(
        override_id="o",
        task_id="t",
        status=status,
        legacy_migrated=legacy,
        bound_checkpoint_id="c",
        base_frontier_hash="h",
    )
    result = resolve_override_state(
        root_override_id=root,
        child_override_id=child,
        db_override=row,
        task_id="t",
        current_checkpoint_id="c",
        current_frontier_hash="h",
    )
    assert result["action"] == action


def test_override_recovery_rejects_missing_or_conflicting_references():
    from app.graph.contracts import GraphProtocolError
    from app.runtime.v7_coordinator import resolve_override_state

    row = dict(
        override_id="o",
        task_id="t",
        status="CHECKPOINT_BOUND",
        legacy_migrated=False,
        bound_checkpoint_id="c",
        base_frontier_hash="h",
    )
    for root, child in [(None, None), ("o", "other")]:
        with pytest.raises(GraphProtocolError):
            resolve_override_state(
                root_override_id=root,
                child_override_id=child,
                db_override=row,
                task_id="t",
                current_checkpoint_id="c",
                current_frontier_hash="h",
            )


def test_pending_output_roundtrip_and_rejections():
    from langchain_core.messages import AIMessage, HumanMessage

    from app.infrastructure.checkpoint import checkpoint_serializer
    from app.runtime.pending_writes import CanonicalEncodingError, pending_output_digest_v1

    writes = [
        ("messages", [HumanMessage(content="hello", id="1")]),
        ("status", TaskStatus.COMPLETED),
    ]
    serde = checkpoint_serializer()
    assert pending_output_digest_v1(writes) == pending_output_digest_v1(
        serde.loads_typed(serde.dumps_typed(writes))
    )
    assert pending_output_digest_v1(writes) == pending_output_digest_v1(list(reversed(writes)))
    for value in ({"café": 1, "cafe\u0301": 2}, {"cafe\u0301": 2, "café": 1}):
        with pytest.raises(CanonicalEncodingError):
            pending_output_digest_v1([("x", value)])
    for channels in ([("x", 1), ("x", 2)], [("café", 1), ("cafe\u0301", 2)]):
        with pytest.raises(CanonicalEncodingError):
            pending_output_digest_v1(channels)

    class DerivedAIMessage(AIMessage):
        pass

    for message in (AIMessage(content="x", custom_field=1), DerivedAIMessage(content="x")):
        with pytest.raises(CanonicalEncodingError):
            pending_output_digest_v1([("message", message)])


def test_pending_proofs_real_graph_window_c():
    from typing import TypedDict

    from langgraph.checkpoint.memory import InMemorySaver
    from langgraph.graph import START, StateGraph

    from app.runtime.pending_writes import pending_output_digest_v1, verify_pending_writes_proofs
    from app.runtime.v7_coordinator import compute_checkpoint_frontier

    class State(TypedDict):
        value: str

    builder = StateGraph(State)
    builder.add_node("run_finish", lambda state: {"value": "done"})
    builder.add_edge(START, "run_finish")
    saver = InMemorySaver()
    graph = builder.compile(checkpointer=saver, interrupt_before=["run_finish"])
    config = {"configurable": {"thread_id": str(uuid4())}}
    graph.invoke({"value": "initial"}, config)
    saved = saver.get_tuple(config)
    result = verify_pending_writes_proofs(
        graph=graph,
        raw_write_rows=[],
        saved_tuple=saved,
        intent={"base_checkpoint_id": saved.checkpoint["id"], "source_node": "run_finish"},
    )
    assert result.reason == "no_target_regular_writes"
    assert result.target_task_id and result.null_writes_compliant
    rows = [
        {
            "task_id": result.target_task_id,
            "idx": 0,
            "task_path": "",
            "channel": "value",
            "value": "done",
        }
    ]
    frontier, _, _ = compute_checkpoint_frontier({"value": "done"})
    intent = {
        "base_checkpoint_id": saved.checkpoint["id"],
        "source_node": "run_finish",
        "expected_output_channels": ["value"],
        "expected_output_digest": pending_output_digest_v1([("value", "done")]),
        "target_frontier_hash": frontier.frontier_hash,
    }
    assert verify_pending_writes_proofs(
        graph=graph, raw_write_rows=rows, saved_tuple=saved, intent=intent
    ).verified
    rows[0]["idx"] = 1
    assert not verify_pending_writes_proofs(
        graph=graph, raw_write_rows=rows, saved_tuple=saved, intent=intent
    ).verified


@pytest.mark.asyncio
async def test_pending_refund_requires_pending_approval_before_checkpoint_classification(
    monkeypatch,
):
    from collections import namedtuple
    from types import SimpleNamespace

    from app.infrastructure.fenced_checkpoint import get_fencing_context
    from app.runtime import v7_recovery
    from app.runtime.v7_recovery import V7RecoveryEngine

    snapshot = namedtuple("Snapshot", "interrupts tasks config values")(
        [1], [], {"configurable": {"checkpoint_id": "root"}}, {}
    )
    child_values = {"child": "committed"}
    graph = SimpleNamespace(
        aget_state=AsyncMock(return_value=snapshot),
        checkpointer=SimpleNamespace(
            aget_tuple=AsyncMock(
                return_value=SimpleNamespace(checkpoint={"channel_values": child_values})
            )
        ),
    )
    seen = []

    class Reservation:
        def __init__(self, *args, **kwargs):
            self.value = {"inflight": True}

        async def load(self, *args, **kwargs):
            seen.append(("load", get_fencing_context()))

        async def confirm_pause(self, values, *, root_checkpoint_id):
            assert values == child_values and root_checkpoint_id == "root"
            seen.append(("confirm_pause", get_fencing_context()))

    monkeypatch.setattr(v7_recovery, "SelectionReservation", Reservation)
    inspect = AsyncMock(
        return_value=SimpleNamespace(
            kind="pending",
            bound=False,
            child=SimpleNamespace(config={}),
            interrupt_id="i",
            checkpoint_ns="ns",
            checkpoint_id="cp",
        )
    )

    async def bind(*args):
        seen.append(("bind", get_fencing_context()))

    engine = V7RecoveryEngine(
        None,
        graph,
        inspect_refund_checkpoint=inspect,
        approval_service=SimpleNamespace(bind_interrupt=bind),
    )
    engine.converge_orphan_outcome = AsyncMock()
    ctx = FencingContext(uuid4(), 1, 1, "owner", "u", "c")
    outcome = dict(
        run_id="r",
        task_id="task",
        adoption_commit_id=None,
        adoption_anchor_revision=None,
        context_commit_status="NONE",
    )
    refund = dict(status="PENDING", application_id="application")
    approval = dict(
        application_id="application",
        decision="APPROVED",
        subject_snapshot={"task_id": "task"},
        approval_id="approval",
        subject_digest="digest",
    )
    engine.read_task_refund_and_approval_facts = AsyncMock(return_value=([refund], [approval]))
    assert (
        await engine._classify_state_5a(ctx=ctx, outcome=outcome, anchor=None)
    ).state == "5a_unknown"
    graph.aget_state.assert_not_awaited()
    approval["decision"] = "PENDING"
    assert (
        await engine._classify_state_5a(ctx=ctx, outcome=outcome, anchor=None)
    ).state == "5a_waiting_approval"
    inspect.assert_awaited_once()
    assert seen == [("load", ctx), ("confirm_pause", ctx), ("bind", ctx)]


@pytest.mark.asyncio
async def test_reservation_writes_have_runtime_fencing_context(monkeypatch):
    from collections import namedtuple
    from types import SimpleNamespace

    from app.graph.contracts import ExecutionContext
    from app.infrastructure.fenced_checkpoint import get_fencing_context
    from app.runtime import selection_reservation
    from app.runtime.agent_runtime import AgentRuntime
    from app.runtime.context import RunExecutionContext
    from app.runtime.models import RunLimits

    ctx = FencingContext(uuid4(), 1, 1, "owner", "u", "c")
    seen = []

    class Reservation:
        def __init__(self, *args, **kwargs):
            self.value = {"attempts": 0, "inflight": True}

        async def load(self, *args, **kwargs):
            seen.append(("load", get_fencing_context()))

        async def begin_existing(self, *args, **kwargs):
            seen.append(("begin_existing", get_fencing_context()))

        async def confirm(self, *args, **kwargs):
            seen.append(("confirm", get_fencing_context()))

        async def confirm_pause(self, *args, **kwargs):
            seen.append(("confirm_pause", get_fencing_context()))

    monkeypatch.setattr(selection_reservation, "SelectionReservation", Reservation)
    monkeypatch.setattr(
        "app.runtime.agent_runtime.V7RunCommitHook",
        lambda *args, **kwargs: SimpleNamespace(finalize_completion_commit=AsyncMock()),
    )
    snapshot_type = namedtuple("Snapshot", "config values tasks")
    snapshot = snapshot_type({"configurable": {}}, {}, [])
    committed = snapshot_type({"configurable": {"checkpoint_id": "cp"}}, {}, [])
    execution_context = ExecutionContext(
        user_id="u", conversation_id="c", task_id="t", workflow_id="t", run_id="r"
    )
    usage = ModelCallUsage(model_attempts=0)
    scope = SimpleNamespace(
        start_active_period=lambda: None,
        adopt_selector_receipts=lambda _: None,
        adopt_model_usage=lambda _: None,
        model_usage=lambda: usage,
        run_usage=lambda: RunUsage(),
        remaining_active_seconds=lambda: 10,
        bind_deadline=lambda _: None,
        finished=True,
    )
    execution = RunExecutionContext(
        execution_context, str(ctx.thread_id), frozenset(), scope, execution_mode="resume"
    )
    result = {
        **execution_context.model_dump(),
        "model_call_usage": {"model_attempts": 0},
        "run_usage": {"tool_calls": 0, "active_elapsed_ms": 0},
        "task_status": "completed",
    }
    graph = SimpleNamespace(
        checkpointer=SimpleNamespace(
            aget_tuple=AsyncMock(return_value=SimpleNamespace(checkpoint={"channel_values": {}}))
        ),
        aget_state=AsyncMock(side_effect=[snapshot, committed]),
        ainvoke=AsyncMock(return_value=result),
    )
    runtime = AgentRuntime(run_limits=RunLimits(10, 2), v7_repository=object())
    runtime._graph = graph
    runtime._v7.start_lease_heartbeat = lambda *args, **kwargs: None
    runtime._v7.bootstrap_legacy_anchor_if_needed = AsyncMock()
    runtime._v7.get_active_override = AsyncMock(return_value=None)
    runtime._v7.repo = SimpleNamespace(get_active_anchor=AsyncMock(return_value=None))
    runtime._cleanup_v7_lease = AsyncMock()
    runtime._finalize_v7 = AsyncMock()
    runtime._fail_uncertain_v7 = AsyncMock()
    record = SimpleNamespace(
        context=SimpleNamespace(
            thread_id=str(ctx.thread_id), user_id="u", conversation_id="c", run_id="r"
        ),
        execution=execution,
        fencing_context=ctx,
        run_status=RunStatus.RUNNING,
        usage_complete=True,
        ended_at=None,
    )
    await runtime._execute(record, {}, object())
    runtime._fail_uncertain_v7.assert_not_awaited()
    assert seen == [("load", ctx), ("begin_existing", ctx), ("confirm", ctx)]

    approval = {
        "subject_snapshot": {
            "thread_id": str(ctx.thread_id),
            "user_id": "u",
            "conversation_id": "c",
            "task_id": "t",
            "application_id": "a",
        }
    }
    approval.update(subject_digest="digest", decision="PENDING")

    async def bind_interrupt(*args):
        seen.append(("bind", get_fencing_context()))

    runtime._approval_service = SimpleNamespace(
        get_application=AsyncMock(return_value=(approval, {})), bind_interrupt=bind_interrupt
    )
    runtime._inspect_refund_checkpoint = AsyncMock(
        return_value=SimpleNamespace(
            kind="pending",
            interrupt_id="i",
            bound=False,
            child=SimpleNamespace(config={}),
            checkpoint_ns="ns",
            checkpoint_id="cp",
        )
    )
    runtime._v7_suspend = AsyncMock()
    runtime._publish = lambda *args: None
    graph.aget_state = AsyncMock(return_value=committed)
    interrupt = SimpleNamespace(value={"kind": "refund_approval", "approval_id": "a"}, id="i")
    await runtime._finalize_approval_pause(record, [interrupt])
    runtime._fail_uncertain_v7.assert_not_awaited()
    assert seen[-2:] == [("confirm_pause", ctx), ("bind", ctx)]
    assert get_fencing_context() is None

    graph.aget_state = AsyncMock(side_effect=RuntimeError("after committed refund"))
    runtime._v7_recovery = SimpleNamespace(
        read_task_refund_and_approval_facts=AsyncMock(return_value=([{"status": "SUCCEEDED"}], []))
    )
    runtime._v7.mark_outcome_failed = AsyncMock()
    record.run_status = RunStatus.FAILED
    await runtime._execute(record, {}, object())
    runtime._fail_uncertain_v7.assert_awaited_with(record, "execution_uncertain")
    runtime._v7.mark_outcome_failed.assert_not_awaited()


@pytest.mark.asyncio
async def test_waiting_input_persists_and_projects_clarification():
    from types import SimpleNamespace

    from app.runtime.agent_runtime import AgentRuntime
    from app.runtime.models import RunLimits

    now = datetime.now(UTC)
    row = dict(
        run_id="r",
        task_id="t",
        workflow_id="t",
        execution_status="RUNNING",
        context_commit_status="NONE",
        final_answer=None,
        sources=[],
        error=None,
        model_call_usage={},
        run_usage={},
        usage_complete=True,
        started_at=now,
        ended_at=now,
    )
    coordinator = V7RuntimeCoordinator(object())

    async def transition(ctx, run_id, assignments, params):
        assert "final_answer=%s, sources=%s" in assignments
        row.update(execution_status=params[0], final_answer=params[5], sources=params[6].obj)

    coordinator._transition = transition
    coordinator.query_run_view = AsyncMock(side_effect=lambda **_: build_run_view_from_outcome(row))
    runtime = AgentRuntime(run_limits=RunLimits(10, 2))
    runtime._v7 = coordinator
    record = SimpleNamespace(
        fencing_context=object(),
        context=SimpleNamespace(run_id="r"),
        execution=SimpleNamespace(
            scope=SimpleNamespace(
                model_usage=lambda: ModelCallUsage(),
                run_usage=lambda: RunUsage(),
            )
        ),
        usage_complete=True,
        final_answer="Which order?",
        sources=[{"title": "reference"}],
    )
    await runtime._v7_suspend(record, "WAITING_INPUT", "needs_input")
    view = await runtime.get_run(user_id="u", conversation_id="c", run_id="r")
    assert view.final_answer == "Which order?"
    assert view.sources == [{"title": "reference"}]
    await runtime._v7_suspend(record, "WAITING_APPROVAL", "waiting_approval")
    assert row["final_answer"] is None and row["sources"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["legacy", "completion", "pause", "failure", "pending"])
async def test_runtime_override_lifecycle(monkeypatch, case):
    from collections import namedtuple
    from types import SimpleNamespace

    from app.graph.contracts import ExecutionContext
    from app.runtime import selection_reservation
    from app.runtime.agent_runtime import AgentRuntime
    from app.runtime.context import RunExecutionContext
    from app.runtime.models import RunLimits

    class Reservation:
        def __init__(self, *args, **kwargs):
            self.value = None

        async def load(self, *args, **kwargs):
            pass

        async def confirm(self, *args, **kwargs):
            pass

    monkeypatch.setattr(selection_reservation, "SelectionReservation", Reservation)
    hooks = []

    def hook_factory(*args, **kwargs):
        hook = SimpleNamespace(
            active_override_id=kwargs["active_override_id"],
            finalize_completion_commit=AsyncMock(),
        )
        hooks.append(hook)
        return hook

    monkeypatch.setattr("app.runtime.agent_runtime.V7RunCommitHook", hook_factory)
    ctx = FencingContext(uuid4(), 1, 1, "owner", "u", "c")
    checkpoint = "cp" if case == "legacy" else None
    snapshot = namedtuple("Snapshot", "config values tasks")
    source = snapshot({"configurable": {"checkpoint_id": checkpoint}}, {}, [])
    committed = snapshot({"configurable": {"checkpoint_id": "done"}}, {}, [])
    execution_context = ExecutionContext(
        user_id="u", conversation_id="c", task_id="t", workflow_id="t", run_id="r"
    )
    scope = SimpleNamespace(
        start_active_period=lambda: None,
        model_usage=lambda: ModelCallUsage(),
        run_usage=lambda: RunUsage(),
        remaining_active_seconds=lambda: 10,
        bind_deadline=lambda _: None,
        finished=True,
    )
    execution = RunExecutionContext(execution_context, str(ctx.thread_id), frozenset(), scope)
    result = {
        **execution_context.model_dump(),
        "model_call_usage": {"model_attempts": 0},
        "run_usage": {"tool_calls": 0, "active_elapsed_ms": 0},
        "task_status": {"pause": "needs_input", "failure": "failed", "pending": "failed"}.get(
            case, "completed"
        ),
        "final_answer": "question" if case == "pause" else None,
    }
    graph = SimpleNamespace(
        checkpointer=SimpleNamespace(
            aget_tuple=AsyncMock(return_value=SimpleNamespace(checkpoint={"channel_values": {}}))
        ),
        aget_state=AsyncMock(side_effect=[source, committed]),
        ainvoke=AsyncMock(return_value=result),
    )
    runtime = AgentRuntime(run_limits=RunLimits(10, 2), v7_repository=object())
    runtime._graph = graph
    runtime._v7.start_lease_heartbeat = lambda *args, **kwargs: None
    runtime._v7.bootstrap_legacy_anchor_if_needed = AsyncMock()
    override = dict(
        override_id="o",
        task_id="t",
        status="CHECKPOINT_BOUND" if case == "legacy" else "PREPARED",
        legacy_migrated=case == "legacy",
        bound_checkpoint_id=checkpoint,
        base_frontier_hash="h",
    )
    runtime._v7.get_active_override = AsyncMock(return_value=override)
    runtime._v7.bind_override = AsyncMock()
    runtime._v7.discard_override = AsyncMock()
    runtime._v7.mark_outcome_failed = AsyncMock()
    runtime._v7.repo = SimpleNamespace(
        get_active_anchor=AsyncMock(return_value={"frontier_hash": "h"}),
        get_active_intent=AsyncMock(
            return_value={"status": "PREPARED"} if case == "pending" else None
        ),
    )
    runtime._v7_suspend = AsyncMock()
    runtime._cleanup_v7_lease = AsyncMock()
    runtime._finalize_v7 = AsyncMock()
    runtime._fail_uncertain_v7 = AsyncMock()
    record = SimpleNamespace(
        context=SimpleNamespace(
            thread_id=str(ctx.thread_id), user_id="u", conversation_id="c", run_id="r"
        ),
        execution=execution,
        fencing_context=ctx,
        run_status=RunStatus.RUNNING,
        usage_complete=True,
        ended_at=None,
    )
    prepared = {}
    await runtime._execute(record, prepared, object())
    runtime._fail_uncertain_v7.assert_not_awaited()
    assert prepared["active_override_id"] == hooks[0].active_override_id == "o"
    if case in ("completion", "pause"):
        assert runtime._v7.bind_override.await_args.kwargs["bound_checkpoint_id"] == "done"
    if case in ("legacy", "completion"):
        hooks[0].finalize_completion_commit.assert_awaited_once()
    if case == "failure":
        assert runtime._v7.discard_override.await_args.kwargs["override_id"] == "o"
    if case == "pending":
        runtime._v7.discard_override.assert_not_awaited()


@pytest.mark.asyncio
async def test_online_compaction_prepares_and_attaches_override(monkeypatch):
    from types import SimpleNamespace

    from app.runtime.agent_runtime import AgentRuntime
    from app.runtime.models import RunLimits

    frontier = SimpleNamespace(frontier_hash="new-frontier")
    monkeypatch.setattr(
        "app.runtime.agent_runtime.compute_checkpoint_frontier",
        lambda *args, **kwargs: (frontier, [], None),
    )
    ctx = FencingContext(uuid4(), 1, 1, "owner", "u", "c")
    hook = SimpleNamespace(active_override_id="old")
    scope = SimpleNamespace(
        finished=False,
        remaining_active_seconds=lambda: 100,
        model_usage=lambda: ModelCallUsage(),
        v7_fencing_context=ctx,
        v7_task_id="t",
        active_override_id="old",
        v7_commit_hook=hook,
    )
    runtime = AgentRuntime(run_limits=RunLimits(100, 2), v7_repository=object())
    runtime._maintenance = SimpleNamespace(
        gateway=SimpleNamespace(limits=SimpleNamespace(timeout_seconds=1, max_attempts=5)),
        _source=AsyncMock(
            return_value={
                "checkpoint": "cp",
                "parts": [],
                "archive_ref": "a",
                "base": None,
                "parent": None,
                "refs": [],
                "selected": [],
            }
        ),
    )
    runtime._context_manager = SimpleNamespace(
        publish=AsyncMock(return_value=SimpleNamespace(archive_ref="a")),
        compact=AsyncMock(return_value=(SimpleNamespace(text="summary", summary_id="s"), None)),
    )
    runtime._context_settings = SimpleNamespace(
        context_archive_segment_messages=10,
        model_name="model",
        context_archive_read_bytes=1000,
        context_archive_read_tokens=100,
        context_summary_output_tokens=20,
    )
    runtime._v7.get_active_override = AsyncMock(
        return_value={"override_id": "old", "generation": 1}
    )
    runtime._v7.discard_override = AsyncMock()
    runtime._v7.prepare_override = AsyncMock()
    runtime._v7.repo = SimpleNamespace(
        get_active_anchor=AsyncMock(
            return_value={
                "epoch_id": 1,
                "frontier_hash": "base",
            }
        )
    )
    from dataclasses import dataclass

    @dataclass
    class ModelContext:
        history: tuple = ()
        reserved_attempts: int = 0
        on_compact: object = None
        on_context_view: object = None
        on_context_usage: object = None
        prevalidated_summary: bool = False
        deadline_monotonic: float = 0

    compact = runtime._run_compactor(
        SimpleNamespace(user_id="u", conversation_id="c", run_id="r"),
        SimpleNamespace(values={}),
        scope,
    )
    result = await compact(ModelContext())
    runtime._v7.discard_override.assert_awaited_once()
    prepared = runtime._v7.prepare_override.await_args.kwargs
    assert prepared["generation"] == 2
    assert prepared["override_id"] == scope.active_override_id == hook.active_override_id
    assert result[0][0].content == "summary"


@pytest.mark.asyncio
async def test_completion_transaction_receives_override_to_publish():
    from types import SimpleNamespace

    from app.runtime.v7_coordinator import V7RunCommitHook

    repo = SimpleNamespace(execute_tx2_finalize_commit=AsyncMock())
    ctx = FencingContext(uuid4(), 1, 1, "owner", "u", "c")
    hook = V7RunCommitHook(
        SimpleNamespace(repo=repo), object(), ctx, "r", "t", active_override_id="o"
    )
    hook.completion_commit_id = "commit"
    hook._frontier_saved = AsyncMock(
        return_value=("cp", SimpleNamespace(frontier_hash="h", summary_content_hash=None), "last")
    )
    scope = SimpleNamespace(model_usage=lambda: ModelCallUsage(), run_usage=lambda: RunUsage())
    await hook.finalize_completion_commit(
        result={"final_answer": "ok"},
        scope=scope,
        status=TaskStatus.COMPLETED,
        sources=[],
        usage_complete=True,
    )
    assert repo.execute_tx2_finalize_commit.await_args.kwargs["published_override_id"] == "o"


@pytest.mark.asyncio
async def test_succeeded_refund_requires_canonical_subject_and_binding():
    from decimal import Decimal
    from types import SimpleNamespace

    from app.domain.refunds import application_subject, canonical_digest
    from app.runtime.v7_recovery import V7RecoveryEngine

    ctx = FencingContext(uuid4(), 1, 1, "owner", "u", "c")
    outcome = {
        "run_id": "r",
        "task_id": "t",
        "execution_status": "RUNNING",
        "adoption_commit_id": None,
        "adoption_anchor_revision": None,
        "context_commit_status": "NONE",
    }
    args = {"order_id": "order"}
    refund = {
        "application_id": uuid4(),
        "operation_id": uuid4(),
        "user_id": "u",
        "conversation_id": "c",
        "thread_id": ctx.thread_id,
        "thread_generation": 1,
        "task_id": "t",
        "workflow_id": "t",
        "call_id": "call",
        "tool_name": "refund_order",
        "tool_version": "1",
        "canonical_args": args,
        "args_digest": canonical_digest(args),
        "amount": Decimal("10.00"),
        "currency": "CNY",
        "order_id": "order",
        "status": "SUCCEEDED",
    }
    refund["execution_result"] = {
        "operation_id": str(refund["operation_id"]),
        "order_id": "order",
        "amount": "10.00",
        "currency": "CNY",
        "simulated": True,
    }
    subject = application_subject(refund)
    approval = {
        "application_id": refund["application_id"],
        "user_id": "u",
        "conversation_id": "c",
        "thread_id": ctx.thread_id,
        "thread_generation": 1,
        "decision": "APPROVED",
        "subject_snapshot": subject,
        "subject_digest": canonical_digest(subject),
        "interrupt_id": "i",
        "checkpoint_ns": "ns",
        "checkpoint_id": "cp",
    }
    engine = V7RecoveryEngine(None, SimpleNamespace())
    engine.read_task_refund_and_approval_facts = AsyncMock(return_value=([refund], [approval]))
    engine.converge_orphan_outcome = AsyncMock()
    from app.runtime.v7_recovery import RecoveryResult

    engine._conflict = AsyncMock(return_value=RecoveryResult("5a_conflict", "blocked"))
    assert (
        await engine._classify_state_5a(ctx=ctx, outcome=outcome, anchor=None)
    ).state == "5a_reconcile_required"
    approval["subject_digest"] = "wrong"
    assert (
        await engine._classify_state_5a(ctx=ctx, outcome=outcome, anchor=None)
    ).state == "5a_conflict"
    approval["subject_digest"] = canonical_digest(subject)
    for field in ("interrupt_id", "checkpoint_ns", "checkpoint_id"):
        value = approval.pop(field)
        assert (
            await engine._classify_state_5a(ctx=ctx, outcome=outcome, anchor=None)
        ).state == "5a_unknown"
        approval[field] = value
    outcome["execution_status"] = "FAILED"
    outcome["error"] = {"code": "agent_execution_failed"}
    engine._update_failed_reconcile_error = AsyncMock()
    assert (
        await engine._classify_state_5a(ctx=ctx, outcome=outcome, anchor=None)
    ).state == "5a_reconcile_required"
    engine._update_failed_reconcile_error.assert_awaited_once()


@pytest.mark.asyncio
async def test_failed_outcome_with_succeeded_refund_runs_recovery():
    from types import SimpleNamespace

    from app.runtime.v7_recovery import RecoveryResult, V7RecoveryEngine

    ctx = FencingContext(uuid4(), 1, 1, "owner", "u", "c")
    repo = AsyncMock()
    repo.get_active_conflict_block.return_value = None
    repo.get_active_intent.return_value = None
    repo.get_active_anchor.return_value = None
    outcome = {
        "execution_status": "FAILED",
        "context_commit_status": "NONE",
        "active_commit_id": None,
        "task_id": "t",
        "run_id": "r",
    }
    coordinator = SimpleNamespace(repo=repo, list_thread_outcomes=AsyncMock(return_value=[outcome]))
    graph = SimpleNamespace(checkpointer=SimpleNamespace(aget_tuple=AsyncMock(return_value=None)))
    engine = V7RecoveryEngine(coordinator, graph)
    engine.read_task_refund_and_approval_facts = AsyncMock(
        return_value=([{"status": "SUCCEEDED"}], [])
    )
    engine._classify_state_5a = AsyncMock(return_value=RecoveryResult("5a_conflict", "blocked"))
    result = await engine.reconcile_thread(
        user_id="u", conversation_id="c", thread_id=ctx.thread_id, ctx=ctx
    )
    assert result.state == "5a_conflict"
    engine._classify_state_5a.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["SUCCEEDED", "PENDING"])
async def test_failed_snapshot_with_unresolved_refund_blocks_new_task(status):
    from types import SimpleNamespace

    from app.core.errors import RuntimeRequestError
    from app.runtime.agent_runtime import AgentRuntime
    from app.runtime.models import RunLimits

    thread_id = str(uuid4())
    snapshot = SimpleNamespace(
        values={"user_id": "u", "conversation_id": "c", "task_status": "failed"},
        interrupts=(),
        next=(),
    )
    runtime = AgentRuntime(run_limits=RunLimits(10, 2), v7_repository=object())
    runtime._graph = SimpleNamespace(aget_state=AsyncMock(return_value=snapshot))
    runtime._v7.repo = SimpleNamespace(
        get_generation_state=AsyncMock(
            return_value={"lifecycle_state": "ACTIVE", "current_generation": 1}
        ),
        get_active_conflict_block=AsyncMock(return_value=None),
        get_active_intent=AsyncMock(return_value=None),
    )
    runtime._v7.list_thread_outcomes = AsyncMock(
        return_value=[
            {
                "execution_status": "FAILED",
                "context_commit_status": "NONE",
                "active_commit_id": None,
                "error": {"code": "agent_execution_failed"},
                "task_id": "t",
            }
        ]
    )
    runtime._v7_recovery = SimpleNamespace(
        read_task_refund_and_approval_facts=AsyncMock(
            return_value=(
                [{"status": status, "application_id": "a"}],
                [{"application_id": "a", "decision": "PENDING"}],
            )
        )
    )
    with pytest.raises(RuntimeRequestError) as exc:
        await runtime._load_state(user_id="u", conversation_id="c", thread_id=thread_id)
    assert exc.value.code == "execution_uncertain"


@pytest.mark.asyncio
async def test_failed_pending_refund_blocks_submit_and_recovery():
    from types import SimpleNamespace

    from app.core.errors import RuntimeRequestError
    from app.runtime.agent_runtime import AgentRuntime
    from app.runtime.context import SubmitOptions
    from app.runtime.models import RunLimits
    from app.runtime.v7_recovery import V7RecoveryEngine

    ctx = FencingContext(uuid4(), 1, 1, "owner", "u", "c")
    repo = AsyncMock()
    repo.get_active_conflict_block.return_value = None
    repo.get_active_intent.return_value = None
    repo.get_active_anchor.return_value = None
    outcome = {
        "execution_status": "FAILED",
        "context_commit_status": "NONE",
        "active_commit_id": None,
        "task_id": "t",
        "run_id": "r",
        "error": None,
    }
    facts = (
        [{"status": "PENDING", "application_id": "a"}],
        [{"decision": "PENDING", "application_id": "a", "subject_snapshot": {"task_id": "t"}}],
    )
    runtime = AgentRuntime(run_limits=RunLimits(10, 2), v7_repository=repo)
    runtime._v7.list_thread_outcomes = AsyncMock(return_value=[outcome])
    runtime._v7_acquire = AsyncMock(return_value=ctx)
    runtime._v7.release_lease_safely = AsyncMock()
    engine = V7RecoveryEngine(
        runtime._v7,
        SimpleNamespace(checkpointer=SimpleNamespace(aget_tuple=AsyncMock(return_value=None))),
    )
    engine.read_task_refund_and_approval_facts = AsyncMock(return_value=facts)
    runtime._v7_recovery = engine
    runtime._graph = engine._graph
    context = SimpleNamespace(
        user_id="u", conversation_id="c", thread_id=str(ctx.thread_id), message="hello"
    )
    with pytest.raises(RuntimeRequestError) as exc:
        await runtime.submit(context, options=SubmitOptions("new_task"))
    assert exc.value.code == "execution_uncertain"
    result = await engine.reconcile_thread(
        user_id="u", conversation_id="c", thread_id=ctx.thread_id, ctx=ctx
    )
    assert (result.state, result.error_code) == ("5a_unknown", "state_unavailable")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "success",
        "stale",
        "generation",
        "busy",
        "block",
        "wrong_generation",
        "cancel",
        "release_failure",
        "v11",
    ],
)
async def test_repair_binding_lease_fencing_and_cleanup(case):
    import asyncio
    from types import SimpleNamespace

    from app.context.v7_repository import GenerationMismatchError, LeaseConflictError
    from app.core.errors import RuntimeRequestError
    from app.infrastructure.fenced_checkpoint import get_fencing_context
    from app.runtime.agent_runtime import AgentRuntime
    from app.runtime.models import RunLimits
    from app.workflows.approvals import ApprovalActor, ApprovalReference

    ctx = FencingContext(uuid4(), 1, 1, "owner", "u", "c")
    tid = str(ctx.thread_id)
    approval = {
        "subject_snapshot": {"thread_id": tid, "user_id": "u", "conversation_id": "c"},
        "subject_digest": "digest",
        "decision": "PENDING",
        "checkpoint_id": None,
    }
    if case != "v11":
        approval.update(
            user_id="u",
            conversation_id="c",
            thread_id=ctx.thread_id,
            thread_generation=2 if case == "wrong_generation" else 1,
        )
    seen = []

    async def bind(*_args):
        seen.append(get_fencing_context())
        if case == "stale":
            raise StaleFencingTokenError()
        if case == "generation":
            raise GenerationMismatchError()
        if case == "cancel":
            raise asyncio.CancelledError()

    service = SimpleNamespace(
        get_application=AsyncMock(return_value=(approval, {})),
        bind_interrupt=AsyncMock(side_effect=bind),
    )
    runtime = AgentRuntime(
        run_limits=RunLimits(10, 2),
        approval_service=service,
        v7_repository=None if case == "v11" else AsyncMock(),
    )
    runtime._graph = object()
    runtime._inspect_refund_checkpoint = AsyncMock(
        return_value=SimpleNamespace(
            kind="pending", bound=False, interrupt_id="i", checkpoint_ns="ns", checkpoint_id="cp"
        )
    )
    if case != "v11":
        runtime._v7.ensure_and_acquire_lease = AsyncMock(
            side_effect=LeaseConflictError() if case == "busy" else None, return_value=ctx
        )
        runtime._v7.release_lease_safely = AsyncMock(
            side_effect=ValueError("release failed") if case == "release_failure" else None
        )
        runtime._v7.repo.get_active_conflict_block.return_value = (
            {"status": "ACTIVE"} if case == "block" else None
        )
        runtime._v7.repo.get_active_intent.return_value = None
    if case in ("success", "v11"):
        result = await runtime.repair_approval_binding(
            ApprovalReference("a"), actor=ApprovalActor("x")
        )
        assert result["repaired"] is True
        assert seen == [None if case == "v11" else ctx]
    elif case in ("cancel", "release_failure"):
        error = asyncio.CancelledError if case == "cancel" else ValueError
        with pytest.raises(error):
            await runtime.repair_approval_binding(ApprovalReference("a"), actor=ApprovalActor("x"))
    else:
        with pytest.raises(RuntimeRequestError) as exc:
            await runtime.repair_approval_binding(ApprovalReference("a"), actor=ApprovalActor("x"))
        assert (
            exc.value.code
            == {
                "stale": "state_unavailable",
                "generation": "state_unavailable",
                "busy": "thread_busy",
                "block": "approval_interrupt_conflict",
                "wrong_generation": "approval_binding_conflict",
            }[case]
        )
    assert tid not in runtime._claims
    assert get_fencing_context() is None
    if case not in ("v11", "busy"):
        runtime._v7.release_lease_safely.assert_awaited_once_with(ctx)


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["bind", "register"])
async def test_approval_v7_rows_require_fencing(operation):
    from unittest.mock import MagicMock

    from app.infrastructure.fenced_checkpoint import MissingFencingContextError
    from app.workflows.approvals import ApprovalService, InterruptBindingRequest

    cursor = MagicMock()
    cursor.execute = AsyncMock()
    cursor.fetchone = AsyncMock(
        side_effect=(
            [{"thread_generation": 1}]
            if operation == "bind"
            else [{"order_id": "o", "user_id": "u"}, {"order_id": "o"}, {"thread_generation": 1}]
        )
    )
    conn = MagicMock()
    conn.cursor.return_value.__aenter__ = AsyncMock(return_value=cursor)
    conn.cursor.return_value.__aexit__ = AsyncMock(return_value=False)
    conn.transaction.return_value.__aenter__ = AsyncMock()
    conn.transaction.return_value.__aexit__ = AsyncMock(return_value=False)
    pool = MagicMock()
    pool.connection.return_value.__aenter__ = AsyncMock(return_value=conn)
    pool.connection.return_value.__aexit__ = AsyncMock(return_value=False)
    service = ApprovalService(pool)
    with pytest.raises(MissingFencingContextError):
        if operation == "bind":
            await service.bind_interrupt(
                str(uuid4()), InterruptBindingRequest("i", "n", "c", "d", "PENDING")
            )
        else:
            await service.register_pending(
                approval_id=str(uuid4()), subject={"application_id": str(uuid4())}
            )
    assert not any("UPDATE approvals" in str(call) for call in cursor.execute.await_args_list)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case", ["success", "stale", "generation", "busy", "block", "wrong_generation", "v11"]
)
async def test_decide_approval_fencing_and_cleanup(case):
    from types import SimpleNamespace

    from app.context.v7_repository import GenerationMismatchError, LeaseConflictError
    from app.core.errors import RuntimeRequestError
    from app.infrastructure.fenced_checkpoint import get_fencing_context
    from app.runtime.agent_runtime import AgentRuntime
    from app.runtime.models import RunLimits
    from app.workflows.approvals import ApprovalActor, ApprovalError, ApprovalReference

    ctx = FencingContext(uuid4(), 1, 1, "owner", "u", "c")
    tid = str(ctx.thread_id)
    approval = {"subject_snapshot": {"thread_id": tid, "user_id": "u", "conversation_id": "c"}}
    if case != "v11":
        approval.update(
            user_id="u",
            conversation_id="c",
            thread_id=tid,
            thread_generation=2 if case == "wrong_generation" else 1,
        )
    seen = []

    async def decide(*args, **kwargs):
        seen.append(get_fencing_context())
        if case == "stale":
            raise StaleFencingTokenError()
        if case == "generation":
            raise GenerationMismatchError()
        return "ok"

    service = SimpleNamespace(
        get_application=AsyncMock(return_value=(approval, {})), decide=AsyncMock(side_effect=decide)
    )
    runtime = AgentRuntime(
        run_limits=RunLimits(10, 2),
        approval_service=service,
        v7_repository=None if case == "v11" else AsyncMock(),
    )
    if case != "v11":
        runtime._v7.ensure_and_acquire_lease = AsyncMock(
            side_effect=LeaseConflictError() if case == "busy" else None, return_value=ctx
        )
        runtime._v7.release_lease_safely = AsyncMock()
        runtime._v7.repo.get_active_conflict_block.return_value = (
            {"status": "ACTIVE"} if case == "block" else None
        )
        runtime._v7.repo.get_active_intent.return_value = None

    async def invoke():
        return await runtime.decide_approval(
            ApprovalReference("a"),
            actor=ApprovalActor("x"),
            decision="APPROVED",
            expected_subject_digest="d",
        )

    if case in ("success", "v11"):
        assert await invoke() == "ok"
        assert seen == [None if case == "v11" else ctx]
    elif case == "wrong_generation":
        with pytest.raises(ApprovalError, match="approval_subject_mismatch"):
            await invoke()
    else:
        with pytest.raises(RuntimeRequestError) as exc:
            await invoke()
        assert (
            exc.value.code
            == {
                "stale": "state_unavailable",
                "generation": "state_unavailable",
                "busy": "thread_busy",
                "block": "approval_interrupt_conflict",
            }[case]
        )
    assert tid not in runtime._claims
    assert get_fencing_context() is None
    if case not in ("v11", "busy"):
        runtime._v7.release_lease_safely.assert_awaited_once_with(ctx)


@pytest.mark.asyncio
async def test_resume_approval_stale_prepare_releases_fencing():
    from types import SimpleNamespace

    from app.core.errors import RuntimeRequestError
    from app.infrastructure.fenced_checkpoint import get_fencing_context
    from app.runtime.agent_runtime import AgentRuntime
    from app.runtime.models import RunLimits
    from app.workflows.approvals import ApprovalActor, ApprovalReference

    ctx = FencingContext(uuid4(), 1, 1, "owner", "u", "c")
    tid = str(ctx.thread_id)
    subject = {"thread_id": tid, "user_id": "u", "conversation_id": "c"}
    approval = {
        "subject_snapshot": subject,
        "user_id": "u",
        "conversation_id": "c",
        "thread_id": tid,
        "thread_generation": 1,
        "interrupt_id": "i",
        "checkpoint_ns": "ns",
    }
    seen = []

    async def prepare(*args, **kwargs):
        seen.append(get_fencing_context())
        raise StaleFencingTokenError()

    service = SimpleNamespace(
        get_application=AsyncMock(return_value=(approval, {})),
        prepare_resume=AsyncMock(side_effect=prepare),
    )
    runtime = AgentRuntime(
        run_limits=RunLimits(10, 2),
        approval_service=service,
        v7_repository=AsyncMock(),
        scope_resolver=lambda _: frozenset(),
    )
    runtime._graph = object()
    runtime._v7.ensure_and_acquire_lease = AsyncMock(return_value=ctx)
    runtime._v7.release_lease_safely = AsyncMock()
    runtime._inspect_refund_checkpoint = AsyncMock(
        return_value=SimpleNamespace(
            kind="pending",
            bound=True,
            child=SimpleNamespace(values={"model_call_usage": {}, "run_usage": {}}),
        )
    )
    with pytest.raises(RuntimeRequestError) as exc:
        await runtime.resume_approval(ApprovalReference("a"), actor=ApprovalActor("actor"))
    assert exc.value.code == "state_unavailable"
    assert seen == [ctx]
    runtime._v7.release_lease_safely.assert_awaited_once_with(ctx)
    assert tid not in runtime._claims and get_fencing_context() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["decide", "resume", "reject", "prepare"])
@pytest.mark.parametrize("v7", [True, False])
async def test_business_services_fencing_and_v11_compatibility(operation, v7, monkeypatch):
    from unittest.mock import MagicMock

    from app.domain.refunds import MockRefundService, OriginalRefundCall, RefundBusinessContext
    from app.infrastructure.fenced_checkpoint import MissingFencingContextError
    from app.workflows.approvals import ApprovalActor, ApprovalService

    tid, task = str(uuid4()), str(uuid4())
    call = OriginalRefundCall("call", "refund_order", "1", {"order_id": "o"}, {"order_id": "o"})
    business = RefundBusinessContext(
        "u",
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
    cursor = MagicMock()
    cursor.execute = AsyncMock()
    legacy_approval = {
        "application_id": uuid4(),
        "subject_snapshot": {"x": 1},
        "subject_digest": "d",
        "decision": "APPROVED",
        "checkpoint_id": "cp",
        "checkpoint_ns": "n",
        "interrupt_id": "i",
    }
    if operation in ("decide", "resume"):
        rows = (
            [{"thread_generation": 1}]
            if v7
            else [
                legacy_approval,
                {
                    "session_thread": "t",
                    "thread_id": "t",
                    "task_id": "x",
                    "workflow_id": "x",
                    "args_digest": "d",
                    "canonical_args": {},
                },
            ]
        )
    elif operation == "reject":
        rows = [
            {"order_id": "o"},
            {"order_id": "o"},
            {"thread_generation": 1} if v7 else {"status": "REJECTED", "rejection_code": "denied"},
        ]
    else:
        rows = [
            {"payment_status": "paid", "is_refunded": False, "amount": 10, "currency": "USD"},
            {"thread_id": __import__("uuid").UUID(tid)},
            None,
            {"v7": v7},
            {"status": "PENDING"},
        ]
    cursor.fetchone = AsyncMock(side_effect=rows + [{"db_now": datetime.now(UTC)}])
    conn = MagicMock()
    conn.cursor.return_value.__aenter__ = AsyncMock(return_value=cursor)
    conn.cursor.return_value.__aexit__ = AsyncMock(return_value=False)
    conn.transaction.return_value.__aenter__ = AsyncMock()
    conn.transaction.return_value.__aexit__ = AsyncMock(return_value=False)
    pool = MagicMock()
    pool.connection.return_value.__aenter__ = AsyncMock(return_value=conn)
    pool.connection.return_value.__aexit__ = AsyncMock(return_value=False)
    approval, refund = ApprovalService(pool), MockRefundService(pool)
    if not v7:
        monkeypatch.setattr("app.workflows.approvals.application_subject", lambda _: {"x": 1})
        monkeypatch.setattr("app.workflows.approvals.canonical_digest", lambda _: "d")
        monkeypatch.setattr("app.domain.refunds._check_context", lambda *args: None)
        monkeypatch.setattr("app.domain.refunds._application_view", lambda row: row)

    async def invoke():
        if operation == "decide":
            return await approval.decide(
                str(uuid4()),
                actor=ApprovalActor("a"),
                decision="APPROVED",
                expected_subject_digest="d",
            )
        if operation == "resume":
            return await approval.prepare_resume(str(uuid4()), interrupt_id="i", checkpoint_ns="n")
        if operation == "reject":
            return await refund.reject_application(context=business, reason_code="denied")
        return await refund.prepare_application(context=business, original_call=call)

    if v7:
        with pytest.raises(MissingFencingContextError):
            await invoke()
    else:
        result = await invoke()
        assert result["decision" if operation in ("decide", "resume") else "status"] == (
            "APPROVED"
            if operation in ("decide", "resume")
            else "REJECTED"
            if operation == "reject"
            else "PENDING"
        )
        if operation == "prepare":
            assert any(
                "INSERT INTO refund_requests" in str(c) for c in cursor.execute.await_args_list
            )
