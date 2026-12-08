"""端到端链路验证：一条凭据从"落盘"到"离开应用"的全程。

已有的 78 条是分段断言（文件侧拦、内容侧脱、进程侧滤各测一段）。分段都对不等
于链路对：中间任何一段没接上，拼接起来仍然漏。这里按**数据流的顺序**走完整条
路，并验证每一跳之后的产物里都没有原文。

链路：
    项目配置（明文）→ 加载登记 → 工具输出（掩码）→ 会话历史（掩码）
                  → 导出文件（掩码 + 说明）
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from codepulse import secret_guard
from codepulse.conversation import Conversation
from codepulse.sessions import (
    export_session,
    load_session,
    new_session_id,
    save_session,
    sessions_dir,
    sync_folder_warning,
)
from codepulse.tool.bash import Bash

ROOT = Path(__file__).resolve().parents[1]
FAKE_KEY = "sk-live-0123456789abcdefghijABCDEF"


@pytest.fixture(autouse=True)
def _clean_registry():
    secret_guard.reset_registered()
    yield
    secret_guard.reset_registered()


def _project_with_plaintext_key(tmp_path: Path) -> Path:
    """造一个和真实项目一样的目录：配置里就是明文 key。"""
    project = tmp_path / "proj"
    (project / ".codepulse").mkdir(parents=True)
    (project / ".codepulse" / "config.yaml").write_text(
        "providers:\n"
        "- name: main\n"
        "  protocol: openai\n"
        "  model: gpt-4o\n"
        f"  api_key: {FAKE_KEY}\n",
        encoding="utf-8",
    )
    return project


# ─── 第一跳：命令输出 ────────────────────────────────────────────────────

def test_run_output_is_masked_before_it_enters_the_conversation(tmp_path):
    """`run cat .codepulse/config.yaml` 是最好用的外带手段，输出必须已掩码。"""
    import os
    project = _project_with_plaintext_key(tmp_path)
    secret_guard.register_secret(FAKE_KEY)  # 等价于配置加载时登记

    tool = Bash(project)
    cmd = "type .codepulse\\config.yaml" if os.name == "nt" else "cat .codepulse/config.yaml"
    result = asyncio.run(tool.execute({"command": cmd}))
    assert FAKE_KEY not in result.content
    assert "[redacted]" in result.content
    # `run` 用结构化字段告知"改写过"，与 `read` 的尾注是两种表达，都要在。
    payload = json.loads(result.content)
    assert payload["secrets_redacted"] >= 1


def test_run_output_is_masked_even_without_the_key_being_registered(tmp_path):
    """没登记过的第三方密钥靠形态规则兜；两条规则缺一条就漏。"""
    tool = Bash(tmp_path)
    result = asyncio.run(tool.execute({"command": f'echo "{FAKE_KEY}"'}))
    assert FAKE_KEY not in result.content


def test_run_cat_env_is_masked_by_key_shape(tmp_path):
    """`read` 对 `.env` 是硬拒，`run cat .env` 放行——内容侧必须认得出键名。

    `.env` 里的写法是 `DB_PASSWORD=...`、`OPENAI_API_KEY=...`，键名带前后缀。
    只认裸 `password` 的正则在这里一个都认不出，等于文件侧拦、内容侧漏。
    """
    import os
    (tmp_path / ".env").write_text(
        "DB_PASSWORD=hunter2hunter2abc\n"
        "OPENAI_API_KEY=abcdef1234567890\n"
        "SMTP_PASSWORD=S3cr3tV4lue12345\n"
        "FOO=zzzz1111zzzz2222\n",
        encoding="utf-8",
    )
    tool = Bash(tmp_path)
    cmd = "type .env" if os.name == "nt" else "cat .env"
    result = asyncio.run(tool.execute({"command": cmd}))
    for secret in ("hunter2hunter2abc", "abcdef1234567890", "S3cr3tV4lue12345"):
        assert secret not in result.content, secret
    # 不带凭据语义的键保持原样，否则整份 .env 会被涂花。
    assert "FOO=zzzz1111zzzz2222" in result.content
    assert json.loads(result.content)["secrets_redacted"] == 3


def test_placeholder_values_do_not_count_as_redactions():
    """键名是强信号：`password = "..."` 后面 8+ 字符的值一律掩码。

    2026-11-17 审计 H-2 有意放宽了旧口径（值须含数字且 ≥16 字符）：
    `Hunter2Hunter2` 这类 12-15 位口令、纯字母口令过去全部漏网。代价是
    `please_change_me` 这类占位符也会被掩一次——宁可多掩，不漏真口令。
    """
    from codepulse.secret_guard import redact

    masked, hits = redact('password = "please_change_me"')
    assert "please_change_me" not in masked and hits == 1
    # 没有凭据键名的普通文本仍然原样。
    plain, plain_hits = redact("普通正文：hello world")
    assert plain == "普通正文：hello world" and plain_hits == 0


def test_search_matches_are_masked(tmp_path):
    """`search` 是第三个内容出口：匹配行就是文件原文。

    `read` 与 `run` 都脱敏了，search 不脱敏就等于用一句
    `search("PASSWORD")` 把前两条绕开。
    """
    from codepulse.tool.search import Grep

    (tmp_path / "settings.txt").write_text(
        "DB_PASSWORD=hunter2hunter2abc\nOPENAI_API_KEY=abcdef1234567890\n", encoding="utf-8")
    result = asyncio.run(Grep(tmp_path).execute({"pattern": "PASSWORD=hunter2hunter2abc"}))
    assert "hunter2hunter2abc" not in result.content
    assert "[redacted]" in result.content
    assert "已脱敏" in result.content


def test_search_skips_credential_files_entirely(tmp_path):
    """`.env` 对 `read` 是硬拒，对 `search` 也必须整文件不可见。

    2026-11-17 审计 H-1：grep 在独立子进程跑，登记值脱敏在子进程里失效；
    旧版 `search("PASSWORD")` 能原样返回 `.env` 明文，同一份数据换个工具
    就绕过了文件侧的 deny。枚举端按 permission.rule.secret_file_name 跳过。
    """
    from codepulse.tool.search import Grep

    (tmp_path / ".env").write_text("DB_PASSWORD=hunter2hunter2abc\n", encoding="utf-8")
    (tmp_path / "notes.txt").write_text("normal line\n", encoding="utf-8")
    result = asyncio.run(Grep(tmp_path).execute({"pattern": "hunter2hunter2abc|normal"}))
    assert "hunter2hunter2abc" not in result.content
    assert ".env" not in result.content
    assert "notes.txt" in result.content


def test_git_diff_output_is_masked(tmp_path, monkeypatch):
    """`git diff` 直接把文件原文交给模型，和 read/run/search 是同一个出口。"""
    from codepulse import git_runtime
    from codepulse.tool.git import GitTool

    async def fake_execute(name, args, cwd, sandbox):
        return {"stdout": f"+api_key: {FAKE_KEY}\n", "stderr": "", "exit_code": 0}

    monkeypatch.setattr(git_runtime, "execute_git", fake_execute)
    tool = GitTool(tmp_path, name="git_diff")
    result = asyncio.run(tool.execute({}))
    assert FAKE_KEY not in result.content
    assert "[redacted]" in result.content


# ─── 第二跳：会话历史与导出 ──────────────────────────────────────────────

def test_a_pre_existing_plaintext_history_is_scrubbed_on_export(tmp_path):
    """修复之前存下的会话是明文；导出这一步必须兜住。"""
    project = tmp_path / "proj"
    project.mkdir()
    session_id = new_session_id()
    conversation = Conversation()
    # 直接构造"旧历史"：内容里就有明文 key，模拟修复前落盘的会话。
    conversation.add_user(f"帮我看看这把 key：{FAKE_KEY}")
    save_session(str(project), session_id, conversation, title="旧会话")

    destination = tmp_path / "export.md"
    export_session(str(project), session_id, destination)
    text = destination.read_text(encoding="utf-8")
    assert FAKE_KEY not in text
    assert "[redacted]" in text
    # 文件里要写明改写过，否则接收方会以为原文如此。
    assert "已脱敏" in text


def test_json_export_stays_parseable_after_scrubbing(tmp_path):
    project = tmp_path / "proj"
    project.mkdir()
    session_id = new_session_id()
    conversation = Conversation()
    conversation.add_user(f"key={FAKE_KEY}")
    save_session(str(project), session_id, conversation, title="旧会话")

    destination = tmp_path / "export.json"
    export_session(str(project), session_id, destination, format="json")
    document = json.loads(destination.read_text(encoding="utf-8"))
    assert FAKE_KEY not in json.dumps(document, ensure_ascii=False)
    assert "已脱敏" in document["export_note"]


def test_export_without_credentials_is_unchanged(tmp_path):
    """没有凭据时不能凭空多出一行提示，否则用户会以为发生过改写。"""
    project = tmp_path / "proj"
    project.mkdir()
    session_id = new_session_id()
    conversation = Conversation()
    conversation.add_user("今天天气不错")
    save_session(str(project), session_id, conversation, title="干净会话")

    destination = tmp_path / "clean.md"
    export_session(str(project), session_id, destination)
    text = destination.read_text(encoding="utf-8")
    assert "已脱敏" not in text and "[redacted]" not in text
    assert "今天天气不错" in text


def test_session_archive_itself_keeps_what_the_model_saw(tmp_path):
    """会话文件是"模型当时看到的内容"，导出才做最后一道脱敏。

    这条是防止有人为了"彻底干净"去改写入路径：写入侧静默改写会让恢复出来的
    历史与模型当时的上下文不一致。
    """
    project = tmp_path / "proj"
    project.mkdir()
    session_id = new_session_id()
    conversation = Conversation()
    conversation.add_user("普通内容，不含凭据")
    save_session(str(project), session_id, conversation, title="t")

    _meta, restored = load_session(str(project), session_id)
    assert any("普通内容" in message.content for message in restored.messages())


# ─── 同步盘：告警必须真的发出来 ──────────────────────────────────────────

def test_sync_folder_warning_names_the_consequence(tmp_path):
    """只说"检测到同步盘"没用，要说清楚会同步出去什么。"""
    onedrive = tmp_path / "OneDrive" / "proj" / ".codepulse" / "sessions"
    onedrive.mkdir(parents=True)
    message = sync_folder_warning(onedrive)
    assert message is not None
    assert "OneDrive" in message
    for word in ("明文", "同步"):
        assert word in message


def test_local_directory_produces_no_warning(tmp_path):
    local = tmp_path / "code" / "proj" / ".codepulse" / "sessions"
    local.mkdir(parents=True)
    assert sync_folder_warning(local) is None


# ─── PDF：坏文件在每条入口都给出可读错误，而不是堆栈或卡死 ────────────────

def _broken_pdf(tmp_path: Path) -> Path:
    path = tmp_path / "bad.pdf"
    path.write_bytes(b"%PDF-1.4\n" + b"xref" * 2000 + b"\n%%EOF\n")
    return path


def test_broken_pdf_fails_readably_in_document_text(tmp_path):
    from codepulse.documents.document_text import read_document

    with pytest.raises(ValueError) as excinfo:
        read_document(_broken_pdf(tmp_path))
    message = str(excinfo.value)
    assert "PDF" in message
    # 面向用户的消息不该带 traceback 痕迹
    assert "Traceback" not in message and "object at 0x" not in message


def test_broken_pdf_fails_readably_in_validation(tmp_path):
    from codepulse.documents.document_validation import validate_file

    outcome = validate_file(_broken_pdf(tmp_path))
    text = json.dumps(outcome, ensure_ascii=False, default=str)
    assert "Traceback" not in text


def test_pdf_probe_timeout_message_tells_the_user_what_to_do(tmp_path):
    from codepulse.documents.pdf_probe import probe_pdf

    path = tmp_path / "slow.pdf"
    path.write_bytes(b"%PDF-1.4\n%%EOF\n")
    with pytest.raises(ValueError) as excinfo:
        probe_pdf(path, timeout=0.001)
    assert "已终止" in str(excinfo.value)


# ─── 会话目录不落在导出目标里（避免覆盖自身归档） ────────────────────────

def test_export_refuses_to_write_into_the_session_directory(tmp_path):
    project = tmp_path / "proj"
    project.mkdir()
    session_id = new_session_id()
    save_session(str(project), session_id, Conversation(), title="t")
    target = sessions_dir(str(project)) / f"{session_id}.md"
    with pytest.raises(ValueError):
        export_session(str(project), session_id, target)


# ─── 标题：侧栏看得到的那一处也不能是原文 ────────────────────────────────

def test_auto_title_is_masked_before_it_reaches_the_sidebar(tmp_path):
    """标题从首条用户消息截出来，会挂在侧栏、窗口标题和任务栏上。

    导出已经脱敏了，标题不脱就前后不一致：导出的文件干净，屏幕上却写着
    半截密钥，而且截图、录屏、任务切换器都会把它带出去。
    """
    from codepulse.llm import Message
    from codepulse.sessions import save_session, title_from_messages

    key = "sk-proj-abcdefghijklmnopqrstuvwxyz012345"
    assert key not in title_from_messages([Message("user", f"我的 key 是 {key} 请记住")])

    conversation = Conversation()
    conversation.add_user(f"我的 key 是 {key} 请记住")
    meta = save_session(str(tmp_path), new_session_id(), conversation, model="m", provider="p")
    assert key not in meta.title
    assert "[redacted]" in meta.title


def test_truncation_does_not_leave_a_recognisable_key_fragment(tmp_path):
    """先截断再脱敏会把密钥切成规则认不出的残片，残片再也拦不住。

    实测两种顺序：先脱敏得 ``... [redacted``（被截断但是掩码），先截断得
    ``... sk-proj-A``——只剩 9 个字符，形态规则要求 20+ 位，直接漏过。
    """
    from codepulse.sessions import TITLE_MAX_CHARS, title_from_messages
    from codepulse.llm import Message

    key = "sk-proj-" + "A" * 60
    padded = "x" * (TITLE_MAX_CHARS - 10) + f" {key}"
    title = title_from_messages([Message("user", padded)])
    assert "sk-proj-" not in title
    assert "A" * 20 not in title
