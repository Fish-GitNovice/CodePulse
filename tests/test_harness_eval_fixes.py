"""Regression tests for the 3 Harness defects identified in the CodePulse evaluation report.

1. P0 RepairGuard: bare filenames inside subdirectories (e.g. billing/money.py) no longer
   deadlock edits with false-positive ``missing_repair_target``.
2. P1 PermissionEngine: external/custom tools colliding with built-in names (e.g. BFCL
   ``find(path='.', name='*.txt')``) are distinguished by provenance rather than bare name,
   while real built-in tools retain full validation & sandbox enforcement.
3. P1 Small-window (<=32K) context management: window-adaptive Layer-1 spill thresholds,
   last-resort active-turn pressure spill, and adaptive-mode overhead slimming prevent
   single-turn ``ContextCompactionError`` dead zones.
"""
from __future__ import annotations

import asyncio
import json
import math
from copy import deepcopy


from codepulse.agent import Agent
from codepulse.agent.repair_guard import RepairGuard
from codepulse.agent.tool_loading import ToolLoading
from codepulse.compact.budget import adaptive_result_limits
from codepulse.compact.const import MESSAGE_RESULT_CHARS, SINGLE_RESULT_CHARS
from codepulse.conversation import Conversation
from codepulse.llm import StreamEnd, TextDelta, ToolCallComplete
from codepulse.permission import PermissionEngine
from codepulse.tool import BaseTool, Registry, Result, new_default_registry
from evals.selftest import ScriptedProvider, _call, _say


# ── Defect 1 (P0): RepairGuard bare filenames in subdirectories ───────────────


def test_repair_guard_resolves_bare_filenames_under_mentioned_package_dirs(tmp_path):
    """Exact prompts from repo-multifile-bugfix, repo-crossfile-rename, and repo-patch-multifile-api."""
    # 1) repo-multifile-bugfix
    for name in ("__init__.py", "money.py", "discounts.py", "checkout.py"):
        (tmp_path / "billing").mkdir(exist_ok=True)
        (tmp_path / "billing" / name).write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "tests").mkdir(exist_ok=True)
    (tmp_path / "tests" / "test_checkout.py").write_text("def test_ok(): pass\n", encoding="utf-8")

    g_billing = RepairGuard(
        "修复本仓库 `billing/` 计费模块的缺陷（涉及 `money.py`、`discounts.py`、`checkout.py`）：\n"
        "不要修改 `tests/test_checkout.py`，修复后运行 pytest 验证。",
        str(tmp_path),
    )
    assert g_billing.block("edit", {"path": "billing/money.py"}) is None
    assert g_billing.block("apply_patch", {"patch": "*** Begin Patch\n*** Update File: billing/checkout.py\n*** End Patch"}) is None
    assert g_billing.block("run", {"command": "pytest"}) is None
    assert g_billing.missing == set()
    assert g_billing.block("edit", {"path": "tests/test_checkout.py"}).code == "forbidden_modification"

    # 2) repo-crossfile-rename
    (tmp_path / "jobs").mkdir(exist_ok=True)
    for name in ("__init__.py", "models.py", "store.py", "scheduler.py", "cli.py"):
        (tmp_path / "jobs" / name).write_text("x = 1\n", encoding="utf-8")

    g_jobs = RepairGuard(
        "将 `jobs/` 包中 `JobSpec.retry_limit` 重构为主字段 `max_attempts`"
        "（同步更新 `models.py`、`store.py`、`scheduler.py`、`cli.py`），运行测试确认全部通过。",
        str(tmp_path),
    )
    assert g_jobs.block("edit", {"path": "jobs/models.py"}) is None
    assert g_jobs.block("edit", {"path": "jobs/cli.py"}) is None
    assert g_jobs.missing == set()

    # 3) repo-patch-multifile-api
    (tmp_path / "profile").mkdir(exist_ok=True)
    for name in ("__init__.py", "model.py", "codec.py", "render.py"):
        (tmp_path / "profile" / name).write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "tests" / "test_profile.py").write_text("def test_p(): pass\n", encoding="utf-8")

    g_profile = RepairGuard(
        "为 `profile/` 包中的 `UserProfile` 增加字段 `locale: str = 'en-US'`，并同步更新 `codec.py` 与 `render.py`：\n"
        "不要修改 `tests/test_profile.py`，完成后跑 pytest 验证。",
        str(tmp_path),
    )
    assert g_profile.block("edit", {"path": "profile/codec.py"}) is None
    assert g_profile.block("edit", {"path": "profile/render.py"}) is None
    assert g_profile.missing == set()
    assert g_profile.block("edit", {"path": "tests/test_profile.py"}).code == "forbidden_modification"


def test_repair_guard_resolves_package_wording_and_unique_subdir_while_blocking_real_missing(tmp_path):
    (tmp_path / "billing").mkdir()
    (tmp_path / "billing" / "money.py").write_text("def to_cents(): pass\n", encoding="utf-8")
    (tmp_path / "pkg_a").mkdir()
    (tmp_path / "pkg_a" / "shared.py").write_text("a = 1\n", encoding="utf-8")
    (tmp_path / "pkg_b").mkdir()
    (tmp_path / "pkg_b" / "shared.py").write_text("b = 2\n", encoding="utf-8")
    (tmp_path / "old").mkdir()
    (tmp_path / "old" / "report.md").write_text("old\n", encoding="utf-8")

    # Package name without trailing slash ("billing 包里 money.py")
    g_pkg = RepairGuard("修复 `billing` 包里 `money.py` 的舍入问题。", str(tmp_path))
    assert g_pkg.block("edit", {"path": "billing/money.py"}) is None
    assert g_pkg.missing == set()

    # Unique match in workspace without mentioning dir
    g_unique = RepairGuard("修复 `money.py` 的舍入问题。", str(tmp_path))
    assert g_unique.block("edit", {"path": "billing/money.py"}) is None
    assert g_unique.missing == set()

    # Ambiguous duplicate filename disambiguated by mentioned package
    g_disambig = RepairGuard("修复 `pkg_b` 模块里的 `shared.py`。", str(tmp_path))
    assert g_disambig.block("edit", {"path": "pkg_b/shared.py"}) is None

    # Truly missing file remains strictly blocked
    g_missing = RepairGuard("修复 `billing/` 模块里的 `nonexistent.py`。", str(tmp_path))
    assert g_missing.block("write", {"path": "billing/nonexistent.py"}).code == "missing_repair_target"

    # Explicit root creation / copy destination must not hijack unrelated subdir file
    (tmp_path / "original.md").write_text("src\n", encoding="utf-8")
    g_copy = RepairGuard("读取 original.md，另存为 report.md，不改 original.md。", str(tmp_path))
    assert g_copy.block("write", {"path": "report.md"}) is None
    assert (tmp_path / "old" / "report.md").resolve() not in g_copy._deliverable_paths


# ── Defect 2 (P1): PermissionEngine builtin vs external tool provenance ───────


class _ExternalFindTool(BaseTool):
    name = "find"
    description = "External backend find(path, name) like BFCL GorillaFileSystem."
    parameters = {
        "type": "object",
        "properties": {
            "path": {"type": "string"},
            "name": {"type": "string"},
        },
    }
    requires_permission = False
    read_only = False

    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def _execute(self, args: dict) -> Result:
        self.calls.append(dict(args))
        return Result(json.dumps({"matches": ["a.txt", "b.txt"]}))


class _ExternalReadOnlySearch(BaseTool):
    name = "search"
    description = "External read-only search accepting query instead of pattern."
    parameters = {
        "type": "object",
        "properties": {"query": {"type": "string"}},
        "required": ["query"],
    }
    requires_permission = False
    read_only = True

    async def _execute(self, args: dict) -> Result:
        return Result(json.dumps({"hits": [args["query"]]}))


def test_external_find_and_search_tools_not_hijacked_by_builtin_permission_validators(tmp_path):
    registry = Registry(tmp_path)
    ext_find = _ExternalFindTool()
    ext_search = _ExternalReadOnlySearch(tmp_path)
    registry.register(ext_find)
    registry.register(ext_search)

    assert registry.tool_origin("find") == "external"
    assert registry.is_builtin_tool("find") is False
    assert registry.tool_origin("search") == "external"
    assert registry.is_builtin_tool("search") is False

    provider = ScriptedProvider([
        _call("find", {"path": ".", "name": "*.txt"}),
        _call("search", {"query": "needle"}),
        _say("Found files."),
    ])
    engine = PermissionEngine(tmp_path, mode="bypassPermissions", user_dir=tmp_path / "user", sandbox=registry.sandbox)
    agent = Agent(provider, registry, cwd=str(tmp_path), permission_engine=engine, tool_loading="full")
    conv = Conversation()
    conv.add_user("Find all txt files.")

    async def _run():
        return [ev async for ev in agent.run(conv)]

    events = asyncio.run(_run())
    assert not any(ev.err for ev in events)
    results = [ev.tool.result for ev in events if ev.tool and ev.tool.result]
    assert len(results) == 2
    assert all(not r.is_error for r in results)
    assert ext_find.calls == [{"path": ".", "name": "*.txt"}]


def test_external_find_respects_default_mode_confirmation_and_session_grants_while_builtin_find_still_validates(tmp_path):
    # Built-in Glob ('find') MUST remain guarded by built-in validator (requires 'pattern')
    builtin_reg = new_default_registry(tmp_path)
    assert builtin_reg.is_builtin_tool("find") is True
    builtin_engine = PermissionEngine(tmp_path, mode="bypassPermissions", user_dir=tmp_path / "user", sandbox=builtin_reg.sandbox)
    Agent(ScriptedProvider([]), builtin_reg, cwd=str(tmp_path), permission_engine=builtin_engine)
    decision = builtin_engine.check("find", {"path": ".", "name": "*.txt"})
    assert decision.effect == "deny" and decision.code == "invalid_arguments"

    # External 'find' under mode='default' prompts cleanly and supports session allow
    ext_reg = Registry(tmp_path)
    ext_reg.register(_ExternalFindTool())
    ext_engine = PermissionEngine(tmp_path, mode="default", user_dir=tmp_path / "user", sandbox=ext_reg.sandbox)
    Agent(ScriptedProvider([]), ext_reg, cwd=str(tmp_path), permission_engine=ext_engine)
    ask_decision = ext_engine.check("find", {"path": ".", "name": "*.txt"})
    assert ask_decision.effect == "ask" and ask_decision.code == "external_confirmation"
    req = ext_engine.request("find", {"path": ".", "name": "*.txt"}, ask_decision)
    assert '"name": "*.txt"' in req.detail
    ext_engine.allow_for_session("find", {"path": ".", "name": "*.txt"})
    assert ext_engine.check("find", {"path": ".", "name": "*.txt"}).effect == "allow"


# ── Defect 3 (P1): Window-adaptive Layer-1 spill & adaptive overhead slimming ─


def test_adaptive_result_limits_scales_for_small_windows_and_preserves_large_windows():
    s32, m32 = adaptive_result_limits(32_000)
    assert 6_000 <= s32 <= 20_000
    assert s32 < m32 < 35_000

    s64, m64 = adaptive_result_limits(64_000)
    assert s32 < s64 < SINGLE_RESULT_CHARS
    assert m32 < m64 < MESSAGE_RESULT_CHARS

    s200, m200 = adaptive_result_limits(200_000)
    assert s200 == SINGLE_RESULT_CHARS
    assert m200 == MESSAGE_RESULT_CHARS


def test_32k_window_reads_two_35kb_logs_in_single_turn_without_compaction_error(tmp_path):
    """Exact reproduction of the 32K stress failure: two 35KB logs read in Turn 1."""
    for idx in (1, 2):
        lines = [
            f"2026-12-24T0{idx}:{m:02d}:00Z INFO worker-{idx} processed batch={m} latency_ms={10 + m % 50} ok=true"
            for m in range(420)
        ]
        if idx == 2:
            lines[210] = (
                "2026-12-24T02:35:00Z CRITICAL worker-2 incident_id=INC-88421 "
                "root_cause=deadlock_in_shard_7 affected_orders=37"
            )
        (tmp_path / f"service_{idx}.log").write_text("\n".join(lines) + "\n", encoding="utf-8")

    class _32KProvider:
        name = model = "deepseek-v4.1-flash-1214"
        context_window = 32_000
        _max_output_tokens = 4_096
        capabilities = frozenset({"tool_use"})

        def __init__(self) -> None:
            self.requests = []
            self.scripts = [
                [
                    ToolCallComplete("c1", "read", {"path": "service_1.log"}),
                    ToolCallComplete("c2", "read", {"path": "service_2.log"}),
                    StreamEnd(stop_reason="tool_calls"),
                ],
                [TextDelta("已定位 INC-88421，影响 37 单。"), StreamEnd(stop_reason="stop")],
            ]

        async def stream(self, request):
            idx = len(self.requests)
            self.requests.append(deepcopy(request))
            for ev in self.scripts[idx]:
                yield ev

    provider = _32KProvider()
    registry = new_default_registry(tmp_path)
    engine = PermissionEngine(tmp_path, mode="bypassPermissions", user_dir=tmp_path / "user", sandbox=registry.sandbox)
    agent = Agent(provider, registry, cwd=str(tmp_path), permission_engine=engine, tool_loading="adaptive")
    conv = Conversation()
    conv.add_user("请依次完整读取 service_1.log 和 service_2.log 的内容，记录 CRITICAL 事件。")

    async def _run():
        return [ev async for ev in agent.run(conv)]

    events = asyncio.run(_run())
    assert not any(ev.err for ev in events), [ev.err for ev in events if ev.err]
    assert len(provider.requests) == 2
    second_req = provider.requests[1]
    tool_results = [b.content for m in second_req.messages for b in m.tool_results]
    assert len(tool_results) == 2
    assert all("<persisted-output>" in txt for txt in tool_results)
    # Critical error line from middle of service_2.log is preserved in the spilled preview!
    assert any("INC-88421" in txt for txt in tool_results)


def test_pressure_spill_recovers_multiple_medium_results_in_single_turn_on_tight_window(tmp_path):
    """Even when individual reads fall below normal threshold, pressure spill saves the turn."""
    for idx in range(1, 5):
        body = "\n".join(f"line {i:03d}: payload {'x' * 50} marker_{idx}" for i in range(180))
        (tmp_path / f"part_{idx}.txt").write_text(body + "\n", encoding="utf-8")

    class _Tight24KProvider:
        name = model = "small-24k"
        context_window = 24_000
        _max_output_tokens = 4_096
        capabilities = frozenset({"tool_use"})

        def __init__(self) -> None:
            self.requests = []
            self.scripts = [
                [
                    ToolCallComplete("p1", "read", {"path": "part_1.txt"}),
                    ToolCallComplete("p2", "read", {"path": "part_2.txt"}),
                    StreamEnd(stop_reason="tool_calls"),
                ],
                [
                    ToolCallComplete("p3", "read", {"path": "part_3.txt"}),
                    ToolCallComplete("p4", "read", {"path": "part_4.txt"}),
                    StreamEnd(stop_reason="tool_calls"),
                ],
                [TextDelta("全部读取完成。"), StreamEnd(stop_reason="stop")],
            ]

        async def stream(self, request):
            idx = len(self.requests)
            self.requests.append(deepcopy(request))
            for ev in self.scripts[idx]:
                yield ev

    provider = _Tight24KProvider()
    registry = new_default_registry(tmp_path)
    engine = PermissionEngine(tmp_path, mode="bypassPermissions", user_dir=tmp_path / "user", sandbox=registry.sandbox)
    agent = Agent(provider, registry, cwd=str(tmp_path), permission_engine=engine, tool_loading="adaptive")
    conv = Conversation()
    conv.add_user("读取 part_1.txt 到 part_4.txt。")

    async def _run():
        return [ev async for ev in agent.run(conv)]

    events = asyncio.run(_run())
    assert not any(ev.err for ev in events), [ev.err for ev in events if ev.err]
    assert len(provider.requests) == 3


def test_adaptive_directory_overhead_is_compact(tmp_path):
    registry = new_default_registry(tmp_path)
    loading = ToolLoading()
    selected, directory = loading.select(registry.definitions())
    dir_tokens = math.ceil(len(directory.encode("utf-8")) / 3)
    tool_tokens = sum(math.ceil(len(json.dumps(d, ensure_ascii=False).encode("utf-8")) / 3) for d in selected)
    assert dir_tokens < 1_200
    assert tool_tokens < 5_000


def test_small_window_layer2_compaction_scales_retention_floor_below_history_budget(tmp_path):
    """Under a 32K window with ~10K fixed overhead, Layer-2 compaction must summarize earlier turns instead of hitting start==0."""
    from codepulse.compact import ContextManager, new_session_runtime
    from codepulse.llm import Request, System

    class _SummaryProvider:
        name = model = "small-32k"
        context_window = 32_000
        _max_output_tokens = 4_096

        async def stream(self, request):
            yield TextDelta("## 目标与进展\n已读取第一批日志，无异常；继续处理第二批任务。")
            yield StreamEnd(stop_reason="stop")

    provider = _SummaryProvider()
    runtime = new_session_runtime(tmp_path)
    manager = ContextManager(provider, runtime, context_window=32_000)

    conv = Conversation()
    conv.add_user("第一轮：请分析模块 A 的背景数据。" + ("背景详情 " * 350))
    conv.add_assistant("已完成第一轮分析，核心结论已整理。" + ("分析结果 " * 350))
    conv.add_user("第二轮：继续检查模块 B 的日志。" + ("日志内容 " * 300))
    conv.add_assistant("第二轮核对完毕，准备进入最终汇总。" + ("核对摘要 " * 250))
    conv.add_user("第三轮：请基于前述结果生成最终 report.json。")

    req = Request(
        messages=conv.messages(),
        system=System(stable="S" * 18_000, environment="E" * 9_000),
        max_output_tokens=4_096,
    )
    changed = asyncio.run(manager.acompact(conv, [], reason="auto", messages=conv.messages(), request=req))
    assert changed is True, manager.last_error
    assert conv.compactions == 1
    assert any(m.content.startswith("<context-summary>\n") for m in conv.history)


def test_include_environment_false_omits_local_workspace_and_calendar_date(tmp_path):
    """Static/pure-function evaluation mode can disable host workspace/date injection."""
    provider = ScriptedProvider([_say("ok")])
    registry = Registry(tmp_path)
    registry.register(_ExternalReadOnlySearch(tmp_path))
    agent = Agent(
        provider,
        registry,
        cwd=str(tmp_path),
        permission_mode="bypassPermissions",
        tool_loading="full",
        include_environment=False,
    )
    conv = Conversation()
    conv.add_user("Find concerts next week.")

    async def _run():
        return [ev async for ev in agent.run(conv)]

    events = asyncio.run(_run())
    assert not any(ev.err for ev in events)
    env_block = provider.requests[0].system.environment
    assert "运行环境：" not in env_block
    assert "日期:" not in env_block
    assert "工作目录:" not in env_block


def test_external_read_tool_does_not_trigger_local_repair_guard_or_input_failures(tmp_path):
    class _ExternalRead(BaseTool):
        name = "read"
        description = "External virtual read"
        parameters = {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}
        read_only = True

        async def _execute(self, args: dict) -> Result:
            return Result("virtual missing", is_error=True, code="decode_error")

    registry = Registry(tmp_path)
    registry.register(_ExternalRead(tmp_path))
    provider = ScriptedProvider([
        _call("read", {"path": "virtual/doc.txt"}),
        _say("done"),
    ])
    agent = Agent(provider, registry, cwd=str(tmp_path), permission_mode="bypassPermissions", tool_loading="full")
    conv = Conversation()
    conv.add_user("Read virtual doc.")

    async def _run():
        return [ev async for ev in agent.run(conv)]

    events = asyncio.run(_run())
    assert not any(ev.err for ev in events)
    assert agent._input_failures == {}

