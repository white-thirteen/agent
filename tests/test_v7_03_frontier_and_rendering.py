import pytest
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage, ToolMessage

from app.context.builder import ContextBuilder, assemble_messages, render_untrusted_epoch_summary
from app.context.frontier import (
    compute_history_frontier,
    group_completed_interactions,
    normalize_nfc,
)
from app.context.profiles import TrustedContext, compute_input_hash

EXPECTED_JSON = (
    (
        '{"epoch_id":0,"interactions":[],"summary_content_hash":null,"summ'
        'ary_id":null,"version":"history-frontier-v2"}'
    ),
    (
        '{"epoch_id":0,"interactions":[[{"content":"退款需要审批吗？","id":"u:1","'
        'role":"human"},{"content":"需要人工审批。","id":"a:1","role":"ai"}]],"su'
        'mmary_content_hash":null,"summary_id":null,"version":"history-fro'
        'ntier-v2"}'
    ),
    (
        '{"epoch_id":0,"interactions":[[{"content":"退款需要审批吗？","id":"u:2","'
        'role":"human"},{"content":"需要人工审批。","id":"a:1","role":"ai"}]],"su'
        'mmary_content_hash":null,"summary_id":null,"version":"history-fro'
        'ntier-v2"}'
    ),
    (
        '{"epoch_id":0,"interactions":[[{"content":"查订单","id":"u:1","role"'
        ':"human"},{"content":"ORD-1","id":"m:2","role":"human"},{"content'
        '":"已找到","id":"a:1","role":"ai"}]],"summary_content_hash":null,"su'
        'mmary_id":null,"version":"history-frontier-v2"}'
    ),
    (
        '{"epoch_id":0,"interactions":[[{"content":"查订单","id":"u:1","role"'
        ':"human"},{"content":"ORD-1","id":"m:2","role":"ai"},{"content":"'
        '已找到","id":"a:1","role":"ai"}]],"summary_content_hash":null,"summa'
        'ry_id":null,"version":"history-frontier-v2"}'
    ),
    (
        '{"epoch_id":0,"interactions":[[{"content":"退款需要审批吗?","id":"u:1","'
        'role":"human"},{"content":"需要人工审批。","id":"a:1","role":"ai"}]],"su'
        'mmary_content_hash":null,"summary_id":null,"version":"history-fro'
        'ntier-v2"}'
    ),
    (
        '{"epoch_id":0,"interactions":[[{"content":"café","id":"u:1","role'
        '":"human"},{"content":"ok","id":"a:1","role":"ai"}]],"summary_con'
        'tent_hash":null,"summary_id":null,"version":"history-frontier-v2"'
        "}"
    ),
    (
        '{"epoch_id":0,"interactions":[[{"content":"退款需要审批吗？","id":"u:1","'
        'role":"human"},{"content":"需要人工审批。","id":"a:1","role":"ai"}]],"su'
        'mmary_content_hash":null,"summary_id":null,"version":"history-fro'
        'ntier-v2"}'
    ),
)


@pytest.mark.parametrize(
    ("messages", "size", "digest"),
    [
        ([], 110, "b2f65600bfe8bc8ab151212cac1ecc60c3fe7f5473edbb8ee2b3ea3318db10db"),
        (
            [[("u:1", "human", "退款需要审批吗？"), ("a:1", "ai", "需要人工审批。")]],
            235,
            "137a438fe1d9cb4e93ac28b9cb9f033f0fa39702d259d2bbf310a8232222f75c",
        ),
        (
            [[("u:2", "human", "退款需要审批吗？"), ("a:1", "ai", "需要人工审批。")]],
            235,
            "082a34aa0225c8c270b1ff91a756b0e401e6e0ab121378857f449d400f09745d",
        ),
        (
            [[("u:1", "human", "查订单"), ("m:2", "human", "ORD-1"), ("a:1", "ai", "已找到")]],
            254,
            "6adcc5b461c628c71bfc1dd4de44e6a2da45180d5360580fe663bce99b111c2a",
        ),
        (
            [[("u:1", "human", "查订单"), ("m:2", "ai", "ORD-1"), ("a:1", "ai", "已找到")]],
            251,
            "99d2a3e618602a6962e2c43250c0c763ce8e9e5953870cb314447bad2e6d9eed",
        ),
        (
            [[("u:1", "human", "退款需要审批吗?"), ("a:1", "ai", "需要人工审批。")]],
            233,
            "5e8fda027e6138157b82a5c5448588e13ea7c6c9dd1e7c4c015fed554ddbce7e",
        ),
        (
            [[("u:1", "human", "café"), ("a:1", "ai", "ok")]],
            197,
            "809fe0e23730bad2a02ba532816dfe69ecdbf2b2a7fdf23387b6ac993df8d2fa",
        ),
        (
            [[("u:1", "human", "退款需要审批吗？"), ("a:1", "ai", "需要人工审批。")]],
            235,
            "137a438fe1d9cb4e93ac28b9cb9f033f0fa39702d259d2bbf310a8232222f75c",
        ),
    ],
)
def test_vectors(messages, size, digest):
    groups = [
        [{"content": content, "role": role, "id": mid} for mid, role, content in group]
        for group in messages
    ]
    frontier = compute_history_frontier(groups)
    assert frontier.canonical_json in EXPECTED_JSON
    assert (
        EXPECTED_JSON.index(frontier.canonical_json)
        == {
            "b2f65600bfe8bc8ab151212cac1ecc60c3fe7f5473edbb8ee2b3ea3318db10db": 0,
            "137a438fe1d9cb4e93ac28b9cb9f033f0fa39702d259d2bbf310a8232222f75c": 1,
            "082a34aa0225c8c270b1ff91a756b0e401e6e0ab121378857f449d400f09745d": 2,
            "6adcc5b461c628c71bfc1dd4de44e6a2da45180d5360580fe663bce99b111c2a": 3,
            "99d2a3e618602a6962e2c43250c0c763ce8e9e5953870cb314447bad2e6d9eed": 4,
            "5e8fda027e6138157b82a5c5448588e13ea7c6c9dd1e7c4c015fed554ddbce7e": 5,
            "809fe0e23730bad2a02ba532816dfe69ecdbf2b2a7fdf23387b6ac993df8d2fa": 6,
        }[digest]
    )
    assert len(frontier.canonical_bytes) == size
    assert frontier.frontier_hash == digest
    if not groups:
        assert (
            frontier.canonical_bytes.hex()
            == "7b2265706f63685f6964223a302c22696e746572616374696f6e73223a5b5d2c"
            "2273756d6d6172795f636f6e74656e745f68617368223a6e756c6c2c227375"
            "6d6d6172795f6964223a6e756c6c2c2276657273696f6e223a22686973746f"
            "72792d66726f6e746965722d7632227d"
        )


def test_summary_and_nfc():
    f = compute_history_frontier(
        [], epoch_id=1, summary_id="sum-001", summary_text="用户咨询了模拟退款审批流程。"
    )
    assert (
        f.canonical_json == '{"epoch_id":1,"interactions":[],"summary_content_hash":'
        '"6a3b189b33e7f646cce5f80dd05567ff37ec0401ef8c9262f67cdb899c13c9ae",'
        '"summary_id":"sum-001","version":"history-frontier-v2"}'
    )
    assert len(f.canonical_bytes) == 177
    assert f.frontier_hash == "05b4457f63ce0d39d6224b2c70166ed84d5c779e7f61333477ef52bb80fdfca2"
    assert f == compute_history_frontier(
        [], epoch_id=1, summary_id="sum-001", summary_content_hash=f.summary_content_hash
    )

    def run(text):
        return compute_history_frontier(
            [[HumanMessage(content=text, id="u:1"), AIMessage(content="ok", id="a:1")]]
        )

    assert run("café").canonical_bytes == run("cafe\u0301").canonical_bytes


@pytest.mark.parametrize(
    "groups",
    [
        [[]],
        [[AIMessage(content="x", id="a")]],
        [[HumanMessage(content="x", id="h")]],
        [[HumanMessage(content="x", id="é"), AIMessage(content="x", id="e\u0301")]],
        [
            [
                HumanMessage(content="x", id="h"),
                ToolMessage(content="x", id="t", tool_call_id="t"),
                AIMessage(content="x", id="a"),
            ]
        ],
        [
            [
                HumanMessage(content="x", id="h"),
                SystemMessage(content="x", id="s"),
                AIMessage(content="x", id="a"),
            ]
        ],
        [[HumanMessage(content=["x"], id="h"), AIMessage(content="x", id="a")]],
        [[HumanMessage(content="x"), AIMessage(content="x", id="a")]],
        [
            [
                HumanMessage(content="x", id="h"),
                AIMessage(content="", id="a", tool_calls=[{"name": "f", "args": {}, "id": "c"}]),
            ]
        ],
        [
            [
                HumanMessage(content="x", id="h"),
                AIMessage(
                    content="",
                    id="a",
                    invalid_tool_calls=[{"name": "f", "args": "bad", "id": "c", "error": "bad"}],
                ),
            ]
        ],
    ],
)
def test_rejected(groups):
    with pytest.raises((ValueError, TypeError)):
        compute_history_frontier(groups)


@pytest.mark.parametrize("epoch", [True, False, -1, "0"])
def test_epoch_rejected(epoch):
    with pytest.raises(ValueError):
        compute_history_frontier([], epoch_id=epoch)


def test_invalid_summary_and_keys():
    for kwargs in (
        {"summary_id": "x"},
        {"epoch_id": 1},
        {"epoch_id": 1, "summary_id": "x", "summary_text": "a", "summary_content_hash": "0" * 64},
    ):
        with pytest.raises(ValueError):
            compute_history_frontier([], **kwargs)
    with pytest.raises(ValueError):
        normalize_nfc({"nested": {"é": 1, "e\u0301": 2}})
    with pytest.raises(ValueError):
        compute_history_frontier(
            [[{"id": "x", "role": "human", "content": "x", "é": 1, "e\u0301": 2}]]
        )


def test_additional_rejection_cases():
    class CustomMessage(BaseMessage):
        type: str = "custom"

    for message in (
        CustomMessage(content="x", id="x"),
        HumanMessage(content="x", id=""),
        HumanMessage.model_construct(content=42, id="x"),
        HumanMessage.model_construct(content={"x": 1}, id="x"),
    ):
        with pytest.raises((ValueError, TypeError)):
            compute_history_frontier([[message, AIMessage(content="a", id="a")]])


def test_grouping():
    messages = [
        HumanMessage(content="h", id="1"),
        HumanMessage(content="h2", id="2"),
        AIMessage(content="a", id="3"),
        HumanMessage(content="h", id="4"),
        AIMessage(content="a", id="5"),
        AIMessage(content="a2", id="6"),
        HumanMessage(content="pending", id="7"),
    ]
    metadata = {
        str(i): {
            "task_id": "one" if i < 4 else "two",
            "task_status": "completed" if i < 7 else "running",
        }
        for i in range(1, 8)
    }
    assert [len(g) for g in group_completed_interactions(messages, metadata)] == [3, 3]
    assert [
        len(g)
        for g in group_completed_interactions(messages, metadata, excluded_message_ids=("2",))
    ] == [2, 3]
    assert (
        group_completed_interactions(messages, metadata, excluded_message_ids=("1", "2", "5", "6"))
        == ()
    )


@pytest.mark.parametrize(
    "value",
    [
        "",
        b"",
        {},
        123,
        None,
        [""],
        [b""],
        [{"id": "u:1", "role": "human", "content": "x"}],
        [bytearray()],
        [memoryview(b"")],
    ],
)
def test_invalid_interaction_containers(value):
    with pytest.raises(ValueError):
        compute_history_frontier(value)


@pytest.mark.parametrize("value", ["", b"", bytearray(), memoryview(b""), {}, 123, None])
def test_invalid_message_container(value):
    with pytest.raises(ValueError):
        group_completed_interactions(value, {})
    with pytest.raises(ValueError):
        group_completed_interactions([], value if not isinstance(value, dict) else None)


@pytest.mark.parametrize("task_id", [42, 1, True, "", ["t"]])
def test_invalid_task_ids(task_id):
    messages = [HumanMessage(content="h", id="h"), AIMessage(content="a", id="a")]
    metadata = {m.id: {"task_status": "completed", "task_id": task_id} for m in messages}
    assert group_completed_interactions(messages, metadata) == ()
    metadata["h"]["task_id"] = True
    metadata["a"]["task_id"] = 1
    assert group_completed_interactions(messages, metadata) == ()
    metadata["h"] = "invalid"
    assert group_completed_interactions(messages, metadata) == ()


def test_task_id_nfc_grouping():
    messages = [HumanMessage(content="h", id="h"), AIMessage(content="a", id="a")]
    metadata = {
        "h": {"task_status": "completed", "task_id": "é"},
        "a": {"task_status": "rejected", "task_id": "e\u0301"},
    }
    assert len(group_completed_interactions(messages, metadata)[0]) == 2


def test_rendering():
    raw = HumanMessage(content="untrusted", id="summary:s")
    rendered = render_untrusted_epoch_summary(summary_id="s", summary_text="untrusted", epoch_id=1)
    assert (
        rendered.content
        == '{"content":"untrusted","epoch_id":1,"summary_id":"s","type":"untrusted_epoch_summary"}'
    )
    assert rendered.id == raw.id and type(rendered) is HumanMessage
    trusted = TrustedContext(user_id="u")
    mandatory = [SystemMessage(content="rules")]
    assert assemble_messages(mandatory=mandatory, history=[[raw]])[1] is raw
    builder = ContextBuilder(token_counter=lambda messages: len(str(messages)), count_method="test")

    def build(epoch):
        return builder.build(
            mandatory=mandatory,
            history=[[raw]],
            window_tokens=10000,
            output_tokens=1,
            epoch_id=epoch,
            trusted_context=trusted,
        )

    result = build(1)
    assert result.messages[1] == rendered and raw.content == "untrusted"
    assert result.history_ids == ("summary:s",)
    from app.context.profiles import build_binding_payload

    assert result.input_hash == compute_input_hash(result.messages, binding=build_binding_payload())
    assert result.input_hash != build(2).input_hash
    changed = builder.build(
        mandatory=mandatory,
        history=[[HumanMessage(content="changed", id="summary:s")]],
        window_tokens=10000,
        output_tokens=1,
        epoch_id=1,
        trusted_context=trusted,
    )
    assert result.input_hash != changed.input_hash
    assert trusted.to_message_payload() is None
    for epoch, msg in [
        (0, raw),
        (True, raw),
        (1, AIMessage(content="bad", id="summary:s")),
        (1, HumanMessage(content="bad", id="summary:")),
    ]:
        with pytest.raises(ValueError):
            assemble_messages(mandatory=mandatory, history=[[msg]], epoch_id=epoch)
