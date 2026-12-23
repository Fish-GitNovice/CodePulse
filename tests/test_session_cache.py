"""session_cache 磁盘解析缓存：命中、失效、删档清缓存、增量重放的一致性。

核心不变量：缓存只是加速层。任何校验不过（档案改写或截断、缓存损坏、格式
版本或数据类签名漂移）都必须静默退回整档解析，且结果与冷解析逐字段一致。
"""

import json
import os
import time
import threading

import codepulse.session_cache as session_cache_module
import codepulse.sessions as sessions_module
from codepulse.conversation import Conversation
from codepulse.llm import Message, ThinkingBlock, ToolUseBlock
from codepulse.sessions import (
    Writer,
    delete_session,
    get_session_file_path,
    list_sessions,
    load_session,
    rename_session,
    save_session,
)


def _store_key(project) -> str:
    """磁盘缓存的键是**会话存储根**（`sessions_dir`，已含客户端作用域），不是工程根。

    两个客户端在同一项目下各有存储根，缓存因此天然分开——键取工程根会让
    桌面端与终端争用同一份缓存条目。
    """
    return str(sessions_module.sessions_dir(project))


def _cache_entry(project, session_id):
    return session_cache_module.entry_dir(_store_key(project), session_id)


def _conversation() -> Conversation:
    c = Conversation()
    c.add_user("第一条问题")
    c.add_assistant(
        "先看下文件",
        tool_uses=[ToolUseBlock("tu_1", "read", {"path": "a.py"}, '{"path": "a.py"}')],
        thinking_blocks=[ThinkingBlock(thinking="想", signature="sig")],
    )
    c.add_tool_result("tu_1", "文件内容", is_error=False)
    c.add_assistant("结论")
    return c


def _feed_spy(monkeypatch):
    """记录每次 `_ArchiveReplay.feed_file` 的 (起始偏移, 消费到字节数)。"""
    feeds: list[tuple[int, int]] = []
    original = sessions_module._ArchiveReplay.feed_file

    def counted(self, path, offset=0):
        consumed = original(self, path, offset)
        feeds.append((offset, consumed))
        return consumed

    monkeypatch.setattr(sessions_module._ArchiveReplay, "feed_file", counted)
    return feeds


def _validation_spy(monkeypatch):
    """记录 `_valid_message` 被调用的次数：缓存命中时应当为零。"""
    calls: list[int] = []
    original = sessions_module._valid_message

    def counted(record):
        calls.append(1)
        return original(record)

    monkeypatch.setattr(sessions_module, "_valid_message", counted)
    return calls


def test_a_cold_parse_writes_the_caches_and_a_warm_load_skips_parsing(tmp_path, monkeypatch):
    save_session(str(tmp_path), "chat", _conversation(), title="原始标题")
    session_cache_module.forget(_store_key(tmp_path), "chat")  # 冷缓存：下一次恢复必须整档解析
    archive = get_session_file_path(tmp_path, "chat")

    feeds = _feed_spy(monkeypatch)
    validations = _validation_spy(monkeypatch)

    cold_meta, cold = load_session(str(tmp_path), "chat")
    size = archive.stat().st_size
    assert feeds == [(0, size)]
    assert validations, "冷解析必须逐条校验消息"
    assert session_cache_module.read(_store_key(tmp_path), "chat", session_cache_module.STATE, archive) is not None
    assert session_cache_module.read(_store_key(tmp_path), "chat", session_cache_module.META, archive) is not None

    feeds.clear()
    validations.clear()
    warm_meta, warm = load_session(str(tmp_path), "chat")
    assert feeds == [] and validations == [], "缓存完全命中时不得重放档案"
    assert warm_meta == cold_meta
    assert [(m.role, m.content) for m in warm.messages()] == [(m.role, m.content) for m in cold.messages()]


def test_an_appended_record_only_replays_the_tail(tmp_path, monkeypatch):
    conversation = _conversation()
    save_session(str(tmp_path), "chat", conversation)
    archive = get_session_file_path(tmp_path, "chat")
    load_session(str(tmp_path), "chat")  # 写缓存
    offset = archive.stat().st_size

    with Writer(tmp_path, "chat") as writer:
        writer.append(Message("assistant", "补充一条"))

    feeds = _feed_spy(monkeypatch)
    meta, loaded = load_session(str(tmp_path), "chat")

    assert feeds == [(offset, archive.stat().st_size)], "追加式变化只回放新增尾部"
    assert meta.message_count == len(conversation.messages()) + 1
    assert loaded.messages()[-1].content == "补充一条"


def test_an_in_place_rewrite_is_caught_by_the_prefix_guard(tmp_path, monkeypatch):
    save_session(str(tmp_path), "chat", _conversation(), title="原始标题")
    load_session(str(tmp_path), "chat")
    archive = get_session_file_path(tmp_path, "chat")
    size = archive.stat().st_size
    text = archive.read_text(encoding="utf-8")
    assert "第一条问题" in text

    archive.write_bytes(text.replace("第一条问题", "另一条问题").encode("utf-8"))
    assert archive.stat().st_size == size, "等长改写：大小指纹兜不住，必须靠前缀摘要"
    stamp = archive.stat().st_mtime_ns + 5_000_000_000
    os.utime(archive, ns=(stamp, stamp))

    feeds = _feed_spy(monkeypatch)
    _meta, loaded = load_session(str(tmp_path), "chat")

    assert feeds == [(0, size)], "前缀被改写必须整档重解析"
    assert loaded.messages()[0].content == "另一条问题"


def test_a_truncated_archive_is_reparsed_from_scratch(tmp_path, monkeypatch):
    save_session(str(tmp_path), "chat", _conversation())
    load_session(str(tmp_path), "chat")
    archive = get_session_file_path(tmp_path, "chat")

    archive.write_text('{"role": "user", "content": "只剩这一段"}\n', encoding="utf-8")

    feeds = _feed_spy(monkeypatch)
    meta, loaded = load_session(str(tmp_path), "chat")

    assert feeds == [(0, archive.stat().st_size)]
    assert meta.message_count == 1
    assert [m.content for m in loaded.messages()] == ["只剩这一段"]


def test_listing_and_loading_expose_the_last_assistant_preview(tmp_path):
    conversation = Conversation()
    conversation.add_user("继续完善侧栏")
    conversation.add_assistant("旧回答")
    conversation.add_user("换一个方向")
    conversation.add_assistant("**中性** 的 `桌面` 工具，不再靠换色冒充重设计。")
    save_session(str(tmp_path), "preview", conversation, title="预览")

    cold = list_sessions(str(tmp_path))[0]
    warm = list_sessions(str(tmp_path))[0]
    meta, _loaded = load_session(str(tmp_path), "preview")

    assert cold.preview == warm.preview == meta.preview
    assert cold.preview == "中性 的 桌面 工具，不再靠换色冒充重设计。"


def test_a_corrupt_cache_falls_back_to_a_full_parse(tmp_path, monkeypatch):
    save_session(str(tmp_path), "chat", _conversation())
    entry = _cache_entry(tmp_path, "chat")
    assert (entry / "state.json").is_file() and (entry / "meta.json").is_file()
    (entry / "state.json").write_text("不是 JSON 的内容", encoding="utf-8")
    (entry / "meta.json").write_text("{ 坏掉的 JSON", encoding="utf-8")

    feeds = _feed_spy(monkeypatch)
    listed = list_sessions(str(tmp_path))[0]
    meta, loaded = load_session(str(tmp_path), "chat")

    archive = get_session_file_path(tmp_path, "chat")
    size = archive.stat().st_size
    assert feeds == [(0, size), (0, size)], "两组损坏缓存都必须整档重解析"
    assert listed == meta and meta.message_count == 4
    # 修复后缓存回到可用状态，下一次恢复直接命中
    assert session_cache_module.read(_store_key(tmp_path), "chat", session_cache_module.STATE, archive) is not None
    assert session_cache_module.read(_store_key(tmp_path), "chat", session_cache_module.META, archive) is not None
    feeds.clear()
    load_session(str(tmp_path), "chat")
    assert feeds == []


def test_legacy_pickle_cache_is_dropped_without_deserialization(tmp_path):
    save_session(str(tmp_path), "chat", _conversation())
    entry = _cache_entry(tmp_path, "chat")
    # 旧版 state.pkl 即使被植入恶意载荷也绝不反序列化：只会被清理并整档重解析。
    (entry / "state.pkl").write_bytes(b"\x80\x04\x95not-a-real-pickle")

    meta, _loaded = load_session(str(tmp_path), "chat")

    assert meta.message_count == 4
    assert not (entry / "state.pkl").exists()


def test_stale_format_or_schema_versions_invalidate_the_cache(tmp_path, monkeypatch):
    save_session(str(tmp_path), "chat", _conversation())
    entry = _cache_entry(tmp_path, "chat")

    payload = json.loads((entry / "meta.json").read_text(encoding="utf-8"))
    payload["schema"] = "旧签名"
    (entry / "meta.json").write_text(json.dumps(payload), encoding="utf-8")

    feeds = _feed_spy(monkeypatch)
    listed = list_sessions(str(tmp_path))[0]
    assert feeds == [(0, get_session_file_path(tmp_path, "chat").stat().st_size)]

    state_file = entry / "state.json"
    stale = json.loads(state_file.read_text(encoding="utf-8"))
    stale["format"] = session_cache_module.FORMAT_VERSION + 1
    state_file.write_text(json.dumps(stale), encoding="utf-8")

    meta, _loaded = load_session(str(tmp_path), "chat")
    archive = get_session_file_path(tmp_path, "chat")
    size = archive.stat().st_size
    assert feeds == [(0, size), (0, size)]
    assert listed == meta
    assert session_cache_module.read(_store_key(tmp_path), "chat", session_cache_module.STATE, archive) is not None


def test_rename_is_visible_through_both_cache_paths(tmp_path, monkeypatch):
    save_session(str(tmp_path), "chat", _conversation(), title="原始标题")
    load_session(str(tmp_path), "chat")
    feeds = _feed_spy(monkeypatch)

    rename_session(tmp_path, "chat", "新标题")
    meta, _loaded = load_session(str(tmp_path), "chat")
    listed = list_sessions(str(tmp_path))[0]

    assert meta.title == listed.title == "新标题"
    assert feeds == [], "改名只动 metadata.json，档案无需重放"


def test_incremental_replay_matches_a_cold_rebuild_on_tricky_archives(tmp_path, monkeypatch):
    """快照/压缩/孤儿结果/断链/坏行混在一起时，尾部续读也必须与整档解析一致。"""
    archive = get_session_file_path(tmp_path, "tricky")
    archive.parent.mkdir(parents=True)
    rows = [
        {"type": "snapshot", "title": "快照标题", "ts": 1, "model": "m1", "messages": [
            {"role": "user", "content": "最初的问题"},
            {"role": "assistant", "content": "回答"},
        ]},
        {"role": "user", "content": "后续问题", "ts": 2},
        {"role": "assistant", "content": "", "ts": 3, "tool_uses": [
            {"tool_use_id": "call-1", "name": "read", "input": {}},
        ]},
        {"role": "user", "content": "", "ts": 4, "tool_results": [
            {"tool_use_id": "call-1", "content": "结果"},
        ]},
        {"role": "user", "content": "", "ts": 5, "tool_results": [
            {"tool_use_id": "orphan", "content": "孤儿结果"},
        ]},
        "这一行不是 JSON",
        {"type": "metadata", "explicitly_created": True, "ts": 6},
        {"type": "compact", "ts": 7, "model": "m2", "messages": [
            {"role": "user", "content": "压缩摘要"},
            {"role": "assistant", "content": "", "tool_uses": [
                {"tool_use_id": "call-2", "name": "read", "input": {}},
            ]},
        ]},
        {"role": "user", "content": "", "ts": 8, "tool_results": [
            {"tool_use_id": "call-2", "content": "结果2"},
        ]},
        {"role": "assistant", "content": "完成", "ts": 9},
    ]
    _write_rows(archive, rows)

    listed = list_sessions(str(tmp_path))[0]
    meta, _loaded = load_session(str(tmp_path), "tricky")
    assert listed == meta
    assert listed.message_count == 4 and listed.title == "快照标题"

    _write_rows(archive, [
        {"role": "user", "content": "追加问题", "ts": 10},
        {"role": "assistant", "content": "", "ts": 11, "tool_uses": [
            {"tool_use_id": "call-3", "name": "read", "input": {}},
        ]},
        {"type": "snapshot", "title": "追加快照", "ts": 12, "messages": [
            {"role": "user", "content": "新视角"},
            {"role": "assistant", "content": "", "tool_uses": [
                {"tool_use_id": "call-4", "name": "read", "input": {}},
            ]},
        ]},
        "坏行2",
    ], append=True)

    sessions_module._listed_jsonl_meta.cache_clear()
    feeds = _feed_spy(monkeypatch)
    warm_listed = list_sessions(str(tmp_path))[0]
    warm_meta, warm_loaded = load_session(str(tmp_path), "tricky")
    assert feeds and all(offset > 0 for offset, _ in feeds), "热路径必须从缓存偏移续读"
    assert warm_listed == warm_meta

    # 换一个空缓存根强制整档冷解析，作为逐字段对照
    monkeypatch.setenv("CODEPULSE_CACHE_DIR", str(tmp_path / "冷缓存"))
    sessions_module._listed_jsonl_meta.cache_clear()
    cold_listed = list_sessions(str(tmp_path))[0]
    cold_meta, cold_loaded = load_session(str(tmp_path), "tricky")
    assert [offset for offset, _ in feeds[-2:]] == [0, 0], "冷根必须整档解析"

    assert warm_listed == cold_listed and cold_meta == cold_listed
    assert warm_listed.message_count == 1
    assert warm_listed.title == "追加快照"
    assert warm_listed.updated_at == 12.0
    assert warm_listed.model == "m2"
    assert warm_listed.explicitly_created is True
    assert [m.content for m in warm_loaded.messages()] == ["新视角"]
    assert [(m.role, m.content) for m in warm_loaded.messages()] == \
           [(m.role, m.content) for m in cold_loaded.messages()]


def _write_rows(path, rows, *, append: bool = False):
    lines = [line if isinstance(line, str) else json.dumps(line, ensure_ascii=False) for line in rows]
    with path.open("a" if append else "w", encoding="utf-8") as handle:
        handle.write("\n".join(lines) + "\n")


def test_opening_a_writer_does_not_write_caches(tmp_path):
    """Writer 初始化跑在界面线程且只要摘要：不许在这里写磁盘缓存。"""
    save_session(str(tmp_path), "chat", _conversation())
    session_cache_module.forget(_store_key(tmp_path), "chat")

    with Writer(tmp_path, "chat"):
        pass

    archive = get_session_file_path(tmp_path, "chat")
    assert session_cache_module.read(_store_key(tmp_path), "chat", session_cache_module.STATE, archive) is None
    assert session_cache_module.read(_store_key(tmp_path), "chat", session_cache_module.META, archive) is None


def test_delete_and_cleanup_drop_cache_entries(tmp_path):
    save_session(str(tmp_path), "fresh", _conversation())
    old_id = "20200101-000000-deadbeef"
    save_session(str(tmp_path), old_id, _conversation())

    fresh_entry = _cache_entry(tmp_path, "fresh")
    old_entry = _cache_entry(tmp_path, old_id)
    assert (fresh_entry / "state.json").is_file() and (old_entry / "state.json").is_file()

    old_archive = get_session_file_path(tmp_path, old_id)
    stale = time.time() - 40 * 86400
    os.utime(old_archive, (stale, stale))

    assert sessions_module.clean_expired_sessions(tmp_path) == []
    assert sessions_module.clean_expired_sessions(tmp_path, max_age_days=30, preview=True) == [old_id]
    assert old_archive.exists()
    checkpoint = old_archive.with_name("checkpoints.json")
    checkpoint.write_text("[]")
    assert sessions_module.clean_expired_sessions(tmp_path, max_age_days=30) == []
    checkpoint.unlink()
    removed = sessions_module.clean_expired_sessions(tmp_path, max_age_days=30)
    assert old_id in removed and not old_entry.exists()
    legacy = old_archive.parent.with_suffix(".json")
    legacy.write_text("{}")
    assert not sessions_module.restore_expired_session(tmp_path, old_id)
    legacy.unlink()
    assert sessions_module.restore_expired_session(tmp_path, old_id)
    assert old_archive.exists()
    assert sessions_module.clean_expired_sessions(tmp_path, max_age_days=30) == []
    old_archive.with_name(".last-opened").unlink()
    legacy.write_text("{}")
    assert sessions_module.clean_expired_sessions(tmp_path, max_age_days=30) == []
    assert fresh_entry.is_dir()

    assert delete_session(str(tmp_path), "fresh") is True
    assert not fresh_entry.exists()


def test_the_cache_never_lands_inside_the_project(tmp_path):
    save_session(str(tmp_path), "chat", _conversation())
    load_session(str(tmp_path), "chat")
    assert [str(p) for p in (tmp_path / ".codepulse").rglob("*.pkl")] == []
    assert not (tmp_path / ".codepulse" / "cache").exists()


def test_cache_root_can_be_disabled(tmp_path, monkeypatch):
    root = session_cache_module.cache_root()
    assert root is not None
    monkeypatch.setenv("CODEPULSE_CACHE_DIR", "")
    assert session_cache_module.cache_root() is None

    save_session(str(tmp_path), "chat", _conversation())
    listed = list_sessions(str(tmp_path))
    meta, _loaded = load_session(str(tmp_path), "chat")
    assert listed[0] == meta and meta.message_count == 4
    assert list(root.rglob("*")) == [], "禁用后不得再写缓存"


def test_entry_dir_rejects_unsafe_ids_and_separates_projects(tmp_path):
    assert session_cache_module.entry_dir(tmp_path, "../escape") is None
    assert session_cache_module.entry_dir(tmp_path, "") is None
    other = tmp_path / "另一个项目"
    other.mkdir()
    assert _cache_entry(tmp_path, "chat") != _cache_entry(other, "chat")


def test_cache_writes_coalesce_pruning_off_the_caller_thread(tmp_path, monkeypatch):
    root = session_cache_module.cache_root()
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    calls = []

    def blocked_prune(*, root):
        calls.append((root, threading.get_ident()))
        entered.set()
        try:
            assert release.wait(3)
        finally:
            finished.set()

    with monkeypatch.context() as patch:
        patch.setattr(session_cache_module, 'prune_budget', blocked_prune)
        try:
            # This must return while pruning is still blocked in its worker.
            for index in range(6):
                session_cache_module.write(str(tmp_path), f'chat-{index}', session_cache_module.META,
                                           {'sample': index}, {})
            assert entered.wait(1) and not finished.is_set()
            assert len(calls) == 1 and calls[0][0] == root
            assert calls[0][1] != threading.get_ident()
        finally:
            release.set()
            assert finished.wait(2)


def test_pruning_worker_captures_root_before_environment_changes(tmp_path, monkeypatch):
    original = session_cache_module.cache_root()
    jobs = []

    class DeferredThread:
        def __init__(self, *, target, **kwargs):
            jobs.append(target)

        def start(self):
            pass

    with monkeypatch.context() as patch:
        patch.setattr(session_cache_module.threading, 'Thread', DeferredThread)
        session_cache_module.write(str(tmp_path), 'capture', session_cache_module.META, {}, {})
    monkeypatch.setenv('CODEPULSE_CACHE_DIR', str(tmp_path / 'new-root'))
    seen = []
    monkeypatch.setattr(session_cache_module, 'prune_budget', lambda *, root: seen.append(root))
    jobs[0]()
    assert seen == [original]
    assert original not in session_cache_module._prune_pending


def test_cache_budget_maintenance_still_evicts_only_cached_files(tmp_path, monkeypatch):
    root = session_cache_module.cache_root()
    cache = root / 'sessions' / 'project'
    for index in range(3):
        entry = cache / f'entry-{index}'
        entry.mkdir(parents=True)
        content = entry / 'meta.json'
        content.write_bytes(b'x' * 100)
        os.utime(content, (index+1, index+1))
    archive = tmp_path / 'conversation.jsonl'
    archive.write_text('preserved archive', encoding='utf-8')
    monkeypatch.setattr(session_cache_module, 'BUDGET_BYTES', 200)
    session_cache_module.prune_budget(root=root)
    assert not (cache / 'entry-0').exists()
    assert (cache / 'entry-1').exists() and (cache / 'entry-2').exists()
    assert archive.read_text(encoding='utf-8') == 'preserved archive'


def test_oversized_replay_skips_state_cache_while_keeping_meta(tmp_path, monkeypatch):
    """Oversized post-compact state skips giant state.json while still writing meta.json."""
    monkeypatch.setattr(sessions_module, "_MAX_STATE_CACHE_BYTES", 512)
    conv = Conversation.from_messages([
        Message(role="user", content="title " + ("x" * 700)),
        Message(role="assistant", content="reply"),
    ])
    save_session(str(tmp_path), "oversized", conv)
    entry = _cache_entry(tmp_path, "oversized")
    assert not (entry / "state.json").exists()
    assert (entry / "meta.json").is_file()

    listed = sessions_module.list_sessions(str(tmp_path))
    assert any(item.session_id == "oversized" for item in listed)
    _meta, reloaded = load_session(str(tmp_path), "oversized")
    assert [m.content for m in reloaded.messages()] == [m.content for m in conv.messages()]
