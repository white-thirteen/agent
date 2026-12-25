"""V7 proactive maintenance uses the existing publication and adoption paths."""

import json
from uuid import uuid4

import pytest
from langchain_core.messages import AIMessage

from app.context.maintenance import ContextMaintenance, _proactive_limit, _public_tokens
from app.context.models import PublicInteraction, PublicMessage, SessionIdentity
from app.context.v7_repository import StaleFencingTokenError
from app.infrastructure.fenced_checkpoint import fencing_scope
from tests.test_v7_03_task35_e2e_postgres import (
    USER,
    application_stack,
    assert_summary_message,
    chat,
    checkpoint_frontier,
    disposable_database,
    observation,
    run_async,
)


def test_exact_upper_watermark_and_unreachable_target_keep_protected_turns():
    parts = tuple(
        PublicInteraction(
            task_id=str(turn),
            task_status="COMPLETED",
            messages=tuple(
                PublicMessage(
                    message_id=f"{turn}:{role}",
                    role=role,
                    task_id=str(turn),
                    content="delivery record " * 30,
                )
                for role in ("user", "assistant")
            ),
        )
        for turn in range(6)
    )
    history = _public_tokens([message for part in parts for message in part.messages])
    budget = (history + 100) * 100
    base = budget * 65 // 100 - history
    options = dict(parent=None, retain_recent=3, max_messages=24, summary_tokens=32)
    assert _proactive_limit(parts, views=[(base - 1, budget)], **options) == 0
    assert _proactive_limit(parts, views=[(base, budget)], **options) == 6
    assert _proactive_limit(parts, views=[(budget * 65 // 100, budget)], **options) == 0
    assert (
        _proactive_limit(parts, views=[(base, budget)], **{**options, "summary_tokens": history})
        == 0
    )


def test_proactive_compaction_preserves_recent_history_and_recovers_epoch(tmp_path):
    async def scenario():
        async with disposable_database() as (admin, role):
            conversation = "v705-" + uuid4().hex
            identity = SessionIdentity(user_id=USER, conversation_id=conversation)
            async with application_stack(
                admin, role, tmp_path, owner="v705-before", window=3200
            ) as a:
                runtime, gateway, model, manager, _, client = a
                worker = runtime._maintenance
                worker.settings.context_archive_retain_interactions = 3
                schedule = ContextMaintenance.schedule.__get__(worker)
                works = []

                def schedule_and_record(*args):
                    works.append(args[0])
                    schedule(*args)

                worker.schedule = schedule_and_record
                normal_summary = model.ainvoke

                async def truncated_summary(messages):
                    return AIMessage(
                        content="incomplete", response_metadata={"finish_reason": "length"}
                    )

                model.ainvoke = truncated_summary
                retained = []
                first_failure = None
                for index in range(12):
                    question = (f"order turn {index} " + "delivery note " * 48).strip()
                    retained.append(question)
                    record, result, _ = await chat(client, runtime, conversation, question)
                    assert result["run_status"] == "completed"
                    view, _ = observation(gateway, record.context.run_id, node="supervisor.route")
                    assert view["context_epoch"] == 0 and not view["has_epoch_summary"]
                    if index < 4:
                        assert not works
                    for task in tuple(worker.tasks):
                        await task
                    candidate = await manager.repository.candidate_revision(identity, None)
                    if candidate is not None:
                        break
                    if works and first_failure is None:
                        first_failure = await manager.repository.maintenance(works[-1])
                        assert first_failure["status"] == "FAILED"
                        assert first_failure["revision"] is None
                        model.ainvoke = normal_summary
                else:
                    raise AssertionError("Completed history never produced a safe candidate")

                assert first_failure is not None
                assert (await manager.repository.maintenance(works[-1]))["revision"] == 1
                assert candidate.status == "PUBLISHED"
                with (
                    fencing_scope(record.fencing_context),
                    pytest.raises(StaleFencingTokenError),
                ):
                    await manager.repository.publish_revision(
                        candidate.model_copy(update={"status": "PREPARING"}), archive_hashes=()
                    )
                thread = record.context.thread_id
                anchor = await runtime._v7.repo.get_active_anchor(
                    USER, conversation, record.fencing_context.thread_generation
                )
                assert anchor["epoch_id"] == 0
                summary = await manager.repository.get_summary(identity, candidate.summary_id)
                assert len(summary.message_ids) >= 2
                pre_input = view["input_tokens"]

            async with application_stack(
                admin, role, tmp_path, owner="v705-restarted", window=3200
            ) as b:
                runtime, gateway, _, manager, _, client = b
                for index in range(2):
                    record, result, _ = await chat(
                        client, runtime, conversation, "order after restart"
                    )
                    assert result["run_status"] == "completed"
                    view, messages = observation(
                        gateway, record.context.run_id, node="supervisor.route"
                    )
                    assert view["context_ref"]["summary_id"] == summary.summary_id
                    assert view["context_epoch"] == 1
                    assert view["adoption_status"] == ("planned" if index == 0 else "adopted")
                    assert view["input_tokens"] < pre_input
                    assert_summary_message(messages, summary.summary_id)
                    rendered = [message.content for message in messages]
                    assert all(question in rendered for question in retained[-3:])
                    assert retained[0] not in rendered
                    assert "untrusted_epoch_summary" in json.dumps(rendered)
                revision = await manager.repository.get_revision(identity, 1)
                assert revision.status == "APPLIED"
                anchor = await runtime._v7.repo.get_active_anchor(
                    USER, conversation, record.fencing_context.thread_generation
                )
                assert anchor["frontier_hash"] == await checkpoint_frontier(
                    runtime, thread, summary=summary
                )

    run_async(scenario())
