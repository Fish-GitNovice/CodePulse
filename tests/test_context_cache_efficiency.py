"""缓存与预算效率的回归测试。

覆盖四个省钱点：

1. Anthropic 协议的动态上下文（环境快照、模式提醒）必须落在缓存断点**之后**
   的 user 消息尾部——放进 system 会让每轮变化打断整条历史前缀；
2. 固定思考预算必须给正文留余量，不能让思考吃满 max_tokens 导致整轮作废；
3. 摘要输入里的工具数据逐条截断，最贵的单请求不被大工具输出撑爆；
4. 记忆索引按 mtime 缓存：内容没变时逐字节复用同一份字符串。
"""

from __future__ import annotations

import os
from types import SimpleNamespace

from codepulse.compact.const import SUMMARY_TOOL_SNIPPET_CHARS
from codepulse.compact.manager import ContextManager, _summary_snippet, _summary_text, keep_start
from codepulse.compact.state import new_session_runtime
from codepulse.config import ProviderConfig, provider_mapping
from codepulse.conversation import Conversation, text_units
from codepulse.llm import Message, ToolResultBlock, ToolUseBlock, summary_provider_for
from codepulse.llm.anthropic_provider import (
    _append_context_tail,
    _fixed_thinking_budget,
    _mark_last_user_tail_for_cache,
)


# ── 1. 动态上下文在缓存断点之后 ──────────────────────────────


def test_context_rides_after_breakpoint_on_text_user():
    messages = [{"role": "user", "content": "问题"}]
    _mark_last_user_tail_for_cache(messages)
    _append_context_tail(messages, "运行环境：…")
    blocks = messages[0]["content"]
    assert blocks[0]["cache_control"] == {"type": "ephemeral"}
    assert blocks[1] == {"type": "text", "text": "运行环境：…"}


def test_context_rides_after_breakpoint_on_tool_result_user():
    messages = [{"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "t1", "content": "结果一"},
        {"type": "tool_result", "tool_use_id": "t2", "content": "结果二"},
    ]}]
    _mark_last_user_tail_for_cache(messages)
    _append_context_tail(messages, "提醒")
    blocks = messages[0]["content"]
    assert blocks[-1] == {"type": "text", "text": "提醒"}          # 上下文在最后
    assert blocks[-2]["cache_control"] == {"type": "ephemeral"}    # 断点在它之前
    assert blocks[0].get("cache_control") is None


def test_context_appends_new_user_message_when_history_has_none():
    messages = [{"role": "assistant", "content": "hi"}]
    _append_context_tail(messages, "ctx")
    assert messages[-1] == {"role": "user", "content": [{"type": "text", "text": "ctx"}]}


def test_context_appends_new_user_message_after_trailing_assistant_repair():
    messages = [
        {"role": "user", "content": "完成任务"},
        {"role": "assistant", "content": [{"type": "text", "text": "正在继续完成剩余步骤。"}]},
    ]
    _mark_last_user_tail_for_cache(messages)
    _append_context_tail(messages, "续跑提醒")
    assert messages[-1] == {"role": "user", "content": [{"type": "text", "text": "续跑提醒"}]}
    assert messages[0]["content"][0]["cache_control"] == {"type": "ephemeral"}


# ── 2. 固定思考预算给正文留余量 ──────────────────────────────


def test_fixed_thinking_budget_keeps_half_for_the_answer():
    assert _fixed_thinking_budget(4096) == 2048
    assert _fixed_thinking_budget(8192) == 4096
    assert _fixed_thinking_budget(2048) == 1024
    assert _fixed_thinking_budget(1025) == 1024  # 保底 1024，且仍小于 max_tokens


def test_fixed_thinking_budget_always_below_max_tokens():
    for max_tokens in (1025, 2048, 4096, 8192, 65536, 131072):
        assert _fixed_thinking_budget(max_tokens) < max_tokens


# ── 3. 摘要输入里的工具数据截断 ──────────────────────────────


def test_summary_snippet_keeps_short_text_verbatim():
    assert _summary_snippet("正常输出") == "正常输出"
    boundary = "x" * SUMMARY_TOOL_SNIPPET_CHARS
    assert _summary_snippet(boundary) == boundary


def test_summary_snippet_truncates_long_text():
    original = "y" * (SUMMARY_TOOL_SNIPPET_CHARS * 3)
    snippet = _summary_snippet(original)
    assert len(snippet) < len(original)
    assert "已截断" in snippet
    assert snippet.startswith("yyyy")


def test_summary_text_truncates_tool_payloads_only():
    big = "z" * (SUMMARY_TOOL_SNIPPET_CHARS * 3)
    messages = [
        Message("user", "用户意图保持完整"),
        Message("assistant", "", tool_uses=[ToolUseBlock("t1", "write", {"content": big})]),
        Message("user", "", tool_results=[ToolResultBlock("t1", big)]),
    ]
    text = _summary_text(messages)
    assert "用户意图保持完整" in text              # 用户消息不截断
    assert len(text) < len(big) + 200             # 工具数据没有全文进输入
    assert text.count("已截断") == 2              # tool_use 参数与 tool_result 各截一次


# ── 4. 记忆索引快照缓存 ──────────────────────────────────────


def test_memory_reminder_reuses_snapshot_until_file_changes(tmp_path):
    from codepulse.memory.manager import MemoryManager

    memory_dir = tmp_path / ".codepulse" / "memory"
    memory_dir.mkdir(parents=True)
    index = memory_dir / "MEMORY.md"
    index.write_text("- 第一版", encoding="utf-8")
    manager = MemoryManager(tmp_path, user_dir=tmp_path / "user-memory")

    first = manager.build_system_reminder(preview=True)
    assert "第一版" in first
    assert manager.build_system_reminder(preview=True) is first  # 未变化：复用同一份字符串

    index.write_text("- 第二版", encoding="utf-8")
    stat = index.stat()
    # 显式推进 mtime：不依赖文件系统时间戳精度。
    os.utime(index, ns=(stat.st_mtime_ns + 1_000_000_000,) * 2)
    second = manager.build_system_reminder(preview=True)
    assert "第二版" in second
    assert second != first


# ── 5. CJK 感知的 token 估算 ─────────────────────────────────


def test_text_units_weights_cjk_heavier_than_ascii():
    assert text_units("") == 0
    assert text_units("abcdefghij") == 2          # ASCII 仍按约 3.5 字符/token
    assert text_units("你好世界") == 4            # CJK 每字约 1 token
    assert text_units("你好 world") == 2 + text_units(" world")
    assert text_units("这是一段很长的中文内容") == 11


def test_estimate_tokens_anchors_on_usage_and_projects_cjk_delta():
    conv = Conversation()
    conv.add_user("这是一段很长的中文历史，token 密度远高于英文。")
    assert conv.estimate_tokens() == text_units(conv.history[0].content)  # 无锚点按单位直估
    conv.update_usage(1_000, 100, input_includes_cache=True)
    before = conv.estimate_tokens()
    conv.add_user("又一段中文增量")
    assert conv.estimate_tokens() - before == text_units("又一段中文增量")


# ── 6. 摘要模型路由 ──────────────────────────────────────────


def test_summary_provider_unset_or_same_model_returns_none():
    assert summary_provider_for(ProviderConfig("t", "openai-compat", "k", "m1")) is None
    assert summary_provider_for(
        ProviderConfig("t", "openai-compat", "k", "m1", summary_model="m1")
    ) is None


def test_summary_provider_swaps_model_and_keeps_connection():
    cfg = ProviderConfig("t", "openai-compat", "k", "m1",
                         base_url="https://example.test/v1", summary_model="m2")
    provider = summary_provider_for(cfg)
    assert provider is not None and provider.model == "m2"


def test_config_roundtrips_summary_model_only_when_set():
    data = provider_mapping(ProviderConfig("t", "openai-compat", "k", "m1", summary_model="m2"))
    assert data["summary_model"] == "m2"
    assert "summary_model" not in provider_mapping(ProviderConfig("t", "openai-compat", "k", "m1"))


def test_context_manager_routes_summary_to_dedicated_provider(tmp_path):
    provider = SimpleNamespace(context_window=1_000)
    summary = SimpleNamespace(context_window=1_000)
    manager = ContextManager(provider, new_session_runtime(tmp_path), summary_provider=summary)
    assert manager.summary_provider is summary
    fallback = ContextManager(provider, new_session_runtime(tmp_path))
    assert fallback.summary_provider is provider


# ── 7. keep_start 的 CJK 口径 ────────────────────────────────


def test_keep_start_reaches_recent_minimum_with_fewer_cjk_messages():
    cjk = [Message("user", "汉" * 2_000) for _ in range(200)]
    ascii_messages = [Message("user", "a" * 2_000) for _ in range(200)]
    assert keep_start(cjk) > keep_start(ascii_messages)
