"""sessions 模块单测：序列化往返（含签名）、倒序排列、标题提取、坏文件容错。"""

import json
import sys

import pytest

import codepulse.sessions as sessions_module
from codepulse.conversation import Conversation
from codepulse.llm import Message, ThinkingBlock, ToolUseBlock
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
        tool_uses=[ToolUseBlock("tu_1", "read", {"path": "README.md"}, '{"path": "README.md"}')],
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


def test_list_sessions_reuses_unchanged_metadata_and_invalidates_on_changes(tmp_path, monkeypatch):
    save_session(str(tmp_path), "cached", _make_conversation())
    original = sessions_module._scan_jsonl_meta
    scans = []

    def counted_scan(path, session_id):
        scans.append(session_id)
        return original(path, session_id)

    monkeypatch.setattr(sessions_module, "_scan_jsonl_meta", counted_scan)
    # 打开/保存时已经把摘要写进磁盘缓存：列表刷新不必再整档扫描。
    assert list_sessions(str(tmp_path))[0].message_count == 4
    assert list_sessions(str(tmp_path))[0].message_count == 4
    assert scans == []

    rename_session(tmp_path, "cached", "新标题")
    assert list_sessions(str(tmp_path))[0].title == "新标题"
    assert scans == []

    with sessions_module.Writer(tmp_path, "cached") as writer:
        writer.append(Message("user", "下一轮"))
    # 追加式变化只重放新增尾部，仍然不需要整档扫描。
    assert list_sessions(str(tmp_path))[0].message_count == 5
    assert scans == []

    current = load_session(str(tmp_path), "cached")[0]
    legacy = tmp_path / ".codepulse" / "sessions" / "cached.json"
    legacy.write_text(json.dumps({
        "id": "cached", "title": "较新的旧档", "updated_at": current.updated_at + 1,
        "messages": [{"role": "user", "content": "旧档内容"}],
    }, ensure_ascii=False), encoding="utf-8")
    # 旧格式备份比 JSONL 新：沿用旧档案的标题，但也不重扫 JSONL。
    assert list_sessions(str(tmp_path))[0].title == "较新的旧档"
    assert scans == []


def test_streamed_listing_matches_full_load_after_replacements_and_tool_chains(tmp_path):
    from codepulse.sessions import get_session_file_path

    path = get_session_file_path(tmp_path, "streamed")
    path.parent.mkdir(parents=True)
    rows = [
        {"type": "snapshot", "title": "保存的标题", "ts": 1, "model": "first", "messages": [
            {"role": "user", "content": "最初的问题"},
            {"role": "assistant", "content": "回答"},
        ]},
        {"role": "user", "content": "后续问题", "ts": 2},
        {"type": "compact", "ts": 3, "model": "latest", "messages": [
            {"role": "user", "content": "压缩摘要"},
            {"role": "assistant", "content": "", "tool_uses": [
                {"tool_use_id": "call-1", "name": "read", "input": {}},
            ]},
        ]},
        {"role": "user", "content": "", "tool_results": [
            {"tool_use_id": "call-1", "content": "结果"},
        ], "ts": 4},
        {"role": "user", "content": "", "tool_results": [
            {"tool_use_id": "orphan", "content": "孤儿结果"},
        ], "ts": 5},
        {"role": "assistant", "content": "完成", "ts": 6},
        {"type": "snapshot", "title": "坏记录不能覆盖标题", "ts": 7, "messages": [
            {"role": "invalid", "content": "bad"},
        ]},
    ]
    path.write_text("\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n", encoding="utf-8")
    listed = list_sessions(str(tmp_path))[0]
    loaded, _ = load_session(str(tmp_path), "streamed")
    assert listed == loaded
    assert listed.message_count == 4
    assert listed.title == "保存的标题"
    assert listed.model == "latest"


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


@pytest.mark.skipif(sys.platform != "win32", reason="POSIX 允许删除仍被打开的文件")
def test_delete_session_cannot_win_against_its_own_open_writer(tmp_path):
    """会话档案被 Writer 常开时删不掉：重试只兜瞬时占用，句柄得由持有者先关。

    这是「无法删除刚聊完的会话」的存储层事实。桌面端的修复是在删除前先
    ``SessionController.close()`` 放掉 writer，不是在这里加大重试次数。
    """
    from codepulse.sessions import Writer, get_session_file_path

    writer = Writer(tmp_path, "busy")
    writer.mark_created()
    archive = get_session_file_path(tmp_path, "busy")
    with pytest.raises(PermissionError):
        delete_session(str(tmp_path), "busy")
    assert archive.exists()
    writer.close()
    assert delete_session(str(tmp_path), "busy") is True
    assert not archive.parent.exists()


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
    assert time_ago(now - 30) == "刚刚"
    assert time_ago(now - 59) == "刚刚"
    assert time_ago(now - 60) == "1 分钟前"
    assert time_ago(now - 120) == "2 分钟前"
    assert time_ago(now - 7200) == "2 小时前"
    assert time_ago(now - 90000) == "昨天"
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


# ── 档案变化：追加只重放尾部，改写才整档重扫 ─────────────────
#
# 侧栏的列表缓存按**文件指纹**失效，而活跃会话每写一条消息指纹就变一次。
# 两层应对：磁盘缓存记下「解析到哪个字节」，追加式变化只重放新增尾部；
# `live=` 则进一步用内存摘要跳过所有解析（见 `_LAST_META`）。


def _scan_spy(monkeypatch):
    """记录 `_scan_jsonl_meta` 被调用的会话 id。"""
    scanned = []
    original = sessions_module._scan_jsonl_meta
    monkeypatch.setattr(
        sessions_module, "_scan_jsonl_meta",
        lambda path, session_id: (scanned.append(session_id), original(path, session_id))[1])
    return scanned


def _append_raw_message(tmp_path, session_id):
    """模拟一轮回复落盘：指纹改变，但内容只是在尾部追加。"""
    archive = sessions_module.get_session_file_path(str(tmp_path), session_id)
    with archive.open("a", encoding="utf-8") as handle:
        handle.write('{"role": "assistant", "content": "新回复"}\n')


def _rewrite_raw_archive(tmp_path, session_id):
    """模拟档案被原地改写（非追加）：缓存的位置校验必然失败。"""
    archive = sessions_module.get_session_file_path(str(tmp_path), session_id)
    archive.write_text(
        '{"type": "snapshot", "title": "重写的标题", "ts": 42, '
        '"messages": [{"role": "user", "content": "重写后的问题"}]}\n',
        encoding="utf-8")


def test_an_appended_archive_replays_only_the_tail(tmp_path, monkeypatch):
    """追加式变化不整档重扫：磁盘缓存只重放新增的尾部记录。"""
    conversation = _make_conversation()
    save_session(str(tmp_path), "chat", conversation, title="原始标题")
    list_sessions(str(tmp_path))
    scanned = _scan_spy(monkeypatch)

    _append_raw_message(tmp_path, "chat")
    listed = list_sessions(str(tmp_path))

    assert scanned == [], "追加式变化不该触发整档扫描"
    meta = next(m for m in listed if m.session_id == "chat")
    assert meta.message_count == len(conversation.messages()) + 1
    assert meta.title == "原始标题"


def _link_directory(target, link) -> bool:
    """把 ``link`` 指向 ``target``：Windows 用 junction（不需要特权），其余用符号链接。"""
    try:
        if sys.platform == "win32":
            import _winapi

            _winapi.CreateJunction(str(target), str(link))
        else:
            link.symlink_to(target, target_is_directory=True)
    except OSError:
        return False
    return True


def test_listing_skips_session_dirs_linked_from_outside(tmp_path):
    """会话目录里指向外部的链接（junction / 符号链接）不能被列出来。

    列表改用目录扫描带回的属性判定，不再逐条 ``Path.resolve()``；实现换了，
    「不跟着链接走出项目」的防护口径不能跟着松。
    """
    project, outside = tmp_path / "project", tmp_path / "outside"
    save_session(str(project), "real0001", _make_conversation())
    save_session(str(outside), "linked01", _make_conversation())
    link = sessions_module.sessions_dir(str(project)) / "linked01"
    if not _link_directory(sessions_module.sessions_dir(str(outside)) / "linked01", link):
        pytest.skip("当前系统创建不了目录链接")
    try:
        listed = [meta.session_id for meta in list_sessions(str(project))]
    finally:
        # 只摘掉链接本身，不动它指向的目录。
        link.rmdir()

    assert listed == ["real0001"]


def test_a_rewritten_archive_is_rescanned(tmp_path, monkeypatch):
    """对照：档案被原地改写（非追加）时，位置校验不过，必须退回整档重扫。"""
    conversation = _make_conversation()
    save_session(str(tmp_path), "chat", conversation, title="原始标题")
    list_sessions(str(tmp_path))
    scanned = _scan_spy(monkeypatch)

    _rewrite_raw_archive(tmp_path, "chat")
    listed = list_sessions(str(tmp_path))

    assert scanned == ["chat"], "改写过的档案必须重新扫描"
    meta = next(m for m in listed if m.session_id == "chat")
    assert meta.message_count == 1
    # 改名存在 metadata.json 里，覆盖优先级高于快照内的标题
    assert meta.title == "原始标题"


def test_a_live_session_is_summarised_without_rescanning(tmp_path, monkeypatch):
    conversation = _make_conversation()
    save_session(str(tmp_path), "chat", conversation, title="原始标题")
    list_sessions(str(tmp_path))
    scanned = _scan_spy(monkeypatch)

    _append_raw_message(tmp_path, "chat")
    listed = list_sessions(str(tmp_path), live={"chat": conversation.messages()})

    assert scanned == [], "开着的会话不该再被重扫"
    meta = next(m for m in listed if m.session_id == "chat")
    # 标题等字段沿用上一次完整扫描的结果（改名走 metadata.json，不会丢）
    assert meta.title == "原始标题"
    # 会变的两个字段来自内存
    assert meta.message_count == len(conversation.messages())


def test_a_live_session_keeps_a_renamed_title(tmp_path):
    """改名存在 metadata.json 里，覆盖后仍要显示改名后的标题。"""
    conversation = _make_conversation()
    save_session(str(tmp_path), "chat", conversation, title="原始标题")
    rename_session(tmp_path, "chat", "改过的标题")
    list_sessions(str(tmp_path))

    listed = list_sessions(str(tmp_path), live={"chat": conversation.messages()})
    assert next(m for m in listed if m.session_id == "chat").title == "改过的标题"


def test_a_renamed_live_session_updates_without_a_cold_listing(tmp_path):
    """开着的会话改名，侧栏这一行要立刻变——不能等下一次冷列表把它扫回来。"""
    conversation = _make_conversation()
    save_session(str(tmp_path), "chat", conversation, title="原始标题")
    live = {"chat": conversation.messages()}
    assert next(m for m in list_sessions(str(tmp_path), live=live) if m.session_id == "chat").title == "原始标题"

    rename_session(tmp_path, "chat", "改过的标题")

    assert next(m for m in list_sessions(str(tmp_path), live=live) if m.session_id == "chat").title == "改过的标题"


def test_a_live_session_is_renamed_by_its_first_message(tmp_path):
    """空壳会话发出第一条消息后，侧栏标题要跟着换掉「未命名会话」。

    空壳会话第一次被列出时档案里还没有消息，摘要缓存记下的是「未命名会话」；
    之后它一直走 `live=` 分支，标题再没有机会重算——用户看到的就是顶栏写着第一
    句话、左栏还挂着「未命名会话」。
    """
    with sessions_module.Writer(str(tmp_path), "chat") as writer:
        writer.mark_created()
    assert next(m for m in list_sessions(str(tmp_path)) if m.session_id == "chat").title == "未命名会话"

    conversation = Conversation()
    conversation.add_user("你好呀")
    with sessions_module.Writer(str(tmp_path), "chat") as writer:
        writer.append(conversation.messages()[0])
    live = {"chat": conversation.messages()}

    listed = list_sessions(str(tmp_path), live=live)
    assert next(m for m in listed if m.session_id == "chat").title == "你好呀"
    # 冷列表与热列表口径一致，重启后也不会变回去
    assert next(m for m in list_sessions(str(tmp_path)) if m.session_id == "chat").title == "你好呀"


def test_first_screen_probe_reads_only_the_tail(tmp_path, monkeypatch):
    """首屏探针只读文件尾部：一次窗口就够，绝不把整档解析一遍。

    探针跑在界面线程上，而它要回答的问题只关于**最新**那几条记录。以前这里从
    头流式扫完整档，等于在 `load_session` 之前先预演一次全量解析。
    """
    from codepulse.history_window import history_window_start, record_display_chars

    conversation = Conversation()
    for index in range(400):
        conversation.add_user(f"问题 {index}：" + "正文" * 300)
        conversation.add_assistant("回答" + "正文" * 300)
    save_session(str(tmp_path), "long", conversation, title="long")
    # `save_session` 落的是一个整档快照（单行）；真实使用里后续每轮都是逐条追加，
    # 探针要读的正是这些可切的尾部记录。
    archive = sessions_module.get_session_file_path(str(tmp_path), "long")
    tail = Conversation()
    with archive.open("a", encoding="utf-8") as handle:
        for index in range(100):
            if index % 2 == 0:
                tail.add_user("尾" * 300)
            else:
                tail.add_assistant("尾" * 300)
            handle.write(json.dumps(
                {"role": "user" if index % 2 == 0 else "assistant", "content": "尾" * 300},
                ensure_ascii=False) + "\n")
    size = archive.stat().st_size
    assert size > sessions_module._PROBE_WINDOW_BYTES * 4

    windows = []
    original = sessions_module._probe_tail

    def probe(path, records, window):
        windows.append(window)
        return original(path, records, window)

    monkeypatch.setattr(sessions_module, "_probe_tail", probe)
    work = sessions_module.first_screen_work(str(tmp_path), "long", records=48)

    assert windows == [sessions_module._PROBE_WINDOW_BYTES], "尾部一次就读够了，不该扩窗"
    # 与"整档扫描 + 同一套预算"对同一批尾部记录的结果一致。
    window = history_window_start(tail.history, len(tail.history), record_limit=48)
    assert work == sum(record_display_chars(m) for m in tail.history[window:]) == 48 * 300


def test_first_screen_probe_skips_corrupt_tail_records(tmp_path):
    """探针对尾部坏行与整档加载同口径：跳过，不炸。

    崩溃残尾（半行/非法消息）是本项目明确承认会发生的事；旧实现的探针只兜
    OSError，一条坏记录就让打开会话的前置探针抛 ValueError，档案本身却能
    正常加载——同一个文件「能打开、探针炸」。
    """
    conversation = Conversation()
    conversation.add_user("好的最后一条")
    save_session(str(tmp_path), "corrupt", conversation, title="corrupt")
    archive = sessions_module.get_session_file_path(str(tmp_path), "corrupt")
    with archive.open("a", encoding="utf-8") as handle:
        handle.write('{"role": "assistant", "content": "正常倒数第二条"}\n')
        handle.write('{"role": "user", "content": ""}\n')      # 空消息：_valid_message 会 raise
        handle.write('{"role": "bogus", "content": "x"}\n')    # 非法 role：同上
        handle.write('半行截断')                                # 崩溃残尾：无换行结尾
    tail = sessions_module._probe_tail(archive, 10, archive.stat().st_size)
    assert [message.content for message in tail] == ["好的最后一条", "正常倒数第二条"]


def test_first_screen_probe_keeps_the_newest_snapshot_reset(tmp_path, monkeypatch):
    """窗口里出现快照记录时仍要整块重置：压缩后的会话只按压缩后的内容计价。"""
    from codepulse.history_window import record_display_chars

    conversation = Conversation()
    for index in range(300):
        conversation.add_user(f"旧问题 {index}：" + "旧" * 300)
        conversation.add_assistant("旧回答" + "旧" * 300)
    save_session(str(tmp_path), "compacted", conversation, title="压缩前")

    compacted = Conversation()
    compacted.add_user("压缩后的问题")
    compacted.add_assistant("压缩后的回答")
    archive = sessions_module.get_session_file_path(str(tmp_path), "compacted")
    with archive.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(
            {"type": "snapshot", "title": "压缩后",
             "messages": [sessions_module._message_to_dict(m) for m in compacted.messages()]},
            ensure_ascii=False) + "\n")

    # 窗口压到最小：探针必须一路扩窗到文件开头，仍然按快照重置后的内容计价。
    monkeypatch.setattr(sessions_module, "_PROBE_WINDOW_BYTES", 256)
    work = sessions_module.first_screen_work(str(tmp_path), "compacted", records=48)
    assert work == sum(record_display_chars(m) for m in compacted.messages())


def test_record_session_model_appends_without_touching_messages(tmp_path):
    """换模型只追加一条 metadata：历史原样，下次打开就是这个模型。"""
    conversation = _make_conversation()
    save_session(str(tmp_path), "picked", conversation, title="会话")

    assert sessions_module.record_session_model(str(tmp_path), "picked", model="model-b", provider="beta")

    meta, loaded = load_session(str(tmp_path), "picked")
    assert (meta.model, meta.provider) == ("model-b", "beta")
    assert [m.content for m in loaded.history] == [m.content for m in conversation.history]
    # 再记一遍同样的模型不重复写（避免每次点都长一行）。
    assert not sessions_module.record_session_model(str(tmp_path), "picked", model="model-b", provider="beta")


def test_record_session_model_ignores_missing_sessions(tmp_path):
    """不能因为点了一下模型就在磁盘上凭空造出空会话。"""
    assert not sessions_module.record_session_model(str(tmp_path), "never-created", model="model-a")
    assert not sessions_module.get_session_file_path(str(tmp_path), "never-created").parent.exists()


def test_record_session_model_survives_a_crashed_tail(tmp_path):
    """崩溃留下的半行先补换行，新记录不能和它粘成一条坏行。"""
    save_session(str(tmp_path), "crashy", _make_conversation(), title="会话")
    archive = sessions_module.get_session_file_path(str(tmp_path), "crashy")
    with archive.open("a", encoding="utf-8") as handle:
        handle.write('{"role": "assistant", "content": "半截')

    assert sessions_module.record_session_model(str(tmp_path), "crashy", model="model-c", provider="gamma")

    meta, loaded = load_session(str(tmp_path), "crashy")
    assert meta.model == "model-c"
    assert loaded.history[0].content == "帮我看看这个仓库"


def test_record_session_model_appends_without_touching_messages(tmp_path):
    """换模型只追加一条 metadata：历史原样，下次打开就是这个模型。"""
    conversation = _make_conversation()
    save_session(str(tmp_path), "picked", conversation, title="会话")

    assert sessions_module.record_session_model(str(tmp_path), "picked", model="model-b", provider="beta")

    meta, loaded = load_session(str(tmp_path), "picked")
    assert (meta.model, meta.provider) == ("model-b", "beta")
    assert [m.content for m in loaded.history] == [m.content for m in conversation.history]
    # 再记一遍同样的模型不重复写（避免每次点都长一行）。
    assert not sessions_module.record_session_model(str(tmp_path), "picked", model="model-b", provider="beta")


def test_record_session_model_ignores_missing_sessions(tmp_path):
    """不能因为点了一下模型就在磁盘上凭空造出空会话。"""
    assert not sessions_module.record_session_model(str(tmp_path), "never-created", model="model-a")
    assert not sessions_module.get_session_file_path(str(tmp_path), "never-created").parent.exists()


def test_record_session_model_survives_a_crashed_tail(tmp_path):
    """崩溃留下的半行先补换行，新记录不能和它粘成一条坏行。"""
    save_session(str(tmp_path), "crashy", _make_conversation(), title="会话")
    archive = sessions_module.get_session_file_path(str(tmp_path), "crashy")
    with archive.open("a", encoding="utf-8") as handle:
        handle.write('{"role": "assistant", "content": "半截')

    assert sessions_module.record_session_model(str(tmp_path), "crashy", model="model-c", provider="gamma")

    meta, loaded = load_session(str(tmp_path), "crashy")
    assert meta.model == "model-c"
    assert loaded.history[0].content == "帮我看看这个仓库"


def test_compact_record_backfills_missing_created_at(tmp_path):
    """旧版本压缩写出的 compact 记录没有 created_at；加载时必须用记录 ts 兜底，
    否则桌面端重放会把上下文摘要那一行画成 "--:--"。"""
    with sessions_module.Writer(str(tmp_path), "stamped") as writer:
        # 直接构造无时间戳的消息，模拟修复前 compact/manager 写出的记录。
        writer.replace_all([Message(role="user", content="<context-summary>\n摘要\n</context-summary>")])

    _, loaded = load_session(str(tmp_path), "stamped")
    assert loaded.history[0].created_at is not None


def test_session_usage_survives_reopen(tmp_path):
    """累计用量随会话保存：重开旧会话时上下文卡片的缓存区还在。

    以前它只活在桌面窗口的内存字段里，重开档案就归零，卡片底部「缓存复用 /
    非缓存输入」整块消失，而上面的百分比是本地估算的、照样有值。
    """
    with sessions_module.Writer(str(tmp_path), "counted") as writer:
        writer.append(Message(role="user", content="你好"))
        writer.save_usage((861_600, 12_000, 119_400, 3_000))

    _, loaded = load_session(str(tmp_path), "counted")
    assert loaded.usage == (861_600, 12_000, 119_400, 3_000)


def test_session_usage_ignores_broken_sidecar(tmp_path):
    """旁挂文件坏了只是没有统计，不能把会话打不开。"""
    with sessions_module.Writer(str(tmp_path), "broken") as writer:
        writer.append(Message(role="user", content="你好"))

    (tmp_path / ".codepulse" / "sessions" / "broken" / "usage.json").write_text(
        '{"usage": ["x", -1]}', encoding="utf-8")
    _, loaded = load_session(str(tmp_path), "broken")
    assert loaded.usage == (0, 0, 0, 0)
    assert loaded.history[0].content == "你好"


def test_session_usage_does_not_touch_archive_fingerprint(tmp_path):
    """写统计不能改 conversation.jsonl 的指纹：档案版本还用来判断会话状态能否复用。"""
    with sessions_module.Writer(str(tmp_path), "steady") as writer:
        writer.append(Message(role="user", content="你好"))
        archive = sessions_module.get_session_file_path(str(tmp_path), "steady")
        before = archive.stat().st_mtime_ns, archive.stat().st_size
        writer.save_usage((10, 20, 30, 40))

    assert (archive.stat().st_mtime_ns, archive.stat().st_size) == before


def test_session_compactions_survive_reopen(tmp_path):
    """压缩次数随会话保存：重开旧会话，「已压缩 N 次」不能归零。"""
    with sessions_module.Writer(str(tmp_path), "compacted") as writer:
        writer.append(Message(role="user", content="你好"))
        writer.save_compactions(2)

    _, loaded = load_session(str(tmp_path), "compacted")
    assert loaded.compactions == 2


def test_compaction_count_and_usage_share_one_sidecar(tmp_path):
    """用量与压缩次数共用一个旁挂文件：写其中一个不能把另一个抹掉。"""
    with sessions_module.Writer(str(tmp_path), "both") as writer:
        writer.append(Message(role="user", content="你好"))
        writer.save_usage((861_600, 12_000, 119_400, 3_000))
        writer.save_compactions(3)
        # 反过来再写一次用量，次数必须还在。
        writer.save_usage((900_000, 13_000, 120_000, 3_500))

    directory = tmp_path / ".codepulse" / "sessions" / "both"
    assert sessions_module.read_usage(directory) == (900_000, 13_000, 120_000, 3_500)
    assert sessions_module.read_compactions(directory) == 3
    _, loaded = load_session(str(tmp_path), "both")
    assert loaded.compactions == 3


def test_compaction_count_ignores_broken_sidecar(tmp_path):
    """旁挂文件坏了只是没有次数，会话照常打得开。"""
    with sessions_module.Writer(str(tmp_path), "brokecount") as writer:
        writer.append(Message(role="user", content="你好"))

    (tmp_path / ".codepulse" / "sessions" / "brokecount" / "usage.json").write_text(
        '{"usage": [1, 2, 3, 4], "compactions": -2}', encoding="utf-8")
    _, loaded = load_session(str(tmp_path), "brokecount")
    assert loaded.compactions == 0
    assert loaded.history[0].content == "你好"


def test_rewind_to_empty_resets_title_and_adopts_next_prompt(tmp_path):
    """回滚到空会话会清掉旧标题，再发新消息后列表和重开都同步为新首句。"""
    with sessions_module.Writer(str(tmp_path), "rewound") as writer:
        writer.mark_created()
        writer.append(Message(role="user", content="创建一个HTML，内容是SVG绘制一个鹈鹕骑自行车的2D动画"))
        writer.append(Message(role="assistant", content="已完成"))
        assert list_sessions(str(tmp_path))[0].title.startswith("创建一个HTML")

        writer.snapshot([], "未命名会话")
        sessions_module.forget_session_meta(str(tmp_path), "rewound")
        assert list_sessions(str(tmp_path))[0].title == "未命名会话"

        next_msg = Message(role="user", content="你好")
        writer.append(next_msg)
        assert list_sessions(str(tmp_path), live={"rewound": [next_msg]})[0].title == "你好"

    meta, loaded = load_session(str(tmp_path), "rewound")
    assert meta.title == "你好"
    assert [m.content for m in loaded.history] == ["你好"]
    assert list_sessions(str(tmp_path))[0].title == "你好"


def test_compact_still_preserves_original_title(tmp_path):
    """上下文压缩写入 compact 记录后，列表和重开仍保留原始首句标题。"""
    with sessions_module.Writer(str(tmp_path), "compact-keep") as writer:
        writer.append(Message(role="user", content="原始首句标题"))
        writer.append(Message(role="assistant", content="原始回答"))
        writer.replace_all([Message(role="user", content="<context-summary>\n摘要内容\n</context-summary>")])

    assert list_sessions(str(tmp_path))[0].title == "原始首句标题"
    assert load_session(str(tmp_path), "compact-keep")[0].title == "原始首句标题"


def test_live_meta_without_archive_builds_complete_meta(tmp_path):
    """未落盘的实时会话在首次列表汇总时不应因缺少 model/provider 而崩溃。"""
    meta = sessions_module._live_meta(
        str(tmp_path),
        "unsaved-live",
        [Message(role="user", content="尚未落盘消息")],
    )
    assert meta.session_id == "unsaved-live"
    assert meta.title == "尚未落盘消息"
    assert meta.message_count == 1
    assert meta.model == ""
    assert meta.provider == ""
    assert meta.explicitly_created is True
