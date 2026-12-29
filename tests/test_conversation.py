"""conversation 模块单测：追加顺序、角色、副本隔离、块入库、token 估算。"""

import json

from codepulse.conversation import Conversation
from codepulse.llm import ThinkingBlock, ToolUseBlock


def test_alternating_roles_and_order():
    c = Conversation()
    c.add_user("hi")
    c.add_assistant("hello")
    c.add_user("how are you")
    msgs = c.messages()
    assert [m.role for m in msgs] == ["user", "assistant", "user"]
    assert [m.content for m in msgs] == ["hi", "hello", "how are you"]


def test_messages_returns_copy():
    c = Conversation()
    c.add_user("hi")
    snapshot = c.messages()
    snapshot.append(object())  # 改副本不能影响内部状态
    assert len(c.messages()) == 1

    c.add_assistant("hello")
    assert len(c.messages()) == 2


def test_fresh_conversation_is_empty():
    assert Conversation().messages() == []


def test_add_assistant_with_blocks():
    c = Conversation()
    c.add_assistant(
        "好的",
        tool_uses=[ToolUseBlock(tool_use_id="t1", name="read", input={"path": "a.py"})],
        thinking_blocks=[ThinkingBlock(thinking="想想", signature="sig==")],
    )
    m = c.messages()[0]
    assert m.tool_uses[0].name == "read"
    assert m.thinking_blocks[0].signature == "sig=="


def test_add_tool_result_is_user_message():
    c = Conversation()
    c.add_assistant("查一下", tool_uses=[ToolUseBlock("t1", "read", {})])
    c.add_tool_result("t1", "文件内容")
    msgs = c.messages()
    assert msgs[-1].role == "user"
    assert msgs[-1].tool_results[0].tool_use_id == "t1"


def test_estimate_tokens_cold_start():
    c = Conversation()
    c.add_user("hello world " * 350)  # 4200 字符 → 约 1200 tokens
    estimate = c.estimate_tokens()
    assert 1000 < estimate < 1400


def test_estimate_tokens_with_anchor():
    c = Conversation()
    c.update_usage(1000)  # 锚点：上一轮真实 input 1000 tokens
    before = c.estimate_tokens()
    assert before == 1000  # 无新增内容时等于锚点
    c.add_user("追加一句话")  # 新增少量内容
    after = c.estimate_tokens()
    assert 1000 <= after < 1100  # 锚点 + 少量增量


def test_message_chars_takes_the_larger_protocol_view():
    """跨协议续答时估算口径不能偏小：取 items 与 blocks 两种视角的较大值。

    OpenAI Responses 只发 response_items；anthropic / chat-completions 按
    content + tool_uses + thinking_blocks 组装。同一条 assistant 消息可能两者都有。
    """
    from codepulse.conversation import _message_chars

    long_text = "很长的回复" * 50
    c = Conversation()
    c.add_assistant(
        long_text,
        tool_uses=[ToolUseBlock("tu_1", "read", {"path": "a" * 200}, "{}")],
        thinking_blocks=[ThinkingBlock("思考" * 100, "sig")],
        response_items=[{"type": "function_call", "name": "read", "arguments": "{}"}],
    )
    message = c.history[0]
    blocks_view = len(long_text) + len('{"path": "' + "a" * 200 + '"}') + len("思考" * 100) + len("sig")

    assert _message_chars(message) >= blocks_view        # 绝不低估 anthropic 口径
    assert _message_chars(message) >= sum(len(json.dumps(i, ensure_ascii=False)) for i in message.response_items)


def test_message_chars_without_response_items_is_unchanged():
    """没有 Responses items 的消息（anthropic / chat-completions 生成）口径不变。"""
    from codepulse.conversation import _message_chars

    c = Conversation()
    c.add_user("你好")
    c.add_assistant("回复", tool_uses=[ToolUseBlock("tu_1", "run", {"command": "ls"}, "{}")])
    assert _message_chars(c.history[0]) == len("你好")
    assert _message_chars(c.history[1]) == len("回复") + len('{"command": "ls"}')


def test_units_are_incremental_and_invalidate_on_replacement():
    """上下文总量按 append 增量维护；整表替换（加载/压缩）后必须重算。"""
    from codepulse.conversation import _message_units

    c = Conversation()
    for index in range(40):
        c.add_user(f"问题 {index} " * 20)
        c.add_assistant(f"回答 {index} " * 60)
    expected = sum(_message_units(m) for m in c.history)
    assert c.units() == expected
    assert c.estimate_tokens() == expected

    c.add_user("再补一句")
    expected += _message_units(c.history[-1])
    assert c.units() == expected, "append 后缓存要跟着加，而不是留到下次重扫"

    c.replace_messages(c.history[:2])
    assert c.units() == sum(_message_units(m) for m in c.history)


def test_units_hit_does_not_rescan_a_long_history():
    """命中缓存后连读 200 次也要远快于一次全量扫描（切换会话就靠这个）。"""
    from time import perf_counter

    c = Conversation()
    for _index in range(400):
        c.add_user("问题" * 50)
        c.add_assistant("回答" * 100)
    total = c.units()
    started = perf_counter()
    for _ in range(200):
        assert c.estimate_tokens() == total
    assert perf_counter() - started < 0.2


def test_unit_breakdown_matches_units_and_single_source():
    """四类拆分与总量同口径（含 thinking+signature、每图预留、工具参数 JSON）。"""
    from codepulse.llm import ImageBlock

    c = Conversation()
    c.add_user("问题" * 50, images=[ImageBlock("image/png", "AAAA", "p.png")])
    c.add_assistant("回答", tool_uses=[ToolUseBlock("t1", "write", {"path": "a.txt"})],
                    thinking_blocks=[ThinkingBlock("想法", "sig")])
    c.add_tool_result("t1", "结果")
    text, thinking, tool, attach = c.unit_breakdown()
    assert thinking > 0 and tool > 0 and attach >= 1_500
    assert text + thinking + tool + attach == c.units()
    # 与 units() 共用缓存：追加后增量可见，不必重扫
    c.add_user("补充")
    text2, _t2, _tl2, _a2 = c.unit_breakdown()
    assert text2 > text


def test_unit_breakdown_response_items_do_not_inflate_parts():
    """response_items 只参与总量取 max（协议载荷），不进四类分项。"""
    from codepulse.conversation import text_units

    c = Conversation()
    c.add_assistant("正文", response_items=[{"type": "message", "content": "很长" * 200}])
    units = c.units()
    text, _thinking, _tool, _attach = c.unit_breakdown()
    assert text == text_units("正文")
    assert units >= text
