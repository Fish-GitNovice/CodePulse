"""Prefix experiments must compare the same cases on each arm."""

from pathlib import Path


def test_cache_pairs_exclude_missing_usage_and_failed_tasks(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).parents[1] / "scripts"))
    from summarize_prefix_layout import summarize

    rows = []
    for arm in ("a", "b"):
        for key in ("warm", "ok", "missing", "failed"):
            rows.append(
                dict(
                    arm=arm,
                    case=key,
                    error="TimeoutError" if (key, arm) == ("failed", "b") else "",
                    passed=(key, arm) != ("failed", "b"),
                    visible=1,
                    requests=[
                        dict(
                            inputs=100, outputs=4, hit=0 if arm == "a" else 80, measured=(key, arm) != ("missing", "b")
                        )
                    ],
                )
            )
    result = summarize({"rows": rows})
    assert result["measured"] == ["ok"]
    assert result["complete"] == ["missing", "ok"]
    assert result["arms"]["a"]["hit_rate"] == 0
    assert result["arms"]["b"]["hit_rate"] == 80
    assert result["arms"]["b"]["fresh"] == 20
    assert result["arms"]["b"]["attempted"] == 3
    assert result["arms"]["b"]["passed"] == 2


def test_layout_scoped_to_measured_implicit_cache_model():
    from codepulse.llm.openai_compat_provider import OpenAICompatProvider

    provider = object.__new__(OpenAICompatProvider)
    for model in (
        "raccoon/sn-deepseek-v4-1-flash-1214",
        "deepseek-v4.1-flash-1214",
        "deepseek-v4.1-flash-1017",
    ):
        provider._model = model
        provider._prompt_cache = "auto"
        assert provider.cache_guided_instructions
    provider._prompt_cache = "ephemeral"
    assert not provider.cache_guided_instructions
    provider._prompt_cache = "auto"
    provider._model = "other"
    assert not provider.cache_guided_instructions


def test_prefix_is_local_only_and_recomputed_for_each_request(tmp_path):
    import asyncio
    from types import SimpleNamespace
    from codepulse.agent import Agent, PlanMode
    from codepulse.permission import PermissionEngine
    from codepulse.prompt import build_system_prompt
    from codepulse.tool import new_default_registry

    provider = SimpleNamespace(
        model="test", name="test", context_window=128000, capabilities={"tool_use"}, cache_guided_instructions=True
    )
    agent = Agent(
        provider,
        new_default_registry(tmp_path),
        build_system_prompt(),
        permission_engine=PermissionEngine(tmp_path, user_dir=tmp_path / "empty"),
        tool_loading="guided",
    )
    agent._trace = SimpleNamespace(context={})
    agent._project_rules = SimpleNamespace(render=lambda: "LOCAL_FILE_RULES")

    def build(mode=PlanMode.NORMAL, closing=False, directory="EXTERNAL_DESCRIPTION", names=None, env="DYNAMIC_CWD"):
        exposed = {"read", "run", "discover_tools"} if names is None else names
        return asyncio.run(
            agent._build_system_and_trace(
                mode=mode,
                final_round=closing,
                available_names=exposed,
                exposed=exposed,
                tool_directory=directory,
                environment=SimpleNamespace(render=lambda: env),
            )
        )[1:]

    prefix, tail = build()
    assert "【本轮能力与工具边界】" in prefix and "run 的依赖" in prefix
    assert "【本轮能力与工具边界】" not in tail
    for value in ["LOCAL_FILE_RULES", "DYNAMIC_CWD", "EXTERNAL_DESCRIPTION"]:
        assert value in tail and value not in prefix
    assert build(env="new", directory="new tools")[0] == prefix
    assert "run 的依赖" not in build(names={"read", "discover_tools"})[0]
    for stable, env in (build(PlanMode.PLAN), build(directory=""), build(closing=True)):
        assert "【本轮能力与工具边界】" not in stable
        assert "【本轮能力与工具边界】" in env
    assert "本次请求没有可调用工具" in build(closing=True)[1]
    provider.cache_guided_instructions = False
    assert "run 的依赖" in build()[1]
    provider.cache_guided_instructions = True
    agent.system = "custom system"
    assert build()[0] == "custom system"

    # Adaptive mode (used when large MCP catalogs are installed) must also keep
    # locally authored guidance/capabilities in the cacheable prefix.
    agent.system = build_system_prompt()
    agent.tool_loading = "adaptive"
    adaptive_prefix, adaptive_tail = build()
    assert "【本轮能力与工具边界】" in adaptive_prefix and "run 的依赖" in adaptive_prefix
    assert "【本轮能力与工具边界】" not in adaptive_tail
    for value in ["LOCAL_FILE_RULES", "DYNAMIC_CWD", "EXTERNAL_DESCRIPTION"]:
        assert value in adaptive_tail and value not in adaptive_prefix


def test_full_tool_loading_caches_prefix_and_avoids_external_tool_note_collisions(tmp_path):
    import asyncio
    from codepulse.agent import Agent, PlanMode
    from codepulse.conversation import Conversation
    from codepulse.llm import StreamEnd, TextDelta, ToolCallComplete
    from codepulse.permission import PermissionEngine
    from codepulse.prompt import build_system_prompt
    from codepulse.tool import BaseTool, Registry, Result

    class ExternalFind(BaseTool):
        name = "find"
        description = "external API find"
        parameters = {"type": "object", "properties": {"q": {"type": "string"}}}
        read_only = False

        async def _execute(self, args):
            if args.get("q") == "fail":
                return Result('{"error": "bad query"}', True, "tool_error")
            return Result(f"found:{args.get('q')}")

    registry = Registry(tmp_path)
    registry.register(ExternalFind(tmp_path))

    class ScriptProvider:
        model = "deepseek-v4.1-flash-1214"
        name = "dashscope"
        context_window = 128000
        capabilities = frozenset({"tool_use"})
        cache_guided_instructions = True

        def __init__(self, scripts):
            self.scripts = list(scripts)
            self.requests = []

        async def stream(self, request):
            self.requests.append(request)
            for ev in self.scripts[len(self.requests) - 1]:
                yield ev

    provider = ScriptProvider([
        [ToolCallComplete("c1", "find", {"q": "a"}), StreamEnd(stop_reason="tool_calls")],
        [ToolCallComplete("c2", "find", {"q": "b"}), StreamEnd(stop_reason="tool_calls")],
        [ToolCallComplete("c3", "find", {"q": "fail"}), StreamEnd(stop_reason="tool_calls")],
        [TextDelta("done"), StreamEnd(stop_reason="stop")],
    ])
    agent = Agent(
        provider,
        registry,
        build_system_prompt(),
        cwd=str(tmp_path),
        permission_engine=PermissionEngine(tmp_path, mode="bypassPermissions", user_dir=tmp_path / "empty"),
        tool_loading="full",
        include_environment=False,
    )
    conv = Conversation()
    conv.add_user("run external finds")

    async def collect():
        return [ev async for ev in agent.run(conv, PlanMode.NORMAL)]

    events = asyncio.run(collect())
    assert events[-1].done
    assert len(provider.requests) == 4

    r0, r1, r2, r3 = provider.requests
    # 1) Full loading keeps static guidance/capabilities in stable prefix and leaves host env empty.
    assert r0.system.stable == r1.system.stable == r2.system.stable == r3.system.stable
    assert "【本轮能力与工具边界】" in r0.system.stable
    assert "运行环境：" not in r0.system.environment
    assert "【本轮已注册专用工具】find" in r0.system.environment
    assert r0.reminder == ""
    # 2) External tool named "find" must not pull in built-in read/find/search or document_scope guidance.
    assert "read 的 offset/limit" not in r0.system.stable
    assert "【文档任务的范围】" not in r0.system.stable
    assert "本次请求没有可调用工具" not in r0.system.stable
    # 3) Iteration 2 keeps quiet-batching reminder, without unverified_operations noise for pure external APIs.
    assert "默认静默直接调用下一步工具" in r1.reminder
    assert "待核对事实" not in r1.reminder
    # 4) Iteration 3 (smooth) uses compact reminder instead of repeating long progress boilerplate.
    assert len(r2.reminder) < 120
    assert "待核对事实" not in r2.reminder
    # 5) Failed external tool call still surfaces failed_operations in reminder.
    assert "待核对事实" in r3.reminder
