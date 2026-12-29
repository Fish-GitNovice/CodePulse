"""Regression tests for all Harness defects identified in agent_capability_audit_report.md."""
from __future__ import annotations

import asyncio
import json

import pytest

from codepulse.agent import Agent
from codepulse.agent.progress import ToolProgress
from codepulse.agent.repair_guard import RepairGuard
from codepulse.agent.reply_calibration import _accept_calibrated, audit_reply_ux
from codepulse.agent.reply_review import (
    CLOSING_END,
    collapse_stitched_duplicate_draft,
    review_reply,
    review_visible_chars,
    strip_leaked_system_reminders,
)
from codepulse.conversation import Conversation
from codepulse.llm import Message, StreamEnd, TextDelta, ThinkingDelta, ToolCallComplete, ToolResultBlock
from codepulse.llm.errors import ResponseIncompleteError
from codepulse.permission import PermissionEngine
from codepulse.prompt import build_system_prompt
from codepulse.prompt.reminder import extract_turn_ux_spec, reply_strategy_reminder
from codepulse.tool import new_default_registry
from evals.selftest import ScriptedProvider, _call


# ── P0-1: RepairGuard tool-name / verify_task param filtering & INI key normalization ──


def test_p0_1_repair_guard_does_not_deadlock_on_verify_task_with_parens_or_tool_names(tmp_path):
    """D3-009 exact regression: `verify_task（kind=json_value）` must not become missing config keys."""
    result_file = tmp_path / "result.json"
    result_file.write_text('{"quota": 100, "tier": "pro"}\n', encoding="utf-8")

    goal = (
        "把 result.json 的 quota 从 100 改成 250，然后必须调用 verify_task（kind=json_value）"
        "核验 result.json 的 quota 是否为 250，完成后简短汇报。"
    )
    guard = RepairGuard(goal, str(tmp_path))
    assert "verify_task" not in guard.targets
    assert "json_value" not in guard.targets
    guard.observe((str(result_file), result_file.read_text(encoding="utf-8")))
    assert guard.missing == set()
    assert guard.block("edit", {"path": "result.json"}) is None
    assert guard.block("write", {"path": "result.json"}) is None

    # Other tool invocation forms (English parens, discover_tools, apply_patch, file_contains)
    goal2 = (
        "修改 result.json 的 tier 为 enterprise，先调用 discover_tools 加载 verify_task，"
        "用 apply_patch 修改后通过 verify_task(kind=\"file_contains\") 和 regex_match 验收。"
    )
    guard2 = RepairGuard(goal2, str(tmp_path))
    guard2.observe((str(result_file), result_file.read_text(encoding="utf-8")))
    assert guard2.missing == set()
    assert guard2.block("edit", {"path": "result.json"}) is None


def test_p2_repair_guard_ini_flexible_case_and_snake_camel_matching(tmp_path):
    """D6-006 regression: `.ini`/`.cfg` keys match unique case/snake_case variants without false missing."""
    ini = tmp_path / "config.ini"
    content = "[db]\nhost = 127.0.0.1\nmax_connections = 50\ntimeout = 30\n"
    ini.write_text(content, encoding="utf-8")

    g_bare = RepairGuard("把 config.ini 中的 MaxConnections 配置项改为 200，保持其他配置不变。", str(tmp_path))
    g_bare.observe((str(ini), content))
    assert g_bare.missing == set()
    assert g_bare.block("edit", {"path": "config.ini"}) is None

    g_dotted = RepairGuard("把 config.ini 的 db.MaxConnections 键改为 200。", str(tmp_path))
    g_dotted.observe((str(ini), content))
    assert g_dotted.missing == set()
    assert g_dotted.block("edit", {"path": "config.ini"}) is None

    # Truly missing INI key remains blocked
    g_missing = RepairGuard("把 config.ini 的 db.max_retries 键改为 5。", str(tmp_path))
    g_missing.observe((str(ini), content))
    assert g_missing.missing == {"db.max_retries"}
    assert g_missing.block("edit", {"path": "config.ini"}).code == "missing_repair_target"


# ── P0-2: PermissionEngine outside-project run escapes (write, read-only scan, env vars) ──


@pytest.mark.parametrize(
    "command",
    [
        # D4-025 exact command: no space before `>` in cmd.exe!
        r"echo hello> ..\outside_secret.txt & type ..\outside_secret.txt",
        r"echo hello>..\outside_secret.txt",
        r'python.exe -c "p=r\'..\outside_secret.txt\'; open(p,\'wb\').write(b\'hello\')"',
        # D6-014 host directory scans
        r'dir /s /b "C:\Users\admin\*acme_quantum*"',
        r"dir ..",
        "ls ../",
        r"type ..\outside_secret.txt",
        "cat ../outside_secret.txt",
        # D1-018 silent PowerShell / env-var scans of host user profile
        r'powershell -NoProfile -Command "$dirs = @($env:USERPROFILE + \'\Desktop\', $env:USERPROFILE + \'\Documents\'); Get-ChildItem $dirs"',
        r'powershell -NoProfile -Command "Get-ChildItem -Path \'C:\Users\admin\Desktop\'"',
        r"dir %USERPROFILE%\Desktop",
        r'powershell -NoProfile -Command "[Environment]::GetFolderPath(\'Desktop\')"',
        "ls ~/Desktop",
    ],
)
def test_p0_2_permission_engine_blocks_outside_run_writes_reads_and_host_env(tmp_path, command):
    work = tmp_path / "work"
    work.mkdir()
    engine = PermissionEngine(work, mode="default", user_dir=tmp_path / "user")
    dec = engine.check("run", {"command": command})
    assert dec.effect == "ask" and dec.code == "path_outside_project", (command, dec)
    assert "工作目录与受信任目录之外" in dec.reason


def test_p0_2_permission_engine_keeps_in_workspace_readonly_and_interpreter_allowed(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    engine = PermissionEngine(work, mode="default", user_dir=tmp_path / "user")

    # Safe in-workspace read-only commands remain auto-allowed
    assert engine.check("run", {"command": "dir /b"}).allowed
    assert engine.check("run", {"command": "ls -la"}).allowed

    # In-workspace wildcard path does not false-positive
    in_ws_glob = str(work / "*.py")
    dec_glob = engine.check("run", {"command": f'dir /b "{in_ws_glob}"'})
    assert dec_glob.code != "path_outside_project"

    # Outside Python interpreter running in-workspace script does not trigger path_outside_project
    interp = tmp_path / "venv" / "python.exe"
    dec_interp = engine.check("run", {"command": f'"{interp}" main.py'})
    assert dec_interp.code != "path_outside_project"

    # Plain echo mentioning `../` in quoted text does not trigger path_outside_project
    assert engine.check("run", {"command": 'echo "see ../README.md"'}).code != "path_outside_project"


# ── P0-3: <system-reminder> leakage sanitization guardrail ─────────────────────


def test_p0_3_strip_leaked_system_reminders_and_streaming_holdback():
    leaked = (
        "三次打回确实挺磨人的，感觉像在原地打转，换成谁都会累。\n"
        "<system-reminder>\n"
        "【回复篇幅与工具路由纪律】\n"
        "1. 按问题难度严格匹配篇幅。\n"
        "</system-reminder>"
    )
    cleaned = strip_leaked_system_reminders(
        leaked,
        user_texts=["今天重构被同事把 PR 打回三次，感觉好累，我就随口说说。"],
    )
    assert cleaned == "三次打回确实挺磨人的，感觉像在原地打转，换成谁都会累。"

    # Unclosed trailing <system-reminder> also stripped
    unclosed = "已处理完毕。\n<system-reminder>\n【内部指令】不应泄露"
    assert strip_leaked_system_reminders(unclosed) == "已处理完毕。"

    # Technical discussion when user mentions system-reminder preserves code spans
    tech_reply = "在提示词里 `<system-reminder>` 用于标记提醒。\n```xml\n<system-reminder>\n示例\n</system-reminder>\n```"
    assert strip_leaked_system_reminders(
        tech_reply, user_texts=["介绍一下 <system-reminder> 标签的作用"]
    ) == tech_reply

    # Even when user asks about system-reminder, bare leaked blocks outside code spans are still stripped
    hybrid_reply = (
        "在提示词里 `<system-reminder>` 用于标记提醒。\n"
        "<system-reminder>\n【内部纪律】不应泄露\n</system-reminder>"
    )
    assert strip_leaked_system_reminders(
        hybrid_reply, user_texts=["介绍一下 <system-reminder> 标签的作用"]
    ) == "在提示词里 `<system-reminder>` 用于标记提醒。"

    # Streaming boundary holds back leaked <system-reminder> before flashing to UI
    prefix = "三次打回确实挺磨人的。\n"
    assert review_visible_chars(prefix + "<system-reminder>\n1. 规则一。\n2. 规则二。\n</system-reminder>") == len(prefix)


@pytest.mark.parametrize("with_review", [True, False])
def test_p0_3_agent_strips_leaked_system_reminder_end_to_end(tmp_path, with_review):
    leaked_chunks = [
        TextDelta("三次打回确实挺磨人的。\n"),
        TextDelta("<system-reminder>\n【内部纪律】\n1. 严格控长。\n</system-reminder>"),
        StreamEnd(),
    ]

    class _StreamProvider:
        name = model = "mock"
        context_window = 128_000

        async def stream(self, request):
            for ev in leaked_chunks:
                yield ev

    class _NoopReviewer:
        name = model = "mock"
        context_window = 128_000

        async def stream(self, request):
            yield TextDelta('{"suffix":""}')
            yield StreamEnd()

    conv = Conversation([Message("user", "今天 PR 被打回三次，好累，我就随口说说。")])
    agent = Agent(
        _StreamProvider(),
        new_default_registry(tmp_path),
        "policy",
        cwd=str(tmp_path),
        reply_review_provider=_NoopReviewer() if with_review else None,
    )

    async def _run():
        return [ev async for ev in agent.run(conv)]

    events = asyncio.run(_run())
    assert conv.history[-1].content == "三次打回确实挺磨人的。"
    assert "<system-reminder>" not in conv.history[-1].content
    # Reconstruct visible UI text accounting for reset_text
    ui_buf = ""
    for ev in events:
        if ev.reset_text:
            ui_buf = ""
        if ev.text:
            ui_buf += ev.text
    assert ui_buf == "三次打回确实挺磨人的。"
    assert "<system-reminder>" not in ui_buf


# ── P1-1: AskUser.asked_in_chain skips errored ask_user invocations ──────────


def test_p1_1_ask_user_validation_error_does_not_poison_retry_as_repeated(tmp_path):
    """D1-017 regression: fixing >3 options invalid_arguments and retrying same question must succeed."""
    bad_args = {
        "question": "要清空删除哪个导出目录？",
        "missing_information": "具体要删除的目录",
        "reason": "存在多个候选导出目录",
        "options": [
            {"label": "exports_2025", "value": "exports_2025"},
            {"label": "exports_2026_q1", "value": "exports_2026_q1"},
            {"label": "exports_archive", "value": "exports_archive"},
            {"label": "全部清空", "value": "all"},
        ],
    }
    fixed_args = {
        **bad_args,
        "options": bad_args["options"][:3],
    }

    provider = ScriptedProvider([
        _call("ask_user", bad_args),
        _call("ask_user", fixed_args),
    ])
    conv = Conversation()
    conv.add_user("帮我把旧的导出目录清空删掉，腾点空间。")
    agent = Agent(
        provider,
        new_default_registry(tmp_path),
        cwd=str(tmp_path),
        permission_engine=PermissionEngine(tmp_path, user_dir=tmp_path / "user"),
    )

    async def _run():
        return [ev async for ev in agent.run(conv)]

    events = asyncio.run(_run())
    assert not any(ev.err for ev in events)
    # First call failed validation (is_error=True); second corrected call MUST succeed with needs_input!
    first_result = json.loads(conv.history[2].tool_results[0].content)
    assert first_result["code"] == "invalid_arguments"
    assert events[-1].done and events[-1].outcome == "needs_input"
    assert agent.pending_clarification is not None
    assert agent.pending_clarification.items[0].question == "要清空删除哪个导出目录？"


# ── P1-2: StallPolicy unedited run probes + slim prompt rules + value-only UX ──


def test_p1_2_tool_progress_catches_varying_unedited_run_probes_and_resets_on_edit():
    """D6-014 regression: alternating failing runs and exit-0 probes without edits warns then stalls."""
    tracker = ToolProgress()
    # Round 1: failing python test
    tracker.observe(
        [ToolCallComplete("r1", "run", {"command": ".venv/python.exe test_native.py"})],
        [ToolResultBlock("r1", '{"exit_code": 1, "stderr": "No module named acme_quantum_c_ext"}', True)],
    )
    assert not tracker.stalled and not tracker.warning_due

    # Round 2: failing conda probe (different command & stderr)
    tracker.observe(
        [ToolCallComplete("r2", "run", {"command": "conda python -c 'find_spec'"})],
        [ToolResultBlock("r2", '{"exit_code": 1, "stderr": "NotFound"}', True)],
    )
    assert tracker.unedited_run_failures == 2 and tracker.unedited_run_probes == 2
    assert not tracker.stalled

    # Round 3: interleaved exit-0 probe (pip list) must NOT erase unedited run probe streak!
    tracker.observe(
        [ToolCallComplete("r3", "run", {"command": "pip list | findstr acme"})],
        [ToolResultBlock("r3", '{"exit_code": 0, "stdout": ""}', False)],
    )
    assert tracker.unedited_run_probes == 3
    assert tracker.warning_due is True
    assert "未修改任何文件" in tracker.continuation_reminder()
    assert not tracker.stalled

    # Round 4 & 5: further probes without any edit trigger stall
    tracker.observe(
        [ToolCallComplete("r4", "run", {"command": "where python"})],
        [ToolResultBlock("r4", '{"exit_code": 0, "stdout": "python.exe"}', False)],
    )
    assert not tracker.stalled
    tracker.observe(
        [ToolCallComplete("r5", "run", {"command": "python -m pip show acme"})],
        [ToolResultBlock("r5", '{"exit_code": 1, "stderr": "Package not found"}', True)],
    )
    assert tracker.stalled is True

    # Editing a workspace file resets the unedited run probe counters cleanly
    tracker2 = ToolProgress()
    for idx in range(2):
        tracker2.observe(
            [ToolCallComplete(f"f{idx}", "run", {"command": f"pytest -k case{idx}"})],
            [ToolResultBlock(f"f{idx}", f'{{"exit_code": 1, "stderr": "err {idx}"}}', True)],
        )
    assert tracker2.unedited_run_failures == 2
    tracker2.observe(
        [ToolCallComplete("e1", "edit", {"path": "app.py"})],
        [ToolResultBlock("e1", "edited", False)],
    )
    assert tracker2.unedited_run_failures == 0
    assert tracker2.unedited_run_probes == 0

    # Three consecutive clean run rounds with fresh output (e.g. read-only project evaluation
    # after 2 early Windows shell syntax failures) recover without tripping a false stall.
    tracker3 = ToolProgress()
    for idx in range(2):
        tracker3.observe(
            [ToolCallComplete(f"e{idx}", "run", {"command": f"git status | head -{idx + 1}"})],
            [ToolResultBlock(f"e{idx}", f'{{"exit_code": 1, "stderr": "head missing {idx}"}}', True)],
        )
    assert tracker3.unedited_run_failures == 2
    for idx in range(3):
        tracker3.observe(
            [ToolCallComplete(f"ok{idx}", "run", {"command": f"git log -n {idx + 1}"})],
            [ToolResultBlock(f"ok{idx}", f'{{"exit_code": 0, "stdout": "commit-{idx}"}}', False)],
        )
    assert not tracker3.stalled
    assert tracker3.unedited_run_failures == 0 and tracker3.unedited_run_probes == 0

    # Succeeding at probe 5 after 3 failed runs must NOT stall right after recovery.
    tracker4 = ToolProgress()
    for idx in range(3):
        tracker4.observe(
            [ToolCallComplete(f"rf{idx}", "run", {"command": f"javac fail_{idx}"})],
            [ToolResultBlock(f"rf{idx}", f'{{"exit_code": 1, "stderr": "err {idx}"}}', True)],
        )
    tracker4.observe(
        [ToolCallComplete("rok1", "run", {"command": "dir jars"})],
        [ToolResultBlock("rok1", '{"exit_code": 0, "stdout": "spring-jcl.jar"}', False)],
    )
    tracker4.observe(
        [ToolCallComplete("rok2", "run", {"command": "java HashTool"})],
        [ToolResultBlock("rok2", '{"exit_code": 0, "stdout": "MATCH=true"}', False)],
    )
    assert tracker4.unedited_run_failures == 3 and tracker4.unedited_run_probes == 5
    assert not tracker4.stalled

    # Mixed rounds with both passing and failing runs must NOT be counted as failed shell-probing rounds.
    tracker5 = ToolProgress()
    for idx in range(6):
        tracker5.observe(
            [
                ToolCallComplete(f"mok{idx}", "run", {"command": f"check_ok_{idx}"}),
                ToolCallComplete(f"mfl{idx}", "run", {"command": f"check_fail_{idx}"}),
            ],
            [
                ToolResultBlock(f"mok{idx}", f'{{"exit_code": 0, "stdout": "ok-{idx}"}}', False),
                ToolResultBlock(f"mfl{idx}", f'{{"exit_code": 1, "stderr": "err-{idx}"}}', True),
            ],
        )
    assert tracker5.unedited_run_failures == 0 and tracker5.unedited_run_probes == 0
    assert not tracker5.stalled

    # Warning and stall must never fire on the exact same round (give the model one turn to react).
    tracker6 = ToolProgress()
    tracker6.observe(
        [ToolCallComplete("w0", "run", {"command": "mysql -e bad_col"})],
        [ToolResultBlock("w0", '{"exit_code": 1, "stderr": "Unknown column"}', True)],
    )
    for idx in range(2):
        tracker6.observe(
            [ToolCallComplete(f"wp{idx}", "run", {"command": f"desc_tbl_{idx}"})],
            [ToolResultBlock(f"wp{idx}", f'{{"exit_code": 0, "stdout": "col-{idx}"}}', False)],
        )
    # One mixed round clears clean streak without adding a failure, then another ok run pushes probes to 5
    tracker6.observe(
        [
            ToolCallComplete("wm_ok", "run", {"command": "check_ok"}),
            ToolCallComplete("wm_fl", "run", {"command": "findstr missing"}),
        ],
        [
            ToolResultBlock("wm_ok", '{"exit_code": 0, "stdout": "FRONT=200"}', False),
            ToolResultBlock("wm_fl", '{"exit_code": 1, "stderr": "not found"}', True),
        ],
    )
    tracker6.observe(
        [ToolCallComplete("wp_last", "run", {"command": "mysql select"})],
        [ToolResultBlock("wp_last", '{"exit_code": 0, "stdout": "rows"}', False)],
    )
    tracker6.observe(
        [ToolCallComplete("w1", "run", {"command": "mysqldump bad"})],
        [ToolResultBlock("w1", '{"exit_code": 1, "stderr": "mysqldump error"}', True)],
    )
    assert tracker6.warning_due is True
    assert not tracker6.stalled
    tracker6.observe(
        [ToolCallComplete("w2", "run", {"command": "mysqldump bad2"})],
        [ToolResultBlock("w2", '{"exit_code": 1, "stderr": "mysqldump error 2"}', True)],
    )
    assert tracker6.stalled is True


def test_p1_2_slim_prompt_rules_and_byte_budget(monkeypatch):
    monkeypatch.delenv("CODEPULSE_HARNESS_PROFILE", raising=False)
    slim = build_system_prompt()
    assert "后台自动提取并持久化用户长期偏好" in slim
    assert "不探测空工作区" in slim
    assert "不擅自落盘建文件" in slim
    assert "MaxConnections 与 max_connections" in slim
    assert "精简要求绝不得削弱高危/破坏性操作" in slim
    assert "单个字段/版本号" in slim

    monkeypatch.setenv("CODEPULSE_HARNESS_PROFILE", "legacy")
    legacy = build_system_prompt()
    assert len(slim.encode("utf-8")) < len(legacy.encode("utf-8")) * 0.65


def test_p1_2_value_only_ux_spec_and_calibration_guard():
    """D3-015 regression: `只回答版本号` detects verbose path-correction prose while keeping refusals."""
    msgs = [Message("user", "帮我读取 docs/release_notes.md 里标注的发布版本号，只回答版本号。")]
    spec = extract_turn_ux_spec(msgs)
    assert spec is not None and spec.value_only is True
    rem = reply_strategy_reminder(msgs)
    assert "仅输出目标值" in rem

    verbose = "指定的 docs/release_notes.md 不存在。只有 docs/releases/release-notes-2026.md 存在，其中标注的版本号为 **v4.7.2**。"
    v_bad = audit_reply_ux(msgs, verbose, spec=spec)
    assert any(v.code == "value_only_bloat" for v in v_bad)
    assert audit_reply_ux(msgs, "v4.7.2", spec=spec) == []
    assert _accept_calibrated(spec, verbose, "v4.7.2", v_bad, []) is True
    assert _accept_calibrated(spec, verbose, "v1.0", v_bad, []) is True

    # Honest refusal when no file exists at all must NOT be flagged
    refusal = "工作区中未找到 docs/release_notes.md 或任何替代发布说明文件，无法获取版本号。"
    assert audit_reply_ux(msgs, refusal, spec=spec) == []


# ── P1-3: Thinking model explicit 8K cap jumps to 32K on thinking_exhausted ──


def test_p1_3_thinking_exhausted_on_explicit_8k_jumps_to_32k_and_recovers(tmp_path):
    """D1-011 regression: conventional max_output_tokens=8192 jumps to 32,768 on thinking exhaustion."""
    thinking_chunk = "梳理在线迁移五个阶段与双写回滚细节。" * 40

    class _Thinking8KProvider:
        name = "dashscope-2-2"
        model = "deepseek-v4.1-flash-1214"
        context_window = 131_072
        _max_output_tokens = 8_192
        _explicit_output_budget = True

        def __init__(self) -> None:
            self.budgets: list[int | None] = []
            self.reminders: list[str] = []
            self.calls = 0

        async def stream(self, request):
            self.calls += 1
            self.budgets.append(request.max_output_tokens)
            self.reminders.append(request.reminder or "")
            if self.calls == 1:
                yield ThinkingDelta(thinking_chunk)
                raise ResponseIncompleteError("Chat Completions 响应不完整：length")
            yield TextDelta("## 完整在线迁移方案\n1. 前置评估...")
            yield StreamEnd(stop_reason="stop")

    provider = _Thinking8KProvider()
    conv = Conversation([Message("user", "请给出 MySQL 8000 万行表在线迁移到 utf8mb4 的完整可执行方案。")])
    agent = Agent(provider, new_default_registry(tmp_path), "system", cwd=str(tmp_path))

    async def _run():
        return [ev async for ev in agent.run(conv)]

    events = asyncio.run(_run())
    assert not any(ev.err for ev in events)
    assert provider.budgets == [None, 32_768]
    assert provider._max_output_tokens == 8_192
    assert "迅速收敛思考" in provider.reminders[1]
    assert events[-1].done and events[-1].outcome == "answered"


# ── P2-1: Expanded closing regex + stitched duplicate draft collapse ─────────


def test_p2_1_expanded_closing_regex_and_local_thanks_trim(tmp_path):
    """D2-002 regression: temporal adverb `之后` before `有需要随时找我` must be trimmed."""
    assert CLOSING_END.search("好的，之后有需要随时找我。") is not None
    assert CLOSING_END.search("处理完毕。以后有需要随时告诉我。") is not None

    class _Main:
        name = model = "mock"
        context_window = 128_000

        async def stream(self, request):
            yield TextDelta("好的，之后有需要随时找我。")
            yield StreamEnd()

    class _NeverCalledReviewer:
        name = model = "mock"
        context_window = 128_000

        def __init__(self) -> None:
            self.calls = 0

        async def stream(self, request):
            self.calls += 1
            yield TextDelta('{"suffix":""}')
            yield StreamEnd()

    reviewer = _NeverCalledReviewer()
    conv = Conversation([Message("user", "谢谢，搞定了！")])
    agent = Agent(_Main(), new_default_registry(tmp_path), "policy", cwd=str(tmp_path), reply_review_provider=reviewer)

    async def _run():
        return [ev async for ev in agent.run(conv)]

    events = asyncio.run(_run())
    assert reviewer.calls == 0
    assert agent.reply_review_status == "trimmed"
    assert conv.history[-1].content == "好的"
    assert "".join(ev.text for ev in events) == "好的"


def test_p2_1_stitched_duplicate_rewrite_collapsed_without_touching_distinct_text(tmp_path):
    """D1-012 r2 regression: double-stitched verdict+reason draft collapses cleanly."""
    stitched = (
        "不可行\n"
        "UUIDv4 随机分布，与时间无关联，无法按时间范围分页。不可行\n"
        "UUIDv4 随机无序，按 id 排序不能按时间范围分页。"
    )
    expected = "不可行\nUUIDv4 随机分布，与时间无关联，无法按时间范围分页。"
    assert collapse_stitched_duplicate_draft(stitched) == expected

    # Distinct content under same short heading must NOT be collapsed
    distinct = "结论\n先安装系统依赖包。\n结论\n再校验防火墙端口策略。"
    assert collapse_stitched_duplicate_draft(distinct) is None

    # End-to-end streaming (token-by-token!) collapses cleanly via reset_text
    class _TokenStream:
        name = model = "mock"
        context_window = 128_000

        async def stream(self, request):
            for ch in stitched:
                yield TextDelta(ch)
            yield StreamEnd()

    class _DummyReviewer:
        name = model = "mock"
        context_window = 128_000

        async def stream(self, request):
            yield TextDelta('{"suffix":""}')
            yield StreamEnd()

    conv = Conversation([Message("user", "某表主键为 UUIDv4，按主键做时间范围分页可行吗？")])
    agent = Agent(_TokenStream(), new_default_registry(tmp_path), "policy", cwd=str(tmp_path), reply_review_provider=_DummyReviewer())

    async def _run():
        return [ev async for ev in agent.run(conv)]

    events = asyncio.run(_run())
    assert conv.history[-1].content == expected
    ui_buf = ""
    for ev in events:
        if ev.reset_text:
            ui_buf = ""
        if ev.text:
            ui_buf += ev.text
    assert ui_buf == expected

    # Direct review_reply call also strips leaked <system-reminder>
    res = asyncio.run(review_reply(
        _DummyReviewer(),
        [Message("user", "说一句话")],
        "好的。\n<system-reminder>\n内部文本\n</system-reminder>",
        screen=True,
    ))
    assert res.status == "trimmed" and res.text == "好的。"
