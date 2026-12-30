"""Regression tests for the 2026-12-29 Agent Harness architecture audit fixes."""
from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

from codepulse.agent import Agent
from codepulse.agent.budget import TurnBudget, TurnLimits
from codepulse.agent.reply_review import _unprotected_tail, review_visible_chars
from codepulse.agent.runner_helpers import decision_evidence_enabled
from codepulse.config import ProviderConfig
from codepulse.conversation import Conversation
from codepulse.llm import (
    Message,
    Request,
    StreamEnd,
    System,
    TextDelta,
    ToolCallComplete,
    ToolResultBlock,
    ToolUseBlock,
)
from codepulse.llm.auxiliary import complete_auxiliary_text
from codepulse.llm.errors import RateLimitError
from codepulse.llm.openai_compat_provider import OpenAICompatProvider
from codepulse.metrics import AUXILIARY_PURPOSES, TurnMetrics
from codepulse.prompt.budget_planner import _estimate_tokens, bound_reminder_text
from codepulse.session.runtime_pool import SessionBuildSpec, build_session_service
from codepulse.tool import BaseTool, Registry, Result, new_default_registry
from codepulse.tool.base import _limit_large_result


def _compat_chunk(finish: str | None = None, content: str = "") -> Any:
    delta = SimpleNamespace(content=content, reasoning_content=None, tool_calls=None)
    choice = SimpleNamespace(delta=delta, finish_reason=finish)
    return SimpleNamespace(id="resp-1", model="deepseek-v4.1-flash-1214", choices=[choice], usage=None)


async def _capture_compat_payload(req: Request, *, model: str = "deepseek-v4.1-flash-1214") -> dict[str, Any]:
    cfg = ProviderConfig(
        name="deepseek-test",
        protocol="openai-compat",
        api_key="sk-test",
        model=model,
        base_url="https://api.example.invalid/v1",
    )
    provider = OpenAICompatProvider(cfg)
    captured: dict[str, Any] = {}

    class _FakeStream:
        response = SimpleNamespace(headers={})

        async def __aenter__(self) -> _FakeStream:
            return self

        async def __aexit__(self, *_args: object) -> bool:
            return False

        def __aiter__(self) -> Any:
            async def _gen() -> Any:
                yield _compat_chunk("stop", "ok")

            return _gen()

    async def _create(**kwargs: Any) -> _FakeStream:
        captured.update(kwargs)
        return _FakeStream()

    provider._client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=_create)),
        with_options=lambda **_kw: provider._client,
    )
    async for _ev in provider.stream(req):
        pass
    return captured


@pytest.mark.asyncio
async def test_deepseek_multiturn_tool_loop_keeps_payloads_immutable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CODEPULSE_CONTEXT_ROLE", "auto")
    sys_prompt = System(stable="FIXED_SYSTEM_RULES", environment="CWD=/repo\nBRANCH=main")
    tool_def = [{"name": "read", "description": "Read", "input_schema": {"type": "object", "properties": {}}}]

    msg_user = Message("user", "检查 app.py 的逻辑")
    msg_asst_1 = Message("assistant", "", tool_uses=[ToolUseBlock("c1", "read", {"path": "app.py"})])
    msg_tool_1 = Message("user", "", tool_results=[ToolResultBlock("c1", "def f(): return 1")])
    msg_asst_2 = Message("assistant", "", tool_uses=[ToolUseBlock("c2", "read", {"path": "test.py"})])
    msg_tool_2 = Message("user", "", tool_results=[ToolResultBlock("c2", "assert f() == 1")])

    req1 = Request(
        messages=[msg_user],
        system=sys_prompt,
        tools=tool_def,
        reminder="<system-reminder>iter1 hint</system-reminder>",
        chat_reasoning=True,
    )
    req2 = Request(
        messages=[msg_user, msg_asst_1, msg_tool_1],
        system=sys_prompt,
        tools=tool_def,
        reminder="<system-reminder>iter2 progress c1</system-reminder>",
        chat_reasoning=True,
    )
    req3 = Request(
        messages=[msg_user, msg_asst_1, msg_tool_1, msg_asst_2, msg_tool_2],
        system=sys_prompt,
        tools=tool_def,
        reminder="<system-reminder>iter3 progress c2</system-reminder>",
        chat_reasoning=True,
    )

    p1 = await _capture_compat_payload(req1)
    p2 = await _capture_compat_payload(req2)
    p3 = await _capture_compat_payload(req3)

    for payload, req in zip((p1, p2, p3), (req1, req2, req3), strict=True):
        messages = payload["messages"]
        assert sum(m["role"] == "system" for m in messages) == 1
        assert messages[0]["content"].startswith("FIXED_SYSTEM_RULES")
        assert "CWD=/repo" in messages[0]["content"]
        assert messages[0]["content"].count(req.reminder) == 1
        assert messages[1]["content"] == msg_user.content
    assert p2["messages"][-1] == {"role": "tool", "tool_call_id": "c1", "content": "def f(): return 1"}
    assert p3["messages"][-1] == {"role": "tool", "tool_call_id": "c2", "content": "assert f() == 1"}

    # Shared history prefix before the latest tool result must remain untouched.
    assert p3["messages"][1]["content"] == "检查 app.py 的逻辑"
    assert p3["messages"][3]["content"] == "def f(): return 1"
    # Original Request.messages must never be mutated in place.
    assert msg_user.content == "检查 app.py 的逻辑"
    assert msg_tool_1.tool_results[0].content == "def f(): return 1"


def test_budget_planner_preserves_attributed_system_reminder_tags() -> None:
    blocks = "\n".join(
        f'<system-reminder data-role="progress">进展记录 {i} ' + ("说明" * 240) + "</system-reminder>"
        for i in range(6)
    )
    bounded, trimmed = bound_reminder_text(blocks, max_tokens=1_200)
    assert trimmed is True
    assert _estimate_tokens(bounded) <= 1_200
    assert bounded.count("<system-reminder") == bounded.count("</system-reminder>") > 0
    assert 'data-role="progress"' in bounded


def test_metrics_classifies_reply_calibration_and_decision_check_as_auxiliary(tmp_path: Any) -> None:
    assert "reply_calibration" in AUXILIARY_PURPOSES
    assert "decision_check" in AUXILIARY_PURPOSES
    metrics = TurnMetrics(tmp_path, "t1", provider="p", model="m", origin="test")
    metrics.observe("response", {"purpose": "reply_calibration", "usage_available": True, "input_tokens": 100, "output_tokens": 20})
    metrics.observe("response", {"purpose": "decision_check", "usage_available": True, "input_tokens": 200, "output_tokens": 30})
    metrics.observe("response", {"purpose": "main", "usage_available": True, "input_tokens": 500, "output_tokens": 50})
    data = metrics.data
    assert data["usage_by_purpose"]["reply_calibration"]["input_tokens"] == 100
    assert data["usage_by_purpose"]["decision_check"]["input_tokens"] == 200
    assert data["usage_by_purpose"]["main"]["input_tokens"] == 500
    assert data["auxiliary_input_tokens"] == 300
    assert data["main_input_tokens"] == 500


@pytest.mark.asyncio
async def test_complete_auxiliary_text_retries_rate_limit_and_rejects_tools() -> None:
    attempts = 0

    class _FlakyProvider:
        name = "flaky"
        model = "m"

        async def stream(self, _request: Request) -> Any:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise RateLimitError("429", retry_after=0.05)
            yield TextDelta("ok-text")
            yield StreamEnd(stop_reason="stop", input_tokens=10, output_tokens=2)

    res = await complete_auxiliary_text(
        _FlakyProvider(),  # type: ignore[arg-type]
        Request(messages=[Message("user", "hi")]),
        purpose="memory",
        timeout=5.0,
        max_retries=1,
        min_retry_margin=0.2,
    )
    assert attempts == 2
    assert res.complete is True
    assert res.text == "ok-text"

    class _ToolCallingProvider:
        name = "bad"
        model = "m"

        async def stream(self, _request: Request) -> Any:
            yield ToolCallComplete("id1", "read", {})

    with pytest.raises(ValueError, match="cannot call tools"):
        await complete_auxiliary_text(
            _ToolCallingProvider(),  # type: ignore[arg-type]
            Request(messages=[Message("user", "hi")]),
            purpose="memory",
            timeout=5.0,
        )


def test_reply_review_scan_cache_handles_concurrent_interleaved_streams() -> None:
    from codepulse.agent import reply_review as review

    review._SCAN_CACHE = None
    stream_a = "第一路：`code_a`。"
    stream_b = "第二路：`code_b`。"
    assert _unprotected_tail(stream_a, 0).startswith("第一路：")
    assert _unprotected_tail(stream_b, 0).startswith("第二路：")
    stream_a2 = stream_a + "继续输出。"
    stream_b2 = stream_b + "有需要随时找我。"
    assert review_visible_chars(stream_a2) == len(stream_a2)
    assert review_visible_chars(stream_b2) < len(stream_b2)
    assert review._SCAN_CACHE is not None and len(review._SCAN_CACHE) >= 2


def test_decision_evidence_defaults_off_in_slim_and_opt_in(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CODEPULSE_DECISION_CHECK", raising=False)
    monkeypatch.setenv("CODEPULSE_HARNESS_PROFILE", "slim")
    assert decision_evidence_enabled() is False
    monkeypatch.setenv("CODEPULSE_DECISION_CHECK", "1")
    assert decision_evidence_enabled() is True
    monkeypatch.delenv("CODEPULSE_DECISION_CHECK", raising=False)
    monkeypatch.setenv("CODEPULSE_HARNESS_PROFILE", "legacy")
    assert decision_evidence_enabled() is True
    monkeypatch.setenv("CODEPULSE_DECISION_CHECK", "0")
    assert decision_evidence_enabled() is False


def test_agent_cancel_and_session_build_spec_enable_mcp_guard(tmp_path: Any) -> None:
    class _DummyProvider:
        name = model = "dummy"
        context_window = 128_000

    agent = Agent(_DummyProvider(), new_default_registry(tmp_path), "sys", cwd=str(tmp_path))
    budget = TurnBudget(TurnLimits(), started=0.0)
    agent.budget = budget
    agent.cancel()
    assert budget.exhausted is True

    with pytest.raises(NotImplementedError, match="connect_background_mcp"):
        build_session_service(SessionBuildSpec(cwd=tmp_path, enable_mcp=True))


@pytest.mark.asyncio
async def test_registry_skips_duplicate_base_tool_validation_and_keeps_non_empty_guards(tmp_path: Any) -> None:
    class _EchoTool(BaseTool):
        name = "echo_custom"
        description = "echo"
        parameters = {
            "type": "object",
            "properties": {"path": {"type": "string"}, "count": {"type": "integer"}},
            "required": ["path"],
            "additionalProperties": False,
        }

        async def _execute(self, args: dict[str, Any]) -> Result:
            return Result(json.dumps(args, sort_keys=True))

    reg = Registry(tmp_path)
    reg.register(_EchoTool(tmp_path, sandbox=reg.sandbox))
    bad_empty = await reg.execute("echo_custom", {"path": "   ", "count": 1})
    assert bad_empty.is_error and bad_empty.code == "invalid_arguments"
    good = await reg.execute("echo_custom", {"path": "a.txt", "count": 2})
    assert not good.is_error and json.loads(good.content) == {"count": 2, "path": "a.txt"}


def test_limit_large_result_propagates_raw_hash_to_tool_result_block(tmp_path: Any) -> None:
    from codepulse.agent.context import active_agent
    from codepulse.compact import ContextManager, SessionRuntime

    runtime = SessionRuntime(tmp_path, session_id="hash-test")
    mgr = ContextManager(SimpleNamespace(context_window=128_000), runtime)
    fake_agent = SimpleNamespace(context_manager=mgr)
    res = Result("A" * (300 * 1024))
    res.raw_size = len(res.content)
    with active_agent(fake_agent, Conversation()):
        _limit_large_result(res)
    assert res.archive_path
    assert len(res.raw_hash) == 64
    block = res.to_block("call-1", "completed", str(tmp_path))
    assert block.raw_hash == res.raw_hash
    assert block.archive_path == res.archive_path


def test_decoupled_leaf_modules_eliminate_agent_compact_and_tool_context_cycles() -> None:
    import ast
    from pathlib import Path

    pkg_root = Path(__file__).resolve().parents[1] / "src" / "codepulse"

    def _runtime_imports(file_path: Path) -> set[str]:
        tree = ast.parse(file_path.read_text(encoding="utf-8"))
        found: set[str] = set()

        def _visit(node: ast.AST, in_tc: bool = False) -> None:
            if isinstance(node, ast.If):
                is_tc = "TYPE_CHECKING" in ast.unparse(node.test)
                for child in node.body:
                    _visit(child, in_tc or is_tc)
                for child in node.orelse:
                    _visit(child, in_tc)
                return
            if not in_tc:
                if isinstance(node, ast.ImportFrom):
                    mod = node.module or ""
                    if node.level > 0:
                        rel_parts = list(file_path.relative_to(pkg_root).with_suffix("").parts[:-1])
                        if node.level > 1:
                            rel_parts = rel_parts[: -(node.level - 1)]
                        if mod:
                            rel_parts.extend(mod.split("."))
                        found.add(".".join(rel_parts))
                    elif mod.startswith("codepulse."):
                        found.add(mod[len("codepulse.") :])
                elif isinstance(node, ast.Import):
                    for alias in node.names:
                        if alias.name.startswith("codepulse."):
                            found.add(alias.name[len("codepulse.") :])
            for child in ast.iter_child_nodes(node):
                if not isinstance(child, ast.If):
                    _visit(child, in_tc)

        for child in tree.body:
            _visit(child, False)
        return found

    for compact_file in sorted((pkg_root / "compact").rglob("*.py")):
        imports = _runtime_imports(compact_file)
        assert not any(imp == "agent" or imp.startswith("agent.") for imp in imports), (
            f"{compact_file.relative_to(pkg_root)} must not import agent at runtime: {imports}"
        )

    for tool_file in sorted((pkg_root / "tool").rglob("*.py")):
        imports = _runtime_imports(tool_file)
        assert "agent.context" not in imports, (
            f"{tool_file.relative_to(pkg_root)} must use runtime_context instead of agent.context"
        )

    # Leaf modules themselves must never depend on agent/compact/tool at runtime.
    for leaf_name in ("spec_constraints.py", "runtime_context.py"):
        leaf_imports = _runtime_imports(pkg_root / leaf_name)
        for forbidden in ("agent", "compact", "tool"):
            assert not any(imp == forbidden or imp.startswith(f"{forbidden}.") for imp in leaf_imports), (
                f"{leaf_name} must remain a leaf module without {forbidden} runtime imports: {leaf_imports}"
            )


@pytest.mark.asyncio
async def test_abuild_session_service_supports_async_mcp_and_timeout_cleanup(tmp_path: Any) -> None:
    import asyncio
    from codepulse.session.runtime_pool import MCPConnectTimeoutError, SessionBuildSpec, abuild_session_service

    cfg = ProviderConfig(
        name="async-test",
        protocol="openai",
        api_key="local",
        model="demo-async-model",
    )
    events: list[str] = []

    class _ClosableProvider:
        name = "async-test"
        model = "demo-async-model"
        context_window = 128_000

        async def close(self) -> None:
            events.append("provider_closed")

    class _FakeMCPManager:
        async def close(self) -> None:
            events.append("mcp_closed")

    class _FakeMCPTool(BaseTool):
        name = "mcp__demo__ping"
        description = "ping"
        parameters = {"type": "object", "properties": {}}
        read_only = True

        async def _execute(self, args: dict[str, Any]) -> Result:
            return Result("pong")

    async def _connect_ok(cwd: Any, policy: dict[str, Any], registry: Registry) -> tuple[Any, list[str]]:
        events.append("mcp_connected")
        registry.register(_FakeMCPTool(cwd, sandbox=registry.sandbox))
        return _FakeMCPManager(), ["warn-1"]

    service, cleanup = await abuild_session_service(
        SessionBuildSpec(
            cwd=tmp_path,
            enable_mcp=True,
            enable_session=False,
            enable_reply_review=False,
            provider_config=cfg,
            provider_factory=lambda _c: _ClosableProvider(),
            summary_factory=lambda _c: None,
            mcp_connector=_connect_ok,
            mcp_snapshotter=lambda _cwd: {"demo": "fp-1"},
        )
    )
    assert service.provider_config == cfg
    assert service.mcp_problems == ["warn-1"]
    assert service.agent.registry.get("mcp__demo__ping") is not None
    await cleanup()
    assert events == ["mcp_connected", "mcp_closed", "provider_closed"]

    events.clear()

    async def _connect_hang(_cwd: Any, _policy: dict[str, Any], _registry: Registry) -> tuple[Any, list[str]]:
        await asyncio.sleep(5.0)
        return _FakeMCPManager(), []

    with pytest.raises(MCPConnectTimeoutError):
        await abuild_session_service(
            SessionBuildSpec(
                cwd=tmp_path,
                enable_mcp=True,
                enable_session=False,
                enable_reply_review=False,
                mcp_timeout=0.05,
                provider_config=cfg,
                provider_factory=lambda _c: _ClosableProvider(),
                summary_factory=lambda _c: None,
                mcp_connector=_connect_hang,
                mcp_snapshotter=lambda _cwd: {"demo": "fp-1"},
            )
        )
    assert "provider_closed" in events


@pytest.mark.asyncio
async def test_abuild_session_service_reclaims_resources_when_cancelled_mid_thread(tmp_path: Any) -> None:
    import asyncio
    import threading
    from codepulse.session.runtime_pool import ProjectRuntimePool, SessionBuildSpec, abuild_session_service

    cfg = ProviderConfig(name="cancel-test", protocol="openai", api_key="local", model="demo")
    entered = threading.Event()
    release = threading.Event()
    closed = asyncio.Event()

    class _ClosableProvider:
        name = "cancel-test"
        model = "demo"
        context_window = 128_000

        async def close(self) -> None:
            closed.set()

    def _slow_provider(_c: Any) -> Any:
        entered.set()
        release.wait(timeout=5.0)
        return _ClosableProvider()

    pool = ProjectRuntimePool(max_projects=2)
    task = asyncio.create_task(
        abuild_session_service(
            SessionBuildSpec(
                cwd=tmp_path,
                enable_mcp=False,
                enable_session=False,
                enable_reply_review=False,
                runtime_pool=pool,
                provider_config=cfg,
                provider_factory=_slow_provider,
                summary_factory=lambda _c: None,
            )
        )
    )
    assert await asyncio.to_thread(entered.wait, 5.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    release.set()
    await asyncio.wait_for(closed.wait(), timeout=5.0)
    # Give the reclaim coroutine a tick to finish releasing pooled_runtime.active_turns.
    await asyncio.sleep(0.05)
    rt = pool.get(tmp_path)
    assert rt is not None and rt.active_turns == 0 and rt.is_idle()
    await pool.close_all()


def test_agent_composition_collaborators_meet_complexity_bounds() -> None:
    import ast
    from pathlib import Path

    agent_root = Path(__file__).resolve().parents[1] / "src" / "codepulse" / "agent"
    session_root = Path(__file__).resolve().parents[1] / "src" / "codepulse" / "session"
    for path in (
        *(agent_root / name for name in (
            "tool_verification.py",
            "tool_executor.py",
            "compaction_coordinator.py",
            "turn_finalizer.py",
            "iteration_request.py",
            "runner_tools.py",
            "runner_phases.py",
        )),
        session_root / "assembler.py",
        session_root / "runtime_pool.py",
    ):
        src = path.read_text(encoding="utf-8")
        line_count = len(src.splitlines())
        assert line_count <= 800, f"{path.name} exceeded 800 lines ({line_count})"
        tree = ast.parse(src)
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                span = (node.end_lineno or 0) - node.lineno + 1
                assert span <= 120, f"{path.name}::{node.name} exceeded 120 lines ({span})"


@pytest.mark.asyncio
async def test_deepseek_text_followup_keeps_changing_environment_in_system(monkeypatch):
    monkeypatch.setenv("CODEPULSE_CONTEXT_ROLE", "auto")
    history = [Message("user", "first"), Message("assistant", "answer"), Message("user", "next")]
    req = Request(messages=history, system=System(stable="policy", environment="latest workspace"))
    wire = (await _capture_compat_payload(req))["messages"]
    assert wire[0]["role"] == "system" and wire[0]["content"].startswith("policy")
    assert "latest workspace" in wire[0]["content"]
    assert wire[1]["content"] == "first" and wire[2]["content"] == "answer"
    assert wire[-1]["content"] == history[-1].content == "next"
    monkeypatch.setenv("CODEPULSE_CONTEXT_ROLE", "system")
    assert "latest workspace" in (await _capture_compat_payload(req))["messages"][0]["content"]


def test_large_local_tool_catalog_preserves_permissions_and_schema(tmp_path):
    from codepulse.agent.tool_loading import ToolLoading, guided_tools, select_tool_loading_mode
    from codepulse.tool import new_default_registry

    defs = [t for t in new_default_registry(tmp_path).definitions() if t['name'] != 'git_push']
    by_name = {t['name']: t for t in defs}
    assert select_tool_loading_mode(defs, 128000, cache_guided=True) == 'guided'
    assert select_tool_loading_mode(defs, 128000, 'full', cache_guided=True) == 'full'
    assert guided_tools('请团队并行运行 pytest', set(by_name)) is None
    initial = guided_tools('运行 pytest 并修复 calc.py', set(by_name))
    assert initial is not None and 'git_commit' not in initial
    loader = ToolLoading()
    loader.loaded.update(initial)
    before, directory = loader.select(defs)
    assert 'git_commit' in directory and 'git_push' not in directory
    assert len(before) < len(defs) / 2
    assert {'read', 'edit', 'write', 'run', 'search', 'find', 'apply_patch'} <= {t['name'] for t in before}
    loader.discover({'names': ['git_commit']}, defs)
    after, _ = loader.select(defs)
    assert after[:len(before)] == before and after[-1] == by_name['git_commit']
    loader.discover({'load_all': True}, defs)
    assert loader.select(defs)[0] == defs


def test_summary_packs_only_uniform_log_rows():
    from codepulse.compact.manager import _summary_result

    lines = [f'INFO worker=1 sample={i:03d} value={i % 7} status=OK' for i in range(48)]
    text = '\n'.join(lines)
    packed = _summary_result(text)
    assert len(packed) < len(text) // 2
    _, template, *rows = packed.splitlines()
    for row, source in zip(rows, lines, strict=True):
        restored = template
        for n, value in enumerate(row.split(), 1):
            restored = restored.replace('{#' + str(n) + '}', value)
        assert restored == source
    changed = text.replace('status=OK', 'status=FAILED', 1)
    assert _summary_result(changed) == changed


@pytest.mark.asyncio
async def test_workspace_cache_keeps_rules_and_tool_history(monkeypatch):
    monkeypatch.setenv("CODEPULSE_CONTEXT_ROLE", "auto")
    tools = [{"name": "read", "description": "Read", "input_schema": {"type": "object"}}]
    msg = Message("user", "read file")
    payloads = []
    for cwd in ("C:/demo-A", "C:/demo-B"):
        environment = f"运行环境：\n工作目录: {cwd}\n操作系统: Windows\n禁止修改文件"
        req = Request(messages=[msg], tools=tools, system=System("policy", environment, workspace=cwd))
        wire = (await _capture_compat_payload(req))["messages"]
        assert cwd in wire[0]["content"] and "禁止修改文件" in wire[0]["content"]
        assert wire[1]["content"] == msg.content
        assert msg.content == "read file"
        payloads.append(wire)
        req.messages.extend([Message("assistant", "ok"), Message("user", "next")])
        follow = (await _capture_compat_payload(req))["messages"]
        assert cwd in follow[0]["content"] and follow[1]["content"] == msg.content
    assert payloads[0][1] == payloads[1][1]
