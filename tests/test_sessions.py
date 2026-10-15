"""sessions 模块单测：序列化往返（含签名）、倒序排列、标题提取、坏文件容错。"""

import json

from codepulse.conversation import Conversation
from codepulse.llm import ThinkingBlock, ToolUseBlock
from codepulse.sessions import (
    delete_session,
    list_sessions,
    load_session,
    new_session_id,
    rename_session,
    export_session,
    save_session,
    time_ago,
    title_from_messages,
)


def _make_conversation() -> Conversation:
    c = Conversation()
    c.add_user("帮我看看这个仓库")
    c.add_assistant(
        "我先读一下文件",
        tool_uses=[ToolUseBlock("tu_1", "read_file", {"path": "README.md"}, '{"path": "README.md"}')],
        thinking_blocks=[ThinkingBlock(thinking="需要先看结构", signature="sig-abc")],
    )
    c.add_tool_result("tu_1", "# CodePulse", is_error=False)
    c.add_assistant("这是一个终端 Agent 项目")
    return c


def test_round_trip_preserves_everything(tmp_path):
    c = _make_conversation()
    meta = save_session(str(tmp_path), "s1", c, model="gpt-5.5", provider="liwang")
    assert meta.message_count == 4
    assert meta.title == "帮我看看这个仓库"

    loaded_meta, loaded = load_session(str(tmp_path), "s1")
    assert loaded_meta.model == "gpt-5.5"
    assert [m.role for m in loaded.messages()] == [m.role for m in c.messages()]
    # 思考块签名必须原样回来（anthropic 协议的续传凭据）
    assert loaded.messages()[1].thinking_blocks[0].signature == "sig-abc"
    assert loaded.messages()[1].tool_uses[0].input == {"path": "README.md"}
    assert loaded.messages()[2].tool_results[0].content == "# CodePulse"
    assert loaded.messages()[3].content == "这是一个终端 Agent 项目"


def test_list_sessions_sorted_newest_first(tmp_path):
    save_session(str(tmp_path), "old", Conversation(), title="旧会话")
    save_session(str(tmp_path), "new", Conversation(), title="新会话")
    # 手动把 old 的 updated_at 拨回一小时前
    path = tmp_path / ".codepulse" / "sessions" / "old" / "conversation.jsonl"
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["ts"] -= 3600
    path.write_text(json.dumps(payload) + "\n", encoding="utf-8")

    metas = list_sessions(str(tmp_path))
    assert [m.session_id for m in metas] == ["new", "old"]


def test_corrupted_session_file_is_skipped(tmp_path):
    save_session(str(tmp_path), "good", Conversation(), title="好会话")
    bad = tmp_path / ".codepulse" / "sessions" / "bad.json"
    bad.write_text("{不是 JSON", encoding="utf-8")

    metas = list_sessions(str(tmp_path))
    assert [m.session_id for m in metas] == ["good"]


def test_title_from_first_user_message_and_truncation():
    assert title_from_messages([]) == "未命名会话"
    long = "很长的消息" * 50
    title = title_from_messages([type("M", (), {"role": "user", "content": long})()])
    assert title.endswith("…") and len(title) <= 81


def test_delete_session(tmp_path):
    save_session(str(tmp_path), "gone", Conversation())
    assert delete_session(str(tmp_path), "gone") is True
    assert list_sessions(str(tmp_path)) == []
    assert delete_session(str(tmp_path), "gone") is False


def test_rename_persists_after_the_next_saved_reply_and_exports_both_formats(tmp_path):
    conversation = _make_conversation()
    save_session(str(tmp_path), "named", conversation)
    assert rename_session(tmp_path, "named", "  我的 天气 对话  ") == "我的 天气 对话"
    conversation.add_user("第二个问题")
    save_session(str(tmp_path), "named", conversation)
    meta, loaded = load_session(str(tmp_path), "named")
    assert meta.title == "我的 天气 对话"
    assert loaded.history[-1].content == "第二个问题"
    markdown = tmp_path / "conversation.md"
    json_path = tmp_path / "conversation-export.json"
    export_session(tmp_path, "named", markdown)
    export_session(tmp_path, "named", json_path, format="json")
    assert "# 我的 天气 对话" in markdown.read_text(encoding="utf-8")
    assert "## 你" in markdown.read_text(encoding="utf-8")
    assert "## CodePulse" in markdown.read_text(encoding="utf-8")
    exported = json.loads(json_path.read_text(encoding="utf-8"))
    assert exported["title"] == meta.title
    assert exported["messages"][1]["thinking_blocks"][0]["signature"] == "sig-abc"
    assert exported["messages"][-1]["content"] == "第二个问题"
    assert list_sessions(str(tmp_path))[0].title == meta.title


def test_rename_of_jsonl_session_uses_sidecar_and_deletion_removes_it(tmp_path):
    from codepulse.sessions import Writer
    with Writer(tmp_path, "historic") as writer:
        writer.append(_make_conversation().history[0])
    assert rename_session(tmp_path, "historic", "历史记录") == "历史记录"
    assert load_session(str(tmp_path), "historic")[0].title == "历史记录"
    assert list_sessions(str(tmp_path))[0].title == "历史记录"
    assert delete_session(str(tmp_path), "historic")
    assert list_sessions(str(tmp_path)) == []


def test_export_does_not_overwrite_the_session_store(tmp_path):
    import pytest
    conversation = _make_conversation()
    save_session(str(tmp_path), "source", conversation)
    from codepulse.sessions import get_session_file_path
    archive = get_session_file_path(tmp_path, "source").parent.parent / "source.json"
    with pytest.raises(ValueError, match="之外"):
        export_session(tmp_path, "source", archive, format="json")
    assert load_session(str(tmp_path), "source")[0].title == "帮我看看这个仓库"


def test_new_session_id_unique_and_sorted_prefix():
    a, b = new_session_id(), new_session_id()
    assert a != b
    assert a[:8].isdigit()  # YYYYMMDD 前缀，文件名天然按创建时间排序


def test_time_ago_buckets():
    import time

    now = time.time()
    assert time_ago(now) == "刚刚"
    assert time_ago(now - 30) == "30 秒前"
    assert time_ago(now - 120) == "2 分钟前"
    assert time_ago(now - 7200) == "2 小时前"
    assert time_ago(now - 172800) == "2 天前"


def test_legacy_json_count_matches_load_session(tmp_path):
    """同一个 .json 会话：列表里的 message_count 必须等于恢复后的条数。

    孤儿工具结果会被 `rebuild_from_session` 剔除，两边口径必须一致——
    以前 list_sessions 直接数原始条数，于是列表说 3 条、打开只有 2 条。
    """
    directory = tmp_path / ".codepulse" / "sessions"
    directory.mkdir(parents=True)
    payload = {
        "id": "legacy1",
        "title": "旧会话",
        "updated_at": 1_700_000_000.0,
        "model": "m",
        "provider": "p",
        "messages": [
            {"role": "user", "content": "问题"},
            # 孤儿 tool_result：没有对应的 tool_use 声明
            {"role": "user", "content": "", "tool_results": [
                {"tool_use_id": "tu_orphan", "content": "结果", "is_error": False},
            ]},
            {"role": "assistant", "content": "回答"},
        ],
    }
    (directory / "legacy1.json").write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    listed = {meta.session_id: meta for meta in list_sessions(str(tmp_path))}
    meta, conversation = load_session(str(tmp_path), "legacy1")

    assert "legacy1" in listed
    assert listed["legacy1"].message_count == meta.message_count == len(conversation.history)
    assert meta.message_count == 2                     # 孤儿 tool_result 被剔除


def test_legacy_json_with_only_orphans_reports_zero(tmp_path):
    """只有孤儿工具结果的会话：列表里也要报 0，而不是原始条数 1。"""
    directory = tmp_path / ".codepulse" / "sessions"
    directory.mkdir(parents=True)
    payload = {
        "id": "onlyorphans",
        "title": "空壳",
        "updated_at": 1_700_000_000.0,
        "messages": [
            {"role": "user", "content": "", "tool_results": [
                {"tool_use_id": "tu_x", "content": "结果", "is_error": False},
            ]},
        ],
    }
    (directory / "onlyorphans.json").write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    listed = {meta.session_id: meta for meta in list_sessions(str(tmp_path))}
    meta, conversation = load_session(str(tmp_path), "onlyorphans")
    assert listed["onlyorphans"].message_count == meta.message_count == 0
    assert conversation.history == []
