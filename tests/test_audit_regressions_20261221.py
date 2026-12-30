"""Regression cases for session, document, provider and persistence boundaries."""
import asyncio
import json
from types import SimpleNamespace
from xml.etree import ElementTree as ET

import pytest


def test_project_params_affect_trust_and_cannot_override_request_transport():
    from codepulse import config, config_trust
    from codepulse.llm import generation_options

    params = {"extra_headers": {"Authorization": "fixture"}, "extra_query": {"x": "y"},
              "timeout": 5, "extra_body": {"timeout": 6, "seed": 42}}
    data = {"providers": [{"name": "offline", "params": params}]}
    original = config_trust.fingerprint(data)
    cleaned, dropped = config_trust.sanitize(data)
    assert "params" not in cleaned["providers"][0] and "providers[0].params" in dropped
    assert config_trust.sanitize(data, approved={"providers"})[0] == data
    assert config._plaintext_secret_fields(data) == ["providers[0].params.extra_headers.Authorization"]
    params["timeout"] = 7
    assert config_trust.fingerprint(data) != original
    options = generation_options(config.ProviderConfig("offline", "openai", "local", "test", params=params))
    assert {"extra_headers", "extra_query", "timeout"}.isdisjoint(options)
    assert options["extra_body"]["seed"] == 42 and "timeout" not in options["extra_body"]
    assert params["extra_body"]["timeout"] == 6


def test_saved_comfy_auth_only_applies_to_matching_origin():
    from codepulse.desktop.settings.desktop_settings_web import SettingsWebBridge

    saved = {"base_url": "https://images.example/api", "auth_user": "test", "auth_password": "fixture"}
    host = SimpleNamespace(_comfyui_paths_and_sections=lambda: (None, None, {"comfyui": saved}, {}))
    assert SettingsWebBridge._saved_comfy_auth(host, "https://images.example:443/new") == ("test", "fixture")
    for target in ["http://images.example", "https://images.example:8443", "https://another.example"]:
        assert SettingsWebBridge._saved_comfy_auth(host, target) is None


def test_mailbox_preserves_corruption_and_unread_backlog(tmp_path):
    from codepulse.team.mailbox import FileMailbox

    box = FileMailbox(tmp_path, "lead")
    box.path.parent.mkdir()
    for raw in (b"[", b"{}", b"[null]", b"\xff"):
        box.path.write_bytes(raw)
        with pytest.raises(ValueError):
            box.send("team", "hello")
        assert box.path.read_bytes() == raw
    items = [{"id": str(i), "text": str(i)} for i in range(300)]
    box.path.write_text(json.dumps(items), encoding="utf-8")
    assert [m.id for m in box.ack({"299"})] == ["299"]
    assert [m.id for m in box.read()] == [str(i) for i in range(299)]


def test_pdf_cache_keeps_limits_and_snapshots_separate(tmp_path, monkeypatch):
    from codepulse.documents import pdf_probe

    path = tmp_path / "example.pdf"
    path.write_bytes(b"test")
    calls = []

    def run(_command, **options):
        request = json.loads(options["input"])
        calls.append((request["max_pages"], request["text_limit"]))
        return SimpleNamespace(returncode=0, stdout=json.dumps(
            {"status": "ok", "pages": 6, "extracted": [list(calls[-1])]}))

    monkeypatch.setattr(pdf_probe.subprocess, "run", run)
    partial = pdf_probe.probe_pdf(path, extract_text=True, max_pages=5, text_limit=50)
    partial["extracted"].clear()
    assert pdf_probe.probe_pdf(path, extract_text=True, max_pages=5, text_limit=50)["extracted"] == [[5, 50]]
    pdf_probe.probe_pdf(path, extract_text=True, max_pages=5)
    pdf_probe.probe_pdf(path, extract_text=True)
    assert calls == [(5, 50), (5, 96_000), (500, 96_000)]


def test_docx_math_and_row_bounds(tmp_path):
    from docx import Document
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from codepulse.documents.document_structure import _math
    from codepulse.documents.document_text import _word, _Text, MAX_COLUMNS

    node = ET.fromstring("<nary><sub><t>i</t></sub><sup><t>N</t></sup><e><t>x</t></e></nary>")
    assert _math(node) == r"\sum_{i}^{N}{x}"
    assert "嵌套过深" in _math(node, depth=64)
    doc = Document()
    row = doc.add_table(rows=1, cols=1).rows[0]
    row.cells[0].text = "ok"
    path = tmp_path / "table.docx"
    doc.save(path)
    text = _Text()
    _word(path, text, None)
    assert "".join(text.parts).strip() == "ok"
    offset = OxmlElement("w:gridBefore")
    offset.set(qn("w:val"), str(MAX_COLUMNS + 1))
    row._tr.get_or_add_trPr().append(offset)
    doc.save(path)
    with pytest.raises(ValueError, match="列偏移"):
        _word(path, _Text(), None)


def test_parallel_history_instances_merge_and_refuse_stale_rewind(tmp_path):
    from codepulse.filehistory import FileHistory
    from codepulse.llm import Message

    first, second = (FileHistory(tmp_path, "shared") for _ in range(2))
    first.make_snapshot([Message("user", "first")], "first")
    second.make_snapshot([Message("user", "second")], "second")
    with pytest.raises(ValueError, match="重新选择"):
        first.rewind(0)
    first.mark_compacted()
    second.make_snapshot([], "third")
    restored = FileHistory(tmp_path, "shared")
    assert [s.label for s in restored.snapshots] == ["first", "second", "third"]
    assert [s.compacted for s in restored.snapshots] == [True, True, False]
    assert restored.rewind(1, restore_files=False)[1][0].content == "second"


def test_summary_is_not_user_evidence_and_recovery_respects_cjk_budget(tmp_path):
    from codepulse.compact.const import FILE_SNAPSHOT_TOKEN_LIMIT
    from codepulse.compact.recovery import _snapshot_text
    from codepulse.conversation import Conversation, text_units
    from codepulse.memory.automatic import snapshot
    from codepulse.memory.extractor import MemoryExtractor

    conversation = Conversation()
    summary = "<context-summary>\n第一段\n</context-summary>"
    conversation.add_user(summary)
    conversation.add_assistant("done")
    conversation.add_user("真实发言")
    assert json.loads(snapshot(conversation)) == [
        {"role": "assistant", "content": "done"}, {"role": "user", "content": "真实发言"}]
    from codepulse.memory.manager import MemoryManager
    extractor = MemoryExtractor(object(), MemoryManager(tmp_path, user_dir=tmp_path / 'user'))
    assert asyncio.run(extractor.extract(json.dumps([{"role": "user", "content": summary}]), raise_errors=True)) == []
    for char in ("汉", "𠀀", "a"):
        snippet = _snapshot_text(char * 6000)
        assert text_units(snippet) <= FILE_SNAPSHOT_TOKEN_LIMIT
        assert snippet.endswith("(content truncated)")


def test_summary_cannot_exceed_merge_input_budget(monkeypatch):
    from codepulse.compact.manager import ContextCompactionError, ContextManager

    manager = ContextManager(SimpleNamespace(context_window=128_000), SimpleNamespace())

    async def summarize(_text):
        return "摘" * 35

    monkeypatch.setattr(manager, "_summary_once", summarize)
    with pytest.raises(ContextCompactionError, match="合并预算"):
        asyncio.run(manager._request_summary(["甲" * 50, "乙" * 50], 60))


def test_duplicate_execution_does_not_create_uncertain_mutation():
    from codepulse.execution import mutation_uncertain
    from codepulse.tool.base import Result

    assert not mutation_uncertain(Result("done", True, "already_executed"))


def test_structured_redaction_keeps_non_sensitive_json_values(tmp_path):
    from codepulse.secret_guard import MASK, redact, redact_json_value
    from codepulse.tool.verification import VerifyTask

    record = {"token": 12345678, "items": [{"API_KEY_V2": "fixture-secret"}], "total": 83}
    expected = {"token": MASK, "items": [{"API_KEY_V2": MASK}], "total": 83}
    assert redact_json_value(record) == expected
    masked, hits = redact(json.dumps(record))
    assert hits == 2 and json.loads(masked) == expected
    assert redact(masked) == (masked, 0)
    assert "fixture-secret" not in redact("{'api_key': 'fixture-secret'}")[0]
    assert redact("Cookie: sid=fixture-secret; other=1")[0] == "Cookie: " + MASK
    for prefix in ("cpa_", "cpr_"):
        assert redact(prefix + "x" * 32)[0] == MASK
    (tmp_path / "data.json").write_text(json.dumps({"report": record}), encoding="utf-8")
    result = asyncio.run(VerifyTask(tmp_path).execute({"checks": [
        {"kind": "json_value", "path": "data.json", "key": "report", "expected": record}
    ]}))
    assert not result.is_error and MASK in result.content
    assert "12345678" not in result.content and "fixture-secret" not in result.content


def test_team_notification_envelope_preserves_literal_message_as_data(tmp_path):
    from codepulse.team.manager import TeamManager

    manager = TeamManager(tmp_path)
    team = manager.create("demo", "in-process")
    body = "示例 <tag> & </team-notification>"
    team.mailbox("lead").send("alice", body)
    notice, = manager.drain(team.name)
    assert notice.count("</team-notification>") == 1
    assert json.loads(notice.splitlines()[1])["messages"][0]["text"] == body


@pytest.mark.parametrize("raw", ['{"path":', "[]", '{"a":NaN}'])
def test_incomplete_arguments_replay_as_a_valid_object(raw):
    from codepulse.llm import Message, ToolUseBlock
    from codepulse.llm.serialization import build_chat_completion_messages, build_openai_input

    tool = ToolUseBlock("id", "read", {"path": "doc"}, raw_arguments=raw)
    messages = [Message("assistant", "", tool_uses=[tool])]
    assert json.loads(build_openai_input(messages)[0]["arguments"]) == tool.input
    assert json.loads(build_chat_completion_messages(messages)[0]["tool_calls"][0]["function"]["arguments"]) == tool.input
    assert tool.raw_arguments == raw


def test_snapshot_offset_accounts_for_other_writer(tmp_path):
    from codepulse import sessions
    from codepulse.llm import Message

    with sessions.Writer(tmp_path, "two") as a, sessions.Writer(tmp_path, "two") as b:
        b.append(Message("user", "other"))
        before = a.path.stat().st_size
        replay = sessions._ArchiveReplay()
        a.snapshot([Message("user", "current")], "current", replay=replay)
        assert replay.last_replace_pos == before
        assert replay.offset == a.path.stat().st_size
        a.save_usage((1, 2, 3, 4))
        b.save_compactions(5)
        assert sessions._read_stats(a.path.parent) == {"usage": [1, 2, 3, 4], "compactions": 5}


def test_rewind_keeps_resumed_auto_compaction_busy():
    from codepulse.tui.app import CodePulseApp

    app = SimpleNamespace(
        file_history=SimpleNamespace(rewind=lambda *a, **k: ([], [])),
        conversation=SimpleNamespace(replace_messages=lambda messages: None),
        context_runtime=SimpleNamespace(session_id="s", auto_compact=SimpleNamespace(succeeded=lambda: None)),
        _resume_session=lambda sid: setattr(app, "stream_task", object()),
        query_one=lambda *a: SimpleNamespace(write=lambda block: None),
    )
    asyncio.run(CodePulseApp._apply_rewind(app, 0, "conversation"))
    assert app.compacting and app.stream_task


def test_provider_switch_keeps_shared_client(monkeypatch):
    from codepulse.tui import app as module

    shared, old_summary = object(), object()
    closed = []

    def noop():
        pass

    app = SimpleNamespace(
        providers=[object()], provider=SimpleNamespace(_client=shared), summary_provider=old_summary,
        memory_manager=None, writer=None, _schedule_close_providers=lambda *items: closed.extend(items),
        _apply_capability_budget=noop, _bind_hook_subagent_runner=noop, _update_context_meter=noop,
        _render_capability=noop, _refresh_statusbar=noop,
    )
    monkeypatch.setattr(module, "new_provider", lambda cfg: object())
    monkeypatch.setattr(module, "summary_provider_for", lambda cfg: SimpleNamespace(_client=shared))
    monkeypatch.setattr(module, "MemoryExtractor", lambda *args: None)
    module.CodePulseApp._setup_provider(app, 0)
    assert closed == [old_summary]


@pytest.mark.parametrize("streamed", [True, False])
def test_tui_clarification_is_shown_once_and_cache_counters_reset(tmp_path, streamed):
    from codepulse.agent import Event
    from codepulse.tui.stream import consume_stream

    replies = []
    agent = SimpleNamespace(pending_clarification=SimpleNamespace(render=lambda: "选择哪项？"))

    async def flush():
        pass

    async def run(*args, **kwargs):
        if streamed:
            yield Event(text="选择哪项？")
        yield Event(input_tokens=5, cache_read=0, cache_write=0)
        yield Event(done=True, outcome="needs_input", stop_reason="needs_input")

    def finish(**kwargs):
        replies.append(app.cur_reply)
        app.cur_reply = ""

    app = SimpleNamespace(
        session_controller=SimpleNamespace(flush_checkpoints=flush, create_agent=lambda *a, **k: agent, run=run),
        agent_system_prompt=lambda: "", team_mgr=None, coordinator_mode=False,
        provider=None, registry=None, version="", effective_cwd=lambda: str(tmp_path),
        cwd=tmp_path, user_config_path=tmp_path / "config.yaml", preferences=SimpleNamespace(max_iterations=1),
        permission_engine=None, permission_prompt=None, on_loop_complete=None, active_skills=None,
        hook_engine=None, team_tool_filter=None, active_cwd="", turn_mode=None, _session_closing=False,
        first_output_at=None, cur_reply="", total_input_tokens=0, turn_input_tokens=0, cache_read=9,
        cache_write=5, _update_context_meter=lambda: None, show_notice=lambda *args: None,
        append_reply=lambda text: setattr(app, "cur_reply", app.cur_reply + text),
        finish_with_success=finish, finish_with_error=lambda err: pytest.fail(str(err)), commit_reply=finish,
    )
    asyncio.run(consume_stream(app))
    assert replies == ["选择哪项？"]
    assert app.cache_read == app.cache_write == 0
