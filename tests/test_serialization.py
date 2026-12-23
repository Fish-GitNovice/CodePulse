"""serialization 单测：三套协议格式的核心规则。"""

import pytest

from codepulse.llm import Message, ThinkingBlock, ToolResultBlock, ToolUseBlock
from codepulse.llm.serialization import (
    build_anthropic_messages,
    build_chat_completion_messages,
    build_openai_input,
)


def test_anthropic_plain_user_text():
    out = build_anthropic_messages([Message("user", "hi")])
    assert out == [{"role": "user", "content": "hi"}]


@pytest.mark.parametrize('serialize', [build_anthropic_messages, build_chat_completion_messages, build_openai_input])
def test_failure_details_are_local_metadata_and_do_not_replace_generated_text(serialize):
    import json
    messages = [Message('user', 'continue'), Message('assistant', 'preserved output',
                turn_status='failed', turn_error='Free quota exhausted; local failure details')]
    payload = json.dumps(serialize(messages), ensure_ascii=False)
    assert 'preserved output' in payload
    assert 'Free quota exhausted' not in payload
    assert 'turn_error' not in payload and 'turn_status' not in payload


def test_anthropic_merges_consecutive_user_text():
    out = build_anthropic_messages([Message("user", "a"), Message("user", "b")])
    assert out == [{"role": "user", "content": "a\nb"}]


def test_anthropic_no_merge_across_assistant():
    out = build_anthropic_messages(
        [Message("user", "a"), Message("assistant", "b"), Message("user", "c")]
    )
    assert [m["role"] for m in out] == ["user", "assistant", "user"]


def test_anthropic_merge_user_text_after_tool_results():
    tool_msg = Message("user", "", tool_results=[ToolResultBlock("t1", "结果")])
    out = build_anthropic_messages([tool_msg, Message("user", "追问")])
    assert out[0]["content"][0]["type"] == "tool_result"
    assert len(out) == 1 and out[0]["content"][1] == {"type": "text", "text": "追问"}


def test_anthropic_assistant_block_order_and_signature():
    m = Message(
        "assistant",
        "正文",
        tool_uses=[ToolUseBlock("t1", "read", {"path": "a.py"})],
        thinking_blocks=[ThinkingBlock("想想", "sig==")],
    )
    out = build_anthropic_messages([m])
    blocks = out[0]["content"]
    assert [b["type"] for b in blocks] == ["thinking", "text", "tool_use"]
    assert blocks[0]["signature"] == "sig=="  # 签名原样保留
    assert blocks[2]["input"] == {"path": "a.py"}


def test_openai_input_function_call_items():
    m = Message(
        "assistant",
        "",
        tool_uses=[ToolUseBlock("t1", "read", {"path": "a.py"})],
    )
    out = build_openai_input([m])
    assert out == [{
        "type": "function_call",
        "name": "read",
        "call_id": "t1",
        "arguments": '{"path": "a.py"}',
    }]


def test_openai_input_function_call_output():
    m = Message("user", "", tool_results=[ToolResultBlock("t1", "内容")])
    out = build_openai_input([m])
    assert out == [{"type": "function_call_output", "call_id": "t1", "output": "内容"}]


def test_chat_completion_tool_calls_embedded():
    m = Message(
        "assistant",
        "",
        tool_uses=[ToolUseBlock("t1", "read", {"path": "a.py"})],
        thinking_blocks=[ThinkingBlock("想想", "sig==")],
    )
    out = build_chat_completion_messages([m])
    assert out[0]["role"] == "assistant"
    assert out[0]["tool_calls"][0]["function"]["name"] == "read"
    assert "thinking" not in out[0]  # thinking 块跳过


def test_chat_completion_tool_result_is_tool_role():
    m = Message("user", "", tool_results=[ToolResultBlock("t1", "内容")])
    out = build_chat_completion_messages([m])
    assert out == [{"role": "tool", "tool_call_id": "t1", "content": "内容"}]
@pytest.mark.parametrize("protocol", ["anthropic", "responses", "chat"])
def test_user_image_and_persisted_file_context(protocol):
    from codepulse.llm import ImageBlock, Message
    from codepulse.llm.serialization import build_anthropic_messages, build_openai_input, build_chat_completion_messages
    message = Message("user", "看这张图", images=[ImageBlock("image/png", "YWJj", "截图.png")],
                      attachment_context="附件中的需求")
    builders = {"anthropic": build_anthropic_messages, "responses": build_openai_input,
                "chat": build_chat_completion_messages}
    content = builders[protocol]([message])[0]["content"]
    assert "附件中的需求" in content[0]["text"]
    if protocol == "anthropic":
        assert content[1]["source"] == {"type": "base64", "media_type": "image/png", "data": "YWJj"}
    elif protocol == "responses":
        assert content[1] == {"type": "input_image", "image_url": "data:image/png;base64,YWJj"}
    else:
        assert content[1] == {"type": "image_url", "image_url": {"url": "data:image/png;base64,YWJj"}}


def test_thinking_only_assistant_message_is_skipped_in_wire_serialization():
    """Interrupted/failed thinking-only assistant turns must not emit content=None without tool_calls."""
    thinking_only = Message(
        "assistant",
        "",
        thinking_blocks=[ThinkingBlock("先检查草坪渲染", "sig==")],
    )
    history = [Message("user", "看下截图"), thinking_only, Message("user", "这种")]

    chat_out = build_chat_completion_messages(history, include_reasoning=True)
    assert chat_out == [
        {"role": "user", "content": "看下截图"},
        {"role": "user", "content": "这种"},
    ]

    anthropic_out = build_anthropic_messages(history, include_unsigned_thinking=True)
    assert anthropic_out == [{"role": "user", "content": "看下截图\n这种"}]

    responses_out = build_openai_input(history)
    assert responses_out == [
        {"role": "user", "content": "看下截图"},
        {"role": "user", "content": "这种"},
    ]


def test_empty_user_shell_and_reasoning_only_response_items_are_skipped():
    from codepulse.llm.serialization import sanitize_request_messages

    history = [
        Message("user", ""),
        Message("user", "真正的问题"),
        Message("assistant", "", response_items=[{"type": "reasoning", "id": "rs-1"}]),
        Message("user", "追问"),
    ]
    assert build_chat_completion_messages(history) == [
        {"role": "user", "content": "真正的问题"},
        {"role": "user", "content": "追问"},
    ]
    assert build_anthropic_messages(history) == [{"role": "user", "content": "真正的问题\n追问"}]
    assert build_openai_input(history) == [
        {"role": "user", "content": "真正的问题"},
        {"role": "user", "content": "追问"},
    ]
    assert sanitize_request_messages(history) == [
        Message("user", "真正的问题"),
        Message("user", "追问"),
    ]


def test_sanitize_request_messages_repairs_dangling_and_orphan_tool_chains():
    from codepulse.llm.serialization import sanitize_request_messages

    valid = [
        Message("user", "go"),
        Message("assistant", "", tool_uses=[ToolUseBlock("t1", "read", {}), ToolUseBlock("t2", "read", {})]),
        Message("user", "", tool_results=[ToolResultBlock("t1", "ok")]),
        Message("user", "", tool_results=[ToolResultBlock("t2", "ok2")]),
    ]
    assert sanitize_request_messages(valid) is valid

    broken = [
        Message("user", "", tool_results=[ToolResultBlock("orphan", "stale")]),
        Message("assistant", "", tool_uses=[ToolUseBlock("c1", "read", {}), ToolUseBlock("c2", "edit", {})]),
        Message("user", "", tool_results=[ToolResultBlock("c1", "partial"), ToolResultBlock("c1", "dup")]),
        Message("assistant", "", thinking_blocks=[ThinkingBlock("interrupted thinking")]),
        Message("user", "继续"),
    ]
    repaired = sanitize_request_messages(broken)
    assert len(repaired) == 3
    assert repaired[0].role == "assistant"
    assert repaired[1].role == "user"
    assert [r.tool_use_id for r in repaired[1].tool_results] == ["c1", "c2"]
    assert repaired[1].tool_results[1].is_error is True
    assert repaired[2].role == "user" and repaired[2].content == "继续"


def test_whitespace_only_and_consecutive_assistants_are_normalized():
    from codepulse.llm.serialization import sanitize_request_messages

    history = [
        Message("user", "hi"),
        Message("assistant", " \n\t ", thinking_blocks=[ThinkingBlock("thought", "sig")]),
        Message("assistant", "第一段", thinking_blocks=[ThinkingBlock("t1", "s1")]),
        Message("user", "  \n "),
        Message("assistant", "第二段", thinking_blocks=[ThinkingBlock("t2", "s2")]),
    ]
    sanitized = sanitize_request_messages(history)
    assert [m.content for m in sanitized] == ["hi", "第一段", "第二段"]

    anthropic_out = build_anthropic_messages(sanitized)
    assert [m["role"] for m in anthropic_out] == ["user", "assistant"]
    assert [b["type"] for b in anthropic_out[1]["content"]] == ["thinking", "text", "thinking", "text"]

    chat_out = build_chat_completion_messages(history, include_reasoning=True)
    assert [m["content"] for m in chat_out] == ["hi", "第一段", "第二段"]


def test_chat_completion_groups_parallel_tool_images_with_filenames():
    from codepulse.llm import ImageBlock

    msg = Message(
        "user", "",
        tool_results=[
            ToolResultBlock("c1", "ok1", image=ImageBlock("image/png", "AA==", "1280x800-state.png")),
            ToolResultBlock("c2", "ok2", image=ImageBlock("image/png", "BB==", "390x844-state.png")),
        ],
    )
    out = build_chat_completion_messages([msg])
    assert [m["role"] for m in out] == ["tool", "tool", "user"]
    parts = out[2]["content"]
    assert len(parts) == 4
    assert "c1" in parts[0]["text"] and "1280x800-state.png" in parts[0]["text"]
    assert parts[1]["image_url"]["url"] == "data:image/png;base64,AA=="
    assert "c2" in parts[2]["text"] and "390x844-state.png" in parts[2]["text"]
    assert parts[3]["image_url"]["url"] == "data:image/png;base64,BB=="




