"""Regression tests for E2E acceptance report fixes (P0/P1/P2)."""
from __future__ import annotations

import asyncio
import hashlib
import io
import json

import pytest

from codepulse.agent import Agent, CoreSessionService, Event, HeadlessProtocolServer, PlanMode
from codepulse.agent import headless_runtime as hr
from codepulse.agent.steering import SteerResult
from codepulse.conversation import Conversation
from codepulse.documents.document_validation import validate_file
from codepulse.llm import StreamEnd, TextDelta, ToolCallComplete
from codepulse.permission import PermissionEngine
from codepulse.permission.sandbox import PathSandbox
from codepulse.permission.scope import scope_for_turn
from codepulse.tool import Result, new_default_registry
from codepulse.verification import CompletionTracker


class _ScriptedProvider:
    name = model = "offline"
    context_window = 200_000
    capabilities = frozenset({"tool_use", "vision"})

    def __init__(self, scripts):
        self.scripts = list(scripts)
        self.requests = []

    async def stream(self, request):
        idx = len(self.requests)
        self.requests.append(request)
        for ev in self.scripts[idx]:
            yield ev


# ---------------------------------------------------------------------------
# P1: verify_task numeric equality & validate_file plain-text/.log support
# ---------------------------------------------------------------------------


def test_verify_task_json_value_numeric_equivalence_and_strict_bool(tmp_path):
    data_path = tmp_path / "summary.json"
    data_path.write_text(
        json.dumps({
            "total_approved_cny": 4020.0,
            "total_pending_cny": 1080.0,
            "count": 7,
            "flag_true": True,
            "flag_false": False,
            "nested": {"vals": [720.0, 100]},
            "as_str": "4020",
        }),
        encoding="utf-8",
    )
    registry = new_default_registry(tmp_path)

    async def _run(checks):
        return await registry.execute("verify_task", {"checks": checks})

    ok_res = asyncio.run(_run([
        {"kind": "json_value", "path": "summary.json", "key": "total_approved_cny", "expected": 4020},
        {"kind": "json_value", "path": "summary.json", "key": "total_pending_cny", "expected": 1080},
        {"kind": "json_value", "path": "summary.json", "key": "count", "expected": 7.0},
        {"kind": "json_value", "path": "summary.json", "key": "nested", "expected": {"vals": [720, 100.0]}},
        {"kind": "json_value", "path": "summary.json", "key": "flag_true", "expected": True},
        {"kind": "json_value", "path": "summary.json", "key": "flag_false", "expected": False},
    ]))
    assert not ok_res.is_error, ok_res.content
    assert json.loads(ok_res.content)["status"] == "passed"

    for key, expected in (
        ("flag_true", 1),
        ("flag_false", 0),
        ("flag_false", 0.0),
        ("as_str", 4020),
        ("total_approved_cny", 4020.01),
    ):
        bad = asyncio.run(_run([
            {"kind": "json_value", "path": "summary.json", "key": key, "expected": expected},
        ]))
        assert bad.is_error, f"expected mismatch for {key}={expected!r}"


def test_validate_file_supports_log_and_structured_text_formats(tmp_path):
    log_file = tmp_path / "rejected_lines.log"
    log_file.write_text("line 3: bad json\nline 6: truncated\n", encoding="utf-8")
    assert validate_file(log_file)["status"] == "structure_valid"

    jsonl_ok = tmp_path / "events.jsonl"
    jsonl_ok.write_text('{"id": 1}\n{"id": 2}\n', encoding="utf-8")
    rep_jsonl = validate_file(jsonl_ok)
    assert rep_jsonl["status"] == "structure_valid" and rep_jsonl["rows"] == 2

    jsonl_bad = tmp_path / "broken.jsonl"
    jsonl_bad.write_text('{"id": 1}\n{not json}\n', encoding="utf-8")
    assert validate_file(jsonl_bad)["status"] == "invalid"

    yaml_ok = tmp_path / "gate.yaml"
    yaml_ok.write_text("max_error_rate_pct: 5.0\n", encoding="utf-8")
    assert validate_file(yaml_ok)["status"] == "structure_valid"

    unknown = tmp_path / "blob.unknown"
    unknown.write_bytes(b"abc")
    assert validate_file(unknown)["status"] == "unsupported"

    registry = new_default_registry(tmp_path)
    res = asyncio.run(registry.execute("verify_task", {"checks": [{"kind": "file", "path": "rejected_lines.log"}]}))
    assert not res.is_error and json.loads(res.content)["status"] == "passed"


# ---------------------------------------------------------------------------
# P0: TaskScope multiline/list JSON outputs, non-root manifest.json, and steer sync
# ---------------------------------------------------------------------------


def test_task_scope_allows_multiline_listed_json_and_nonroot_manifest(tmp_path):
    t09_prompt = (
        "请先阅读 NOTES.md 和 data/employees.csv，分步完成以下 4 个文件并逐一校验：\n"
        "1. outputs/active_emails.txt（每行一个在职员工 email，按字母升序）\n"
        "2. outputs/department_stats.json（键为部门名，值为包含 active_count、inactive_count 的对象）\n"
        "3. outputs/roster_report.md（可读汇总报告，含在职总人数、各部门分布）\n"
        "4. outputs/changelog.txt（说明本次处理日期、输入文件行数与输出文件清单）\n"
    )
    scope = scope_for_turn(t09_prompt, tmp_path)
    assert scope is not None and scope.active
    engine = PermissionEngine(tmp_path, mode="bypassPermissions", user_dir=tmp_path / "u")
    engine.set_scope(scope)

    # Explicitly listed JSON output is allowed while project code stays fenced.
    assert engine.check("write", {"path": "outputs/department_stats.json", "content": "{}"}).effect == "allow"
    assert engine.check("write", {"path": "manage.py", "content": "# code"}).code == "task_scope"
    assert engine.check("run", {"command": "python manage.py migrate"}).code == "task_scope"

    # Non-root release_pack/manifest.json is allowed when explicitly requested; root manifest.json & package.json stay blocked.
    manifest_prompt = (
        "完成以下汇总报告和交付清单：\n"
        "1. release_pack/manifest.json\n"
        "2. manifest.json\n"
        "3. package.json\n"
        "4. release_pack/report.md\n"
    )
    mscope = scope_for_turn(manifest_prompt, tmp_path)
    assert mscope is not None and mscope.active
    mengine = PermissionEngine(tmp_path, mode="bypassPermissions", user_dir=tmp_path / "u")
    mengine.set_scope(mscope)
    assert mengine.check("write", {"path": "release_pack/manifest.json", "content": "{}"}).effect == "allow"
    assert mengine.check("write", {"path": "manifest.json", "content": "{}"}).code == "task_scope"
    assert mengine.check("write", {"path": "package.json", "content": "{}"}).code == "task_scope"

    # Read-only input JSON and negated JSON outputs must stay fenced.
    read_prompt = "请先阅读以下输入文件：\n1. data/input.json\n不要生成 outputs/debug.json，最后写一份实验报告。"
    rscope = scope_for_turn(read_prompt, tmp_path)
    assert rscope is not None and rscope.active
    rengine = PermissionEngine(tmp_path, mode="bypassPermissions", user_dir=tmp_path / "u")
    rengine.set_scope(rscope)
    assert rengine.check("write", {"path": "data/input.json", "content": "{}"}).code == "task_scope"
    assert rengine.check("write", {"path": "outputs/debug.json", "content": "{}"}).code == "task_scope"


def test_task_scope_updates_allow_paths_on_mid_turn_steer(tmp_path):
    (tmp_path / "notes.txt").write_text("seed", encoding="utf-8")

    class _SteerProvider(_ScriptedProvider):
        async def stream(self, request):
            idx = len(self.requests)
            self.requests.append(request)
            if idx == 0:
                yield ToolCallComplete("r1", "read", {"path": "notes.txt"})
                agent.steer(
                    "【中途修改要求】请立即应用以下变更后再交付：\n"
                    "1. outputs/extra_stats.json 中必须新增字段 remote_count；\n"
                    "2. 在 outputs/roster_report.md 中说明变更。"
                )
                yield StreamEnd(stop_reason="tool_calls")
            else:
                for ev in self.scripts[idx - 1]:
                    yield ev

    asked = []

    async def deny(req):
        asked.append(req)
        return "deny"

    provider = _SteerProvider([
        [
            ToolCallComplete("w1", "write", {"path": "outputs/extra_stats.json", "content": '{"remote_count": 2}'}),
            ToolCallComplete("w2", "write", {"path": "outputs/roster_report.md", "content": "# Report"}),
            StreamEnd(stop_reason="tool_calls"),
        ],
        [
            ToolCallComplete("v1", "verify_task", {"checks": [
                {"kind": "json_value", "path": "outputs/extra_stats.json", "key": "remote_count", "expected": 2},
                {"kind": "file_contains", "path": "outputs/roster_report.md", "contains": "# Report"},
            ]}),
            StreamEnd(stop_reason="tool_calls"),
        ],
        [TextDelta("已完成全部输出并核验。"), StreamEnd()],
    ])
    engine = PermissionEngine(tmp_path, mode="bypassPermissions", user_dir=tmp_path / "u")
    agent = Agent(provider, new_default_registry(tmp_path), permission_engine=engine, permission_prompt=deny)
    conv = Conversation()
    conv.add_user("请阅读 notes.txt 并生成汇总报告 outputs/roster_report.md")

    async def _run():
        return [ev async for ev in agent.run(conv)]

    events = asyncio.run(_run())
    assert not asked
    assert (tmp_path / "outputs" / "extra_stats.json").is_file()
    assert agent.completion_report["status"] == "completed"
    assert events[-1].task_status == "completed"


# ---------------------------------------------------------------------------
# P0: CompletionTracker operation resolution, probes, tests, scripts, delivery_gaps
# ---------------------------------------------------------------------------


def test_completion_tracker_readonly_probes_and_verified_test_cover_code_edits(tmp_path):
    tracker = CompletionTracker(tmp_path)
    # Read-only shell & python inspection probes (like T02, T07, T03, T10)
    tracker.observe(ToolCallComplete("r1", "run", {"command": "dir /s /b"}), Result('{"exit_code":0,"stdout":""}'), read_only=False)
    tracker.observe(ToolCallComplete("r2", "run", {"command": "git status & git log --oneline -10"}), Result('{"exit_code":0,"stdout":""}'), read_only=False)
    tracker.observe(ToolCallComplete("r3", "run", {"command": 'python -c "import openpyxl, shutil; print(openpyxl.__version__, shutil.which(\'soffice\'))"'}), Result('{"exit_code":0,"stdout":"3.1 None"}'), read_only=False)
    tracker.observe(ToolCallComplete("r4", "run", {"command": 'where soffice 2>nul & if exist "C:\\Program Files\\LibreOffice\\program\\soffice.exe" echo LO_FOUND'}), Result('{"exit_code":0,"stdout":""}'), read_only=False)

    # Failed test run before fix (same test scope as post-fix run, verbosity may vary)
    tracker.observe(ToolCallComplete("f2", "run", {"command": "python -m pytest -q"}), Result("1 failed", True, "nonzero_exit"), read_only=False)

    # Code edits alone without passing tests or verify_task must stay partial!
    tracker.observe(ToolCallComplete("e1", "edit", {"path": "pkg/utils.py", "new_string": "x = 1"}), Result("ok"), read_only=False)
    tracker.observe(ToolCallComplete("e2", "edit", {"path": "pkg/cli.py", "new_string": "return 2"}), Result("ok"), read_only=False)
    assert tracker.assessment()["status"] == "partial"

    # Passing pytest run + verify_task(tool_result)
    tracker.observe(ToolCallComplete("t1", "run", {"command": "python -m pytest -v"}), Result('{"exit_code":0,"stdout":"3 passed"}'), read_only=False)
    tracker.observe(
        ToolCallComplete("v1", "verify_task", {"checks": [{"kind": "tool_result", "tool_id": "t1", "contains": "3 passed"}]}),
        Result(json.dumps({
            "status": "passed",
            "checks": [{"kind": "tool_result", "passed": True, "evidence": {"tool_id": "t1"}}],
        })),
        read_only=True,
    )
    report = tracker.assessment()
    assert report["status"] == "completed"
    assert report["failed_operations"] == []
    assert report["unverified_operations"] == []

    # Different test scope / invalid flag failure must NOT be silently cleared by an unrelated pytest run.
    mismatch = CompletionTracker(tmp_path)
    mismatch.observe(ToolCallComplete("f1", "run", {"command": "pytest --nonexistent-turbo-flag -q"}), Result("err", True, "nonzero_exit"), read_only=False)
    mismatch.observe(ToolCallComplete("t1", "run", {"command": "python -m pytest -q"}), Result('{"exit_code":0,"stdout":"3 passed"}'), read_only=False)
    assert mismatch.assessment()["status"] == "partial"


def test_completion_tracker_never_auto_clears_blocked_or_missing_file_failures(tmp_path):
    tracker = CompletionTracker(tmp_path)
    tracker.observe(ToolCallComplete("w1", "write", {"path": "outputs/sum.txt"}), Result("denied", True, "permission_denied"), read_only=False)
    report = tracker.assessment()
    assert report["status"] == "needs_attention"
    assert len(report["failed_operations"]) == 1

    # Mutating python -c without verification remains partial.
    t2 = CompletionTracker(tmp_path)
    t2.observe(ToolCallComplete("m1", "run", {"command": 'python -c "open(\'x.txt\', \'w\').write(\'1\')"'}), Result('{"exit_code":0,"stdout":""}'), read_only=False)
    assert t2.assessment()["status"] == "partial"


def test_completion_tracker_script_recovery_and_temp_cleanup_and_decode_recovery(tmp_path):
    (tmp_path / "outputs").mkdir()
    (tmp_path / "outputs" / "metrics_report.json").write_text('{"total": 100}', encoding="utf-8")
    tracker = CompletionTracker(tmp_path)

    # T05: read decode_error -> recovered via python gb18030 -> write script -> failed run -> edit script -> ok run -> verify output
    tracker.observe(ToolCallComplete("rd1", "read", {"path": "data/metrics.csv"}), Result("decode error", True, "decode_error"), read_only=True)
    tracker.observe(ToolCallComplete("pr1", "run", {"command": 'python -c "from pathlib import Path; print(Path(\'data/metrics.csv\').read_bytes().decode(\'gb18030\'))"'}), Result("ok"), read_only=False)
    tracker.observe(ToolCallComplete("ws1", "write", {"path": "scripts/build_report.py", "content": "OUT = 'outputs/metrics_report.json'\n"}), Result("ok"), read_only=False)
    tracker.observe(ToolCallComplete("fr1", "run", {"command": "python scripts/build_report.py"}), Result("err", True, "nonzero_exit"), read_only=False)
    tracker.observe(ToolCallComplete("es1", "edit", {"path": "scripts/build_report.py", "new_string": "text = raw.decode('gb18030')"}), Result("ok"), read_only=False)
    tracker.observe(ToolCallComplete("sr1", "run", {"command": "python scripts/build_report.py && echo OK"}), Result("ok"), read_only=False)
    tracker.observe(
        ToolCallComplete("v1", "verify_task", {"checks": [{"kind": "json_value", "path": "outputs/metrics_report.json", "key": "total", "expected": 100}]}),
        Result(json.dumps({
            "status": "passed",
            "checks": [{
                "kind": "json_value",
                "passed": True,
                "condition": {"kind": "json_value", "path": "outputs/metrics_report.json", "key": "total", "expected": 100},
                "evidence": {"path": str((tmp_path / "outputs" / "metrics_report.json").resolve())},
            }],
        })),
        read_only=True,
    )
    rep = tracker.assessment()
    assert rep["status"] == "completed"
    assert rep["failed_operations"] == []
    assert rep["unverified_operations"] == []

    # delivery_gaps accepts script-generated verified file without write tool receipt.
    gaps = tracker.delivery_gaps("生成 outputs/metrics_report.json 并验证", PathSandbox(tmp_path))
    assert gaps == []


def test_completion_tracker_supersedes_case_typo_and_token_covered_recheck_only(tmp_path):
    p = str((tmp_path / "brief.md").resolve())
    tracker = CompletionTracker(tmp_path)
    tracker.observe(ToolCallComplete("w", "write", {"path": "brief.md", "content": "Rows excluded | 4"}), Result("ok"), read_only=False)
    # Typo check fails ("rows" vs "Rows")
    tracker.observe(
        ToolCallComplete("v1", "verify_task", {}),
        Result(json.dumps({
            "status": "failed",
            "checks": [
                {"kind": "file_contains", "passed": True, "condition": {"kind": "file_contains", "path": "brief.md", "contains": "4"}, "evidence": {"path": p}},
                {"kind": "file_contains", "passed": False, "condition": {"kind": "file_contains", "path": "brief.md", "contains": "rows excluded | 4"}, "evidence": {"path": p}},
            ],
        }), True, "verification_failed"),
        read_only=True,
    )
    assert tracker.assessment()["status"] == "partial"

    # Re-running only the already-passing check ("4") MUST NOT clear the failed check!
    tracker.observe(
        ToolCallComplete("v2", "verify_task", {}),
        Result(json.dumps({
            "status": "passed",
            "checks": [
                {"kind": "file_contains", "passed": True, "condition": {"kind": "file_contains", "path": "brief.md", "contains": "4"}, "evidence": {"path": p}},
            ],
        })),
        read_only=True,
    )
    assert tracker.assessment()["status"] == "partial"

    # Passing corrected case check ("Rows excluded | 4") supersedes the typo failure!
    tracker.observe(
        ToolCallComplete("v3", "verify_task", {}),
        Result(json.dumps({
            "status": "passed",
            "checks": [
                {"kind": "file_contains", "passed": True, "condition": {"kind": "file_contains", "path": "brief.md", "contains": "Rows excluded | 4"}, "evidence": {"path": p}},
            ],
        })),
        read_only=True,
    )
    assert tracker.assessment()["status"] == "completed"


def test_completion_tracker_git_stage_commit_and_temp_patch_deletion(tmp_path):
    out_file = tmp_path / "deliverables" / "out.md"
    out_file.parent.mkdir(parents=True)
    out_file.write_text("# Out\n", encoding="utf-8")

    # T03-r2: temp script created and deleted via apply_patch
    tracker = CompletionTracker(tmp_path)
    add_patch = "*** Begin Patch\n*** Add File: build_tmp.py\n+OUT = 'deliverables/out.md'\n*** End Patch"
    del_patch = "*** Begin Patch\n*** Delete File: build_tmp.py\n*** End Patch"
    tracker.observe(ToolCallComplete("p1", "apply_patch", {"patch": add_patch}), Result("ok"), read_only=False)
    tracker.observe(ToolCallComplete("r1", "run", {"command": "python build_tmp.py"}), Result("ok"), read_only=False)
    tracker.observe(ToolCallComplete("p2", "apply_patch", {"patch": del_patch}), Result("ok"), read_only=False)
    tracker.observe(
        ToolCallComplete("v1", "verify_task", {}),
        Result(json.dumps({
            "status": "passed",
            "checks": [{"kind": "file", "passed": True, "evidence": {"path": str(out_file.resolve())}}],
        })),
        read_only=True,
    )
    assert tracker.assessment()["status"] == "completed"

    # Structured git_stage + git_commit + git_status/git_log
    gtracker = CompletionTracker(tmp_path)
    gtracker.observe(ToolCallComplete("gs", "git_stage", {"paths": ["a.py"]}), Result('{"exit_code":0}'), read_only=False)
    gtracker.observe(ToolCallComplete("gc", "git_commit", {"message": "fix"}), Result('{"exit_code":0,"commit":"abc123"}'), read_only=False)
    gtracker.observe(ToolCallComplete("gl", "git_log", {"limit": 1}), Result('{"commits":[{"hash":"abc123"}]}'), read_only=True)
    assert gtracker.assessment()["status"] == "completed"


def test_delivery_gaps_handles_cleaned_up_temp_helper_script_and_compound_del(tmp_path):
    out_csv = tmp_path / "outputs" / "expenses_summary.csv"
    out_csv.parent.mkdir(parents=True)
    out_csv.write_text("category,approved_usd\nAds,150.00\n", encoding="utf-8")
    tmp_script = tmp_path / ".tmp_check.py"
    script_body = "print('ok')\n"
    tmp_script.write_text(script_body, encoding="utf-8")

    tracker = CompletionTracker(tmp_path)
    tracker.observe(
        ToolCallComplete("w_tmp", "write", {"path": ".tmp_check.py", "content": script_body}),
        Result("saved", verification={"status": "passed", "scope": "written_content",
                                      "sha256": hashlib.sha256(script_body.encode()).hexdigest()}),
        read_only=False,
    )
    tracker.observe(ToolCallComplete("r_tmp", "run", {"command": "python .tmp_check.py"}), Result("ok"), read_only=False)
    tmp_script.unlink()
    tracker.observe(ToolCallComplete("d_tmp", "run", {"command": "del .tmp_check.py && dir outputs"}), Result("ok"), read_only=False)
    tracker.observe(
        ToolCallComplete("v1", "verify_task", {}),
        Result(json.dumps({
            "status": "passed",
            "checks": [{"kind": "file", "passed": True, "evidence": {"path": str(out_csv.resolve())}}],
        })),
        read_only=True,
    )
    rep = tracker.assessment()
    assert rep["status"] == "completed"
    assert str(tmp_script.resolve()) not in rep["delivery"]["artifacts"]
    gaps = tracker.delivery_gaps("生成 outputs/expenses_summary.csv 并验证", PathSandbox(tmp_path))
    assert gaps == []


def test_repair_guard_does_not_leak_log_filename_stem_into_json_keys(tmp_path):
    from codepulse.agent.repair_guard import RepairGuard

    (tmp_path / "README.md").write_text("readme", encoding="utf-8")
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "build_report.py").write_text("print(1)\n", encoding="utf-8")
    goal = (
        "请先阅读 README.md，尝试运行 scripts/build_report.py，并根据实际报错排查并修复所有问题。\n"
        "正确处理损坏的 JSONL 行（将损坏行记录到 outputs/rejected_lines.log）。"
        "最终运行修复后的脚本并验证 outputs/metrics_report.json 与 outputs/rejected_lines.log 完全准确。"
    )
    guard = RepairGuard(goal, str(tmp_path))
    assert "rejected_lines" not in guard.targets
    assert guard.block("run", {"command": 'python -c "print(\'outputs/metrics_report.json\', \'outputs/rejected_lines.log\')"'}) is None


# ---------------------------------------------------------------------------
# P1: Daemon run_turn ok & exit_code alignment with task_status
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("statuses,expected_oks,expected_last_ok", [
    (["completed"], [True], True),
    (["partial"], [False], False),
    (["blocked"], [False], False),
    (["partial", "completed"], [False, True], True),
    (["completed", "blocked"], [True, False], False),
])
def test_daemon_run_turn_ok_and_last_turn_ok_align_with_task_status(statuses, expected_oks, expected_last_ok):
    class _StatusAgent:
        cwd = "/repo"

        def __init__(self, seq):
            self._seq = list(seq)
            self._i = 0

        async def run(self, conv, mode=PlanMode.NORMAL):
            st = self._seq[self._i]
            self._i += 1
            yield Event(text=f"turn:{st}", text_done=True)
            yield Event(done=True, outcome="answered", task_status=st, stop_reason="end_turn")

        def steer(self, text, *, images=(), attachment_context=""):
            return SteerResult(steered=True, reason="ok", steering_id="s")

        def unsteer(self, identity):
            return False

    async def _exercise():
        frames = []
        server = HeadlessProtocolServer(CoreSessionService(_StatusAgent(statuses), Conversation()), frames.append)
        for idx, _ in enumerate(statuses, 1):
            await server.handle_line(json.dumps({"id": idx, "op": "run_turn", "prompt": f"p{idx}"}))
        resps = [f for f in frames if f.get("type") == "response" and f.get("op") == "run_turn"]
        assert [r["ok"] for r in resps] == expected_oks
        for r, st in zip(resps, statuses):
            assert r["task_status"] == st
            if st in {"partial", "blocked"}:
                assert r["error"] == st
        assert server.last_turn_ok is expected_last_ok

    asyncio.run(_exercise())


def test_daemon_main_returns_nonzero_when_last_turn_blocked(tmp_path, monkeypatch):
    class _BlockedAgent:
        cwd = str(tmp_path)

        async def run(self, conv, mode=PlanMode.NORMAL):
            yield Event(text="blocked", text_done=True)
            yield Event(done=True, outcome="answered", task_status="blocked", stop_reason="end_turn")

        def steer(self, text, *, images=(), attachment_context=""):
            return SteerResult(steered=False, reason="idle")

        def unsteer(self, identity):
            return False

    async def _noop():
        return None

    monkeypatch.setattr(
        hr,
        "_build_daemon_service",
        lambda *_a, **_kw: (CoreSessionService(_BlockedAgent(), Conversation()), _noop),
    )
    stdin_lines = (
        json.dumps({"id": 1, "op": "run_turn", "prompt": "do work"}) + "\n"
        + json.dumps({"id": 2, "op": "shutdown"}) + "\n"
    )
    out = io.StringIO()
    monkeypatch.setattr("sys.stdin", io.StringIO(stdin_lines))
    monkeypatch.setattr("sys.stdout", out)
    rc = hr.main(["--cwd", str(tmp_path)])
    assert rc == 1
    frames = [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]
    turn_resp = next(f for f in frames if f.get("type") == "response" and f.get("op") == "run_turn")
    assert turn_resp["ok"] is False and turn_resp["task_status"] == "blocked"


# ---------------------------------------------------------------------------
# P2: PowerShell here-string scanning & Git tool goal-triggered disclosure
# ---------------------------------------------------------------------------


def test_powershell_herestring_python_script_not_blocked_while_denies_still_hold(tmp_path):
    user_dir = tmp_path / "u"
    user_dir.mkdir()
    (user_dir / "permissions.yaml").write_text(
        'rules:\n  - rule: "run(git push*)"\n    effect: deny\n',
        encoding="utf-8",
    )
    engine = PermissionEngine(tmp_path, mode="bypassPermissions", user_dir=user_dir, sandbox=PathSandbox(tmp_path))

    # Large Python script with >70 parenthesized calls and markdown backticks in a PS here-string
    body_lines = [
        "from pathlib import Path",
        "md = []",
        *[f'md.append(f"- row `col_{i}`: {{len(str({i}))}}")' for i in range(80)],
        'print("ok", len(md))',
    ]
    herestring_cmd = "$py = @'\n" + "\n".join(body_lines) + "\n'@\n$py | & python -"
    dec = engine.check("run", {"command": herestring_cmd, "shell": "powershell"})
    assert dec.effect == "allow", dec

    # Deny rule inside here-string MUST still be blocked!
    bad_herestring = "$s = @'\ngit push origin main\n'@\n$s | powershell -"
    assert engine.check("run", {"command": bad_herestring, "shell": "powershell"}).effect == "deny"

    # Genuine >64 nested subshells outside here-string MUST still fail closed!
    subshell_flood = "; ".join(f"(echo {i})" for i in range(70))
    flood_dec = engine.check("run", {"command": subshell_flood, "shell": "powershell"})
    assert flood_dec.effect == "deny" and "嵌套命令层级" in flood_dec.reason


def test_git_goal_preloads_structured_git_tools_in_adaptive_mode(tmp_path):
    provider = _ScriptedProvider([[TextDelta("ok"), StreamEnd()]])
    agent = Agent(
        provider,
        new_default_registry(tmp_path),
        tool_loading="adaptive",
        permission_engine=PermissionEngine(tmp_path, user_dir=tmp_path / "u", mode="bypassPermissions"),
    )
    conv = Conversation()
    conv.add_user("请查看 git status 与 git log，修复后仅暂存并提交修改文件")
    asyncio.run(_drain(agent, conv))
    exposed = {d["name"] for d in provider.requests[0].tools}
    assert {"git_status", "git_diff", "git_log", "git_stage", "git_unstage", "git_commit"} <= exposed
    environment = provider.requests[0].system.environment
    assert "优先用 git_* 工具" in environment and "提交前看 staged diff" in environment

    # Non-git goal keeps git write tools deferred
    provider2 = _ScriptedProvider([[TextDelta("ok"), StreamEnd()]])
    agent2 = Agent(
        provider2,
        new_default_registry(tmp_path),
        tool_loading="adaptive",
        permission_engine=PermissionEngine(tmp_path, user_dir=tmp_path / "u", mode="bypassPermissions"),
    )
    conv2 = Conversation()
    conv2.add_user("读取 notes.txt 并总结要点")
    asyncio.run(_drain(agent2, conv2))
    exposed2 = {d["name"] for d in provider2.requests[0].tools}
    assert "git_commit" not in exposed2 and "git_stage" not in exposed2


async def _drain(agent, conv):
    return [ev async for ev in agent.run(conv)]
