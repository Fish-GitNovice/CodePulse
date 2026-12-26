"""Regression tests for all defects reported in acceptance_test_report.md."""
from __future__ import annotations

import asyncio
import json
import socket
from pathlib import Path

import pytest

from codepulse import headless
from codepulse.agent import Agent
from codepulse.agent.progress import ToolProgress, _failure_key
from codepulse.agent.repair_guard import RepairGuard
from codepulse.agent.runner_stream import strip_leaked_tool_markup
from codepulse.config import project_config_path
from codepulse.conversation import Conversation
from codepulse.llm import StreamEnd, TextComplete, TextDelta, ToolCallComplete, ToolResultBlock
from codepulse.permission import PermissionEngine
from codepulse.permission.scope import scope_for_turn
from codepulse.tool import Result, new_default_registry
from codepulse.tool import web
from codepulse.verification import CompletionTracker, task_status


# ── P0 (S03): RepairGuard greenfield / multi-deliverable deadlock ────────────


def test_s03_greenfield_cli_prompt_does_not_deadlock_on_new_test_file(tmp_path):
    (tmp_path / "REQUIREMENTS.md").write_text("# logaudit spec\n", encoding="utf-8")
    (tmp_path / "sample_logs.jsonl").write_text('{"ok": true}\n', encoding="utf-8")
    prompt = (
        "请先阅读 `REQUIREMENTS.md` 和 `sample_logs.jsonl` 样例结构，按需求从零实现 `logaudit` CLI 工具。"
        "请务必使用 `update_plan` 规划并跟踪阶段，完成包代码、`tests/test_logaudit.py`（至少6个测试）、"
        "实际运行生成 `audit_report.json` 与 `audit_report.md`（脱敏且精确跳过5条损坏行），"
        "运行 pytest 验收，最后用 `deliver` 交付主要产物。"
    )
    guard = RepairGuard(prompt, str(tmp_path))
    assert not guard.missing
    assert guard.block("write", {"path": "logaudit/__init__.py"}) is None
    assert guard.block("write", {"path": "logaudit/core.py"}) is None
    assert guard.block("write", {"path": "tests/test_logaudit.py"}) is None
    assert guard.block("run", {"command": "New-Item -ItemType Directory -Force -Path logaudit, tests"}) is None
    assert guard.block("run", {"command": "pytest -q"}) is None


def test_greenfield_with_incidental_modify_words_still_allows_new_files(tmp_path):
    prompt = (
        "按需求从零搭建 `logaudit` 工具，替换敏感字段并跳过失败行，"
        "完成 `logaudit/core.py`、`tests/test_logaudit.py`，最后运行 pytest。"
    )
    guard = RepairGuard(prompt, str(tmp_path))
    assert not guard.missing
    assert guard.block("write", {"path": "logaudit/core.py"}) is None
    assert guard.block("write", {"path": "tests/test_logaudit.py"}) is None


def test_real_missing_script_and_repair_target_remain_strictly_blocked(tmp_path):
    run_guard = RepairGuard("运行 scripts/verify.sh 并汇报输出", str(tmp_path))
    assert run_guard.block("write", {"path": "scripts/verify.sh"}).code == "missing_repair_target"

    fix_guard = RepairGuard("修复 missing.py 的 bug，并运行 pytest", str(tmp_path))
    assert fix_guard.block("write", {"path": "missing.py"}).code == "missing_repair_target"


# ── P1 (S04): PowerShell here-string scan limit & TaskScope ergonomics ───────


def test_s04_powershell_herestring_excel_script_not_blocked_by_scan_limit(tmp_path):
    body_lines = "\n".join(
        f'ws.write({i}, 0, f"Row {i}", fmt_text); ws.write_formula({i}, 1, "=IF(C{i+1}>=10,SUM(A1:A{i+1})*0.92,SUM(A1:A{i+1}))", fmt_num)'
        for i in range(85)
    )
    cmd = (
        '$py = "C:\\Users\\admin\\Desktop\\CodePulse\\.venv\\Scripts\\python.exe"\n'
        "$code = @'\n"
        "import xlsxwriter\n"
        'wb = xlsxwriter.Workbook("reconciled_budget.xlsx")\n'
        "ws = wb.add_worksheet()\n"
        "fmt_text = wb.add_format({'border': 1})\n"
        "fmt_num = wb.add_format({'num_format': '#,##0.00'})\n"
        f"{body_lines}\n"
        "wb.close()\n"
        "'@\n"
        "$code | & $py -"
    )
    engine = PermissionEngine(tmp_path, mode="bypassPermissions", user_dir=tmp_path / "u")
    s04_prompt = (
        "请阅读 `TASK.txt`，交叉核对 `budget.xlsx`、`contract_amendment.docx` 和 `memo.pdf` 三份文档，"
        "完成所有差异检查与 2026 Q4 核对总额计算，输出 `reconciliation.md` 和带真实 Excel 公式的 "
        "`reconciled_budget.xlsx`，并使用校验工具或公式重算确认无误。"
    )
    scope = scope_for_turn(s04_prompt, tmp_path)
    assert scope is not None and scope.active
    engine.set_scope(scope)

    dec = engine.check("run", {"command": cmd, "shell": "powershell"})
    assert dec.effect == "allow", dec

    # Deep real shell subshell nesting must still be denied.
    nested = "(" * 70 + "echo hi" + ")" * 70
    dec_nested = engine.check("run", {"command": nested, "shell": "powershell"})
    assert dec_nested.effect == "deny" and dec_nested.code == "rule"

    # Piping a here-string to Invoke-Expression / iex must still be scanned.
    iex_cmd = "@'\n" + "(" * 70 + "echo hi" + ")" * 70 + "\n'@ | iex"
    dec_iex = engine.check("run", {"command": iex_cmd, "shell": "powershell"})
    assert dec_iex.effect == "deny"


def test_s04_scope_allows_self_cleaning_scratch_doc_but_blocks_existing_file_delete(tmp_path):
    (tmp_path / "budget.xlsx").write_bytes(b"existing")
    scope = scope_for_turn("交叉核对三份文档并输出 reconciled_budget.xlsx", tmp_path)
    assert scope is not None and scope.active
    assert "python -" in scope.reminder()
    engine = PermissionEngine(tmp_path, mode="bypassPermissions", user_dir=tmp_path / "u")
    engine.set_scope(scope)

    scratch_cmd = (
        '$py = "python"; & $py -c "import xlsxwriter, os; '
        "wb=xlsxwriter.Workbook('_formula_test.xlsx'); wb.close(); "
        "os.remove('_formula_test.xlsx')\""
    )
    assert engine.check("run", {"command": scratch_cmd}).effect == "allow"

    # Deleting an already-existing document or any non-document file must stay blocked!
    existing_del = 'python -c "import os; os.remove(\'budget.xlsx\')"'
    assert engine.check("run", {"command": existing_del}).code == "task_scope"

    code_del = 'python -c "import os; os.remove(\'app.py\')"'
    assert engine.check("run", {"command": code_del}).code == "task_scope"


# ── P1: CompletionTracker false-positive partial / blocked fixes ─────────────


def test_s02_s07_apply_patch_covered_by_quoted_verified_test_runner(tmp_path):
    tracker = CompletionTracker(tmp_path)
    patch = (
        "*** Begin Patch\n"
        "*** Add File: orders/pricing.py\n+def price(): return 1\n"
        "*** Add File: tests/test_pricing.py\n+def test_price(): assert True\n"
        "*** End Patch"
    )
    tracker.observe(
        ToolCallComplete("p1", "apply_patch", {"patch": patch}),
        Result('{"ok": true}', verification={"scope": "written_content", "status": "passed", "postimage": {}}),
        read_only=False,
    )
    quoted_pytest = '"C:\\Users\\admin\\Desktop\\CodePulse\\.venv\\Scripts\\python.exe" -m pytest -q'
    tracker.observe(
        ToolCallComplete("r1", "run", {"command": quoted_pytest}),
        Result(json.dumps({"exit_code": 0, "stdout": "11 passed in 0.12s\n", "stderr": ""})),
        read_only=False,
    )
    tracker.observe(
        ToolCallComplete("v1", "verify_task", {}),
        Result(json.dumps({
            "status": "passed",
            "checks": [
                {"kind": "tool_result", "passed": True, "evidence": {"tool_id": "r1", "scope": "command_output"}},
                {"kind": "file_contains", "passed": True, "evidence": {"path": str(tmp_path / "orders/pricing.py")}},
            ],
        })),
        read_only=True,
    )
    report = tracker.assessment()
    assert report["status"] == "completed"
    assert report["unverified_operations"] == []


def test_s06_r1_readonly_invalid_arguments_cleared_by_subsequent_success(tmp_path):
    tracker = CompletionTracker(tmp_path)
    tracker.observe(
        ToolCallComplete("v_bad", "verify_task", {"checks": [{"kind": "bad"}]}),
        Result("schema error", True, "invalid_arguments"),
        read_only=True,
    )
    assert tracker.assessment()["status"] == "partial"

    tracker.observe(
        ToolCallComplete("v_ok", "verify_task", {"checks": [{"kind": "file", "path": "a.py"}]}),
        Result(json.dumps({
            "status": "passed",
            "checks": [{"kind": "file", "passed": True, "evidence": {"path": str(tmp_path / "a.py")}}],
        })),
        read_only=True,
    )
    assert tracker.assessment()["status"] == "completed"
    assert tracker.assessment()["failed_operations"] == []


def test_s06_r2_r3_s09_diagnostic_runs_and_passing_pytest_receipt(tmp_path):
    tracker = CompletionTracker(tmp_path)
    # Diagnostic compound readonly shell (S06_r2)
    tracker.observe(
        ToolCallComplete("d1", "run", {"command": 'git status --short 2>&1 & echo --- & dir /s /b 2>&1 | findstr /v ".git\\"'}),
        Result(json.dumps({"exit_code": 0, "stdout": "M app.py\n", "stderr": ""})),
        read_only=False,
    )
    # PowerShell Get-ChildItem pipeline (S09_r1)
    tracker.observe(
        ToolCallComplete(
            "d2",
            "run",
            {"command": 'powershell -NoProfile -Command "Get-ChildItem -Force | Select-Object Name,Length | Format-Table -AutoSize"'},
        ),
        Result(json.dumps({"exit_code": 0, "stdout": "service.log\n", "stderr": ""})),
        read_only=False,
    )
    # Version probe with PowerShell call operator (S10_r1)
    tracker.observe(
        ToolCallComplete(
            "d3",
            "run",
            {"command": '& "C:\\Python312\\python.exe" --version; & "C:\\Python312\\python.exe" -m pytest --version'},
        ),
        Result(json.dumps({"exit_code": 0, "stdout": "Python 3.12.14\n", "stderr": ""})),
        read_only=False,
    )
    # Pre-fix diagnostic failing pytest (S06_r2)
    tracker.observe(
        ToolCallComplete("t_fail", "run", {"command": '"C:\\Python312\\python.exe" -m pytest -q'}),
        Result(json.dumps({"exit_code": 1, "stdout": "1 failed\n", "stderr": ""}), True, "nonzero_exit"),
        read_only=False,
    )
    # Fix file & verify it
    tracker.observe(
        ToolCallComplete("w1", "write", {"path": "scripts/report.py"}),
        Result("saved", verification={"scope": "written_content", "status": "passed"}),
        read_only=False,
    )
    # Post-fix passing pytest (S06_r3: not explicitly listed in verify_task, yet cleanly passed)
    tracker.observe(
        ToolCallComplete("t_pass", "run", {"command": '"C:\\Python312\\python.exe" -m pytest -v'}),
        Result(json.dumps({"exit_code": 0, "stdout": "4 passed in 0.08s\n", "stderr": ""})),
        read_only=False,
    )
    tracker.observe(
        ToolCallComplete("v1", "verify_task", {}),
        Result(json.dumps({
            "status": "passed",
            "checks": [{"kind": "file_contains", "passed": True, "evidence": {"path": str(tmp_path / "scripts/report.py")}}],
        })),
        read_only=True,
    )
    report = tracker.assessment()
    assert report["status"] == "completed"
    assert report["failed_operations"] == []
    assert report["unverified_operations"] == []


def test_s08_git_stage_discharged_by_verified_git_commit_same_repo(tmp_path):
    tracker = CompletionTracker(tmp_path)
    tracker.observe(
        ToolCallComplete("s1", "git_stage", {"paths": ["src/exporter.py"]}),
        Result('{"ok": true}'),
        read_only=False,
    )
    assert tracker.assessment()["status"] == "partial"

    tracker.observe(
        ToolCallComplete("c1", "git_commit", {"message": "fix: escape CSV"}),
        Result('{"ok": true, "commit": "6539291"}'),
        read_only=False,
    )
    tracker.observe(
        ToolCallComplete("v1", "verify_task", {}),
        Result(json.dumps({
            "status": "passed",
            "checks": [{"kind": "tool_result", "passed": True, "evidence": {"tool_id": "c1"}}],
        })),
        read_only=True,
    )
    assert tracker.assessment()["status"] == "completed"
    assert tracker.assessment()["unverified_operations"] == []


def test_s01_smoke_s04_r1_recovered_task_scope_rejection_clears_blocked_status(tmp_path):
    tracker = CompletionTracker(tmp_path)
    # Task-scope rejection of intermediate helper .py script
    tracker.observe(
        ToolCallComplete("w_tmp", "write", {"path": "_build_reconciled.py"}),
        Result(
            "用户拒绝了权限请求：本轮是文档任务...",
            True,
            "permission_denied",
            verification={"scope": "task_scope_rejected", "status": "rejected"},
        ),
        read_only=False,
    )
    # Before recovery, still blocked!
    assert tracker.assessment()["status"] == "needs_attention"

    # Model switches to authorized write + verify_task
    tracker.observe(
        ToolCallComplete("w_doc", "write", {"path": "reconciliation.md"}),
        Result("saved", verification={"scope": "written_content", "status": "passed"}),
        read_only=False,
    )
    tracker.observe(
        ToolCallComplete("v1", "verify_task", {}),
        Result(json.dumps({
            "status": "passed",
            "checks": [{"kind": "file", "passed": True, "evidence": {"path": str(tmp_path / "reconciliation.md")}}],
        })),
        read_only=True,
    )
    report = tracker.assessment()
    assert report["status"] == "completed"
    assert report["failed_operations"] == []
    assert task_status(report, blocked=True) == "completed"

    # Meanwhile, a real default-mode permission_denied (without task_scope_rejected) MUST stay blocked.
    strict = CompletionTracker(tmp_path)
    strict.observe(
        ToolCallComplete("e1", "edit", {"path": "app.py"}),
        Result("用户拒绝了权限请求：该操作需要确认", True, "permission_denied"),
        read_only=False,
    )
    assert strict.assessment()["status"] == "needs_attention"


# ── P2 (S10): DSML stripping on wrap-up round & max_iterations outcome ───────


def test_s10_strip_leaked_tool_markup_removes_dsml_and_preserves_code_fences():
    leaked = (
        "环境已就绪：Python 3.12.14、pytest 9.1.1。现在开始处理 `mod_1.py`。\n\n"
        "<｜DSML｜ calls>\n"
        '<｜DSML｜ invoke name="write">\n'
        '<｜DSML｜ parameter name="path" string="true">mod_1.py</｜DSML｜ parameter>\n'
        '<｜DSML｜ parameter name="content" string="true">def compute_1(x):\n    """计算 ``x + 1``。"""\n    return x + 1\n</｜DSML｜ parameter>\n'
        "</｜DSML｜ invoke>\n"
        "</｜DSML｜ calls>"
    )
    cleaned = strip_leaked_tool_markup(leaked)
    assert "DSML" not in cleaned
    assert "环境已就绪：Python 3.12.14、pytest 9.1.1。现在开始处理 `mod_1.py`。" == cleaned

    # Truncated/unclosed DSML is also stripped.
    truncated = '进度已保存。\n<|DSML|calls><|DSML|invoke name="write"><|DSML|parameter name="path">a.py'
    assert strip_leaked_tool_markup(truncated) == "进度已保存。"

    # Code-fenced example discussing DSML is untouched.
    fenced = '示例：\n```text\n<｜DSML｜ calls><｜DSML｜ invoke name="write"></｜DSML｜ invoke></｜DSML｜ calls>\n```'
    assert strip_leaked_tool_markup(fenced) == fenced


def test_s10_headless_max_turns_strips_dsml_and_reports_max_iterations_outcome(tmp_path, monkeypatch):
    cfg_path = project_config_path(tmp_path)
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(
        "providers:\n"
        "  - name: primary\n"
        "    protocol: openai\n"
        "    api_key: local\n"
        "    model: fake-model\n",
        encoding="utf-8",
    )
    (tmp_path / "mod_1.py").write_text("def compute_1(x): return x + 1\n", encoding="utf-8")
    monkeypatch.setenv("CODEPULSE_HOME", str(tmp_path / "home"))

    class _Provider:
        model = "fake-model"
        name = "primary"

        def __init__(self):
            self.requests = []
            self.plans = [
                [
                    ToolCallComplete("c1", "read", {"path": "mod_1.py"}),
                    StreamEnd("tool_calls", 10, 5),
                ],
                [
                    TextDelta(
                        "已读取 `mod_1.py`，即将修改。\n\n"
                        '<｜DSML｜ calls><｜DSML｜ invoke name="write">'
                        '<｜DSML｜ parameter name="path">mod_1.py</｜DSML｜ parameter>'
                        "</｜DSML｜ invoke></｜DSML｜ calls>"
                    ),
                    TextComplete(),
                    StreamEnd("stop", 15, 10),
                ],
            ]

        async def stream(self, request, **_kwargs):
            self.requests.append(request)
            for ev in self.plans.pop(0):
                yield ev

        async def close(self):
            return None

    provider = _Provider()
    opts = headless.parse_args(
        ["--cwd", str(tmp_path), "--no-mcp", "--no-session", "--max-turns", "1", "--reasoning", "low", "修改 mod_1.py"]
    )
    assert opts.reasoning == "low"
    res = asyncio.run(
        headless.run_headless_async(
            opts,
            provider_factory=lambda cfg: provider,
            summary_factory=lambda cfg: None,
        )
    )
    assert res.exit_code == 1
    assert res.outcome == "max_iterations"
    assert "DSML" not in res.answer
    assert "已读取 `mod_1.py`" in res.answer
    # Wrap-up round explicitly instructed model that tools are disabled.
    assert len(provider.requests) == 2
    assert provider.requests[1].tools == []
    assert "最大工具执行轮数上限" in provider.requests[1].reminder


# ── P2 (S11): web_fetch fake-ip fast-fail, ToolProgress dedup & opt-in ───────


def test_s11_fake_ip_fast_fail_and_progress_dedup_and_env_opt_in(tmp_path, monkeypatch):
    monkeypatch.delenv("CODEPULSE_WEB_FETCH_ALLOW_FAKE_IP", raising=False)
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *args, **kwargs: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("198.18.0.251", 443))],
    )

    res = asyncio.run(web.WebFetch(tmp_path).execute({"url": "https://peps.python.org/pep-0695/"}))
    assert res.is_error and res.code == "web_fetch_error"
    assert "198.18.0.251" in res.content and "关掉代理" in res.content
    wire = json.loads(res.to_content())
    assert "环境级不可恢复" in wire["content"]
    assert "请勿继续重复调用 web_fetch" in wire["content"]
    assert "198.18.0.251" not in wire["content"]
    assert "fake-ip" not in wire["content"]
    assert "关掉代理" not in wire["content"]

    # ToolProgress collapses distinct URLs hitting the same environment-wide fake-ip block.
    c1 = ToolCallComplete("w1", "web_fetch", {"url": "https://peps.python.org/pep-0695/"})
    c2 = ToolCallComplete("w2", "web_fetch", {"url": "https://docs.python.org/3.12/whatsnew/3.12.html"})
    r1 = ToolResultBlock("w1", res.to_content(), True)
    r2 = ToolResultBlock("w2", res.to_content(), True)
    assert _failure_key(c1, r1) == _failure_key(c2, r2)

    # CompletionTracker degrades web_fetch errors once web_search succeeds.
    tracker = CompletionTracker(tmp_path)
    tracker.observe(c1, res, read_only=True)
    assert tracker.assessment()["status"] == "partial"
    tracker.observe(
        ToolCallComplete("s1", "web_search", {"query": "PEP 695 Python 3.12"}),
        Result('{"status": "ok", "results": [{"title": "PEP 695"}]}'),
        read_only=True,
    )
    assert tracker.assessment()["status"] == "answered"

    # Explicit opt-in permits domain-resolved fake-ip while still blocking literal fake-ip URLs.
    monkeypatch.setenv("CODEPULSE_WEB_FETCH_ALLOW_FAKE_IP", "1")
    host, addr = asyncio.run(web._public_target("https://peps.python.org/pep-0695/"))
    assert (host, addr) == ("peps.python.org", "198.18.0.251")
    with pytest.raises(web.WebError, match="fake-ip"):
        asyncio.run(web._public_target("https://198.18.0.251/pep-0695/"))
